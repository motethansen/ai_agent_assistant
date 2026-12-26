"""
Copies LogSeq journal days and pages into the Obsidian inbox. Used by sync_agent.

A day or page is imported again when its content hash changes. Notes that were
edited, moved or deleted in Obsidian are left alone and reported as conflicts.
Blocks that look like secrets are left out; only file name and line are logged.
Nothing here writes to LogSeq or deletes a vault note.
"""

import contextlib
import datetime
import fcntl
import hashlib
import json
import os
import re
import tempfile
from pathlib import Path

NOTES_DIR = "000 Inbox"
PAGES_DIR = "000 Inbox/LogSeq Pages"

_JOURNAL_RE = re.compile(r"(\d{4})_(\d{2})_(\d{2})\.md$")
_PAGE_HEADER_RE = re.compile(r"\A> Synced from LogSeq page: [^\n]*\n> Sync date: [^\n]*\n\n")
_URL_RE = re.compile(r"https?://\S+", re.I)


def log(message: str) -> None:
    print(f"[{datetime.datetime.now():%Y-%m-%d %H:%M:%S}] {message}", flush=True)


# ── Secrets ───────────────────────────────────────────────────────────────────

_WORD = (r"(?:password|passwd|passcode|passphrase|pwd|secret(?:[ _-]?key)?|client[ _-]?secret|"
         r"(?:api|access|private|encryption|licen[cs]e)[ _-]?key|(?:access|auth|api|bearer|refresh)?[ _-]?token|"
         r"pin(?:[ _-]?code)?|seed[ _-]?phrase|mnemonic|(?:recovery|backup)[ _-]?(?:codes?|key))")
_SECRET_RES = [
    re.compile(r"(?<![A-Za-z0-9])(?:hf_|sk-|sk_|rk_|pk_live_|whsec_|gh[pousr]_|github_pat_|glpat-|xox[abeprs]-|"
               r"dop_v1_|dof_v1_|ya29\.|AIza|AKIA|ASIA)[A-Za-z0-9_\-]{10,}"),
    re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{5,}"),
    re.compile(r"BEGIN [A-Z ]*PRIVATE KEY"),
    re.compile(r"\b(?:recovery|backup)[ _-]?codes?\b|\bseed[ _-]?phrase\b|\botpauth://", re.I),
    re.compile(r"(?:\b|_)" + _WORD + r"\b[*_`\"']*\s*(?:[:=]|\bis\b)\s*\S", re.I),
    re.compile(r"\bbearer\s+[A-Za-z0-9._\-]{16,}", re.I),
    re.compile(r"://[^/\s:@]+:[^/\s@]+@"),
    re.compile(r"[?&](?:access_token|token|api_?key|secret|password|sig(?:nature)?)=[^&\s]{12,}", re.I),
]
# A line holding only a label, such as "wifi password:". The value may follow on the next lines.
_LABEL_RE = re.compile(r"^(?:[\w'-]+\s+){0,4}" + _WORD + r"\s*:*$", re.I)


def _strip_markup(line: str) -> str:
    return re.sub(r"^[\s\-*+#>]+", "", line).strip().strip("*_`").strip()


def _random_looking(text: str) -> bool:
    """A long mixed or hexadecimal string outside a link."""
    for word in re.findall(r"[A-Za-z0-9+=_\-]{24,}", _URL_RE.sub(" ", text)):
        if re.fullmatch(r"[0-9a-fA-F]{32,}", word):
            return True
        if re.search(r"[a-z]", word) and re.search(r"[A-Z]", word) and re.search(r"\d", word):
            return True
    return False


def _code_like(line: str) -> bool:
    text = _strip_markup(line)
    return bool(text) and not _URL_RE.search(text) and (
        " " not in text or bool(re.fullmatch(r"(?:\S*\d\S*\s*)+", text)))


def _lone_code(line: str) -> bool:
    """A line that is only a code, such as 12345678 or ab12c-3de4f, and not a date."""
    text = _strip_markup(line)
    return (bool(re.fullmatch(r"[A-Za-z0-9]{3,}(?:[ -]?[A-Za-z0-9]{3,})*", text))
            and len(text) >= 6 and bool(re.search(r"\d", text))
            and all(re.search(r"\d", part) for part in text.split())
            and not re.fullmatch(r"\d{4}-\d{2}-\d{2}", text))


def _code_lists(lines: list[str]) -> set[int]:
    """Three or more codes in a row, as in a list of recovery codes without a heading."""
    found: set[int] = set()
    run: list[int] = []
    for n, line in enumerate([*lines, "end of text"]):
        if _lone_code(line):
            run.append(n)
        elif _strip_markup(line):
            if len(run) >= 3:
                found |= set(run)
            run = []
    return found


def secret_title(name: str) -> bool:
    """A page named "Recovery codes" or "Wifi passwords" is left out completely."""
    return bool(re.search(r"\b" + _WORD + r"s?\b", name, re.I))


def looks_secret(line: str) -> bool:
    return any(r.search(line) for r in _SECRET_RES) or _random_looking(line)


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip())


def secret_lines(lines: list[str]) -> tuple[set[int], list[int]]:
    """
    Return (line numbers to leave out, line numbers that triggered it), 0-based.
    A match takes its nested lines with it, and code-like lines right after it.
    """
    skip: set[int] = set()
    hits: list[int] = []
    codes = _code_lists(lines)
    i = 0
    while i < len(lines):
        label = bool(_LABEL_RE.match(_strip_markup(lines[i])))
        if not (label or i in codes or looks_secret(lines[i])):
            i += 1
            continue
        hits.append(i)
        skip.add(i)
        j = i + 1
        if "PRIVATE KEY" in lines[i]:
            while j < len(lines):
                skip.add(j)
                j += 1
                if "END" in lines[j - 1] and "PRIVATE KEY" in lines[j - 1]:
                    break
        base = _indent(lines[i])
        while j < len(lines):
            blank = not lines[j].strip()
            if not (blank or _indent(lines[j]) > base or _code_like(lines[j])):
                break
            if not blank:
                skip.add(j)
            j += 1
        i = j
    return skip, hits


# ── Files and state ───────────────────────────────────────────────────────────

def digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def write_atomic(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        os.chmod(tmp, path.stat().st_mode & 0o777 if path.exists() else 0o644)
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def load_state(path: Path) -> dict:
    """A missing file is a first run. A damaged one raises, so nothing is imported twice."""
    empty = {"days": {}, "pages": {}, "tasks": []}
    if not path.exists():
        return empty
    return {**empty, **json.loads(path.read_text(encoding="utf-8"))}


@contextlib.contextmanager
def single_run(path: Path):
    """Yields False when another run holds the lock. The system frees it if a run dies."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a") as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        yield True


# ── Importer ──────────────────────────────────────────────────────────────────

class Importer:
    def __init__(self, logseq, vault_dir: Path, state: dict, start: datetime.date, dry_run: bool = False,
                 skip_pages: list[str] | None = None):
        self.logseq = logseq
        self.vault_dir = Path(vault_dir)
        self.state = state
        self.start = start
        self.dry_run = dry_run
        self.skip_pages = {p.lower() for p in skip_pages or []}
        self.created: list[str] = []
        self.changed: list[str] = []
        self.conflicts: list[str] = []
        self.errors: list[str] = []
        self.secrets: list[str] = []

    # Reading

    def journals(self) -> list[tuple[str, Path]]:
        found = []
        for f in self.logseq._listdir(self.logseq.journals_dir):
            m = _JOURNAL_RE.fullmatch(f.name)
            if not m:
                continue
            try:
                day = datetime.date(*map(int, m.groups()))
            except ValueError:
                continue
            if day >= self.start:
                found.append((day.isoformat(), f))
        return sorted(found)

    def pages(self) -> list[Path]:
        if not self.logseq.pages_dir.exists():
            return []
        return sorted(f for f in self.logseq._listdir(self.logseq.pages_dir)
                      if f.suffix == ".md" and not f.name.startswith(".")
                      and f.stem.lower() not in self.skip_pages)

    def read(self, path: Path) -> str | None:
        """Unlike LogSeqReader._read, an unreadable file is an error and not an empty one."""
        try:
            return path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as err:
            self.errors.append(f"couldn't read {path.parent.name}/{path.name} ({type(err).__name__})")
            return None

    def clean(self, path: Path, text: str) -> tuple[list[str], set[int]]:
        lines = text.splitlines()
        skip, hits = secret_lines(lines)
        self.secrets += [f"{path.parent.name}/{path.name}:{n + 1}" for n in hits]
        return lines, skip

    # Writing

    def _place(self, kind: str, key: str, rel: str, source: str, content: str) -> None:
        """Write content to rel, unless the note there is no longer the one we wrote."""
        entry = self.state[kind].get(key, {})
        path = self.vault_dir / rel
        source_hash = digest(source)
        try:
            current = path.read_text(encoding="utf-8") if path.exists() else None
        except (OSError, UnicodeDecodeError) as err:
            self.errors.append(f"couldn't read {rel} ({type(err).__name__})")
            return
        body = lambda t: _PAGE_HEADER_RE.sub("", t).rstrip()  # noqa: E731

        if current is not None and body(current) in (body(content), source.rstrip()):
            pass  # already there, whoever wrote it
        elif current is None and not entry.get("out"):
            self.created.append(rel)
            if not self.dry_run:
                write_atomic(path, content)
            current = content
        elif current is not None and entry.get("out") == digest(current):
            self.changed.append(rel)
            if not self.dry_run:
                write_atomic(path, content)
            current = content
        else:
            why = "moved or deleted" if current is None else "edited" if entry.get("out") else "already there"
            self.conflicts.append(f"{rel} ({why} in Obsidian)")
            self.state[kind][key] = {**entry, "src": source_hash, "conflict": True}
            return
        self.state[kind][key] = {"src": source_hash, "out": digest(current)}

    def import_day(self, day: str, path: Path, text: str) -> None:
        if self.state["days"].get(day, {}).get("src") == digest(text):
            return
        lines, skip = self.clean(path, text)
        for task in self.logseq.parse_tasks(text):  # these go to the Planner
            skip |= set(range(task["start"], task["end"]))
        keep, drawer = [], False
        for n, line in enumerate(lines):
            bare = line.strip()
            if bare == ":LOGBOOK:":
                drawer = True
            hidden = drawer or n in skip or bare in ("", "-") or re.match(r"(?:id|collapsed):: ", bare)
            if bare == ":END:":
                drawer = False
            if not hidden:
                keep.append(line.rstrip())
        if not keep and not self.state["days"].get(day, {}).get("out"):
            self.state["days"][day] = {"src": digest(text)}
            return
        header = f"> Synced from LogSeq journal: `journals/{path.name}`\n\n"
        self._place("days", day, f"{NOTES_DIR}/{day}-logseq.md", text, header + "\n".join(keep) + "\n")

    def import_page(self, path: Path, text: str) -> None:
        if self.state["pages"].get(path.name, {}).get("src") == digest(text):
            return
        if secret_title(path.stem):
            self.secrets.append(f"pages/{path.name}:1 (whole page, because of its name)")
            self.state["pages"][path.name] = {**self.state["pages"].get(path.name, {}), "src": digest(text)}
            return
        lines, skip = self.clean(path, text)
        body = "\n".join(line for n, line in enumerate(lines) if n not in skip).rstrip()
        if not re.sub(r"[\s-]", "", body) and not self.state["pages"].get(path.name, {}).get("out"):
            self.state["pages"][path.name] = {"src": digest(text)}
            return
        header = (f"> Synced from LogSeq page: `pages/{path.name}`  \n"
                  f"> Sync date: {datetime.date.today()}\n\n")
        self._place("pages", path.name, f"{PAGES_DIR}/{path.name}", text, header + body + "\n")

    def tasks(self, path: Path, text: str, source: str) -> list[dict]:
        """LATER/TODO items, without those that hold a secret."""
        if source.startswith("page/") and secret_title(path.stem):
            return []
        skip, _ = secret_lines(text.splitlines())
        return [t for t in self.logseq.parse_tasks(text, source=source)
                if not skip & set(range(t["start"], t["end"]))]


# ── Task identity ─────────────────────────────────────────────────────────────

def _words(text: str) -> str:
    text = re.sub(r"\[\[|\]\]", " ", _URL_RE.sub(" ", text))
    return " ".join(re.findall(r"\w+", text.lower()))


def _urls(text: str) -> list[str]:
    return sorted({u.rstrip(").,;") for u in _URL_RE.findall(text)})


def task_key(task: dict) -> str:
    """Stays the same when lines above the task are added, or a link's title is typed later."""
    place = task["source"].rsplit(":", 1)[0]
    urls = _urls(task["task"])
    return digest("|".join([place, *(urls or [_words(task["task"])])]))[:16]


def in_planner(task: dict, planner_lines: list[str]) -> bool:
    """True when the Planner already has this task, for example from another machine."""
    urls, words = _urls(task["task"]), _words(task["task"])
    place = task["source"].rsplit(":", 1)[0]
    for line in planner_lines:
        if urls:
            if all(u in line for u in urls) and (place in line or words in _words(line)):
                return True
        elif place in line and words and _words(line).startswith(words):
            return True
    return False
