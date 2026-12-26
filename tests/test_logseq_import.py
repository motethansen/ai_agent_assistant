"""LogSeq → Obsidian sync, run end to end on temporary folders only."""

import os
import subprocess
import sys
from pathlib import Path

import pytest

import config
from agents import logseq_import as li
from agents import sync_agent

FAKE = "Zx9" + "aB3dE6gH" * 4  # made up, shaped like a token
PLANNER = "010 Planning/Planner.md"


class Env:
    def __init__(self, root: Path):
        self.graph, self.vault, self.out = root / "graph", root / "vault", root / "out"
        for d in (self.graph / "journals", self.graph / "pages", self.vault / "000 Inbox",
                  self.vault / "010 Planning"):
            d.mkdir(parents=True)
        self.planner = self.vault / PLANNER
        self.planner.write_text("top\n<!-- agent:inbox:start -->\n<!-- agent:inbox:end -->\nbottom\n")

    def journal(self, day, text):
        (self.graph / "journals" / f"{day}.md").write_text(text)

    def page(self, name, text, old=False):
        f = self.graph / "pages" / f"{name}.md"
        f.write_text(text)
        if old:
            os.utime(f, (1_700_000_000, 1_700_000_000))

    def note(self, day="2026-12-24"):
        return self.vault / "000 Inbox" / f"{day}-logseq.md"

    def page_note(self, name):
        return self.vault / "000 Inbox/LogSeq Pages" / f"{name}.md"

    def snapshot(self, folder):
        return {str(p.relative_to(folder)): (p.read_bytes(), p.stat().st_mtime_ns)
                for p in folder.rglob("*") if p.is_file()}

    run = staticmethod(lambda **kw: sync_agent.run(enrich=False, **kw))


@pytest.fixture
def env(tmp_path, monkeypatch):
    e = Env(tmp_path)
    monkeypatch.setattr(config, "_cache", {
        "WORKSPACE_DIR": str(e.vault), "LOGSEQ_DIR": str(e.graph),
        "OBSIDIAN_DASHBOARD_FILE": PLANNER, "LOGSEQ_IMPORT_FROM": "2026-12-24"})
    monkeypatch.setattr(sync_agent, "_STATE_FILE", e.out / "state.json")
    monkeypatch.setattr(sync_agent, "_LOCK_FILE", e.out / "lock")
    return e


def test_day_copied_while_empty_is_refreshed(env):
    env.journal("2026_12_24", "- ")
    env.run()
    assert not env.note().exists()
    env.journal("2026_12_24", "- graph notes https://example.com/graph\n\t- nested")
    assert env.run()["created"] == ["000 Inbox/2026-12-24-logseq.md"]
    assert "- graph notes https://example.com/graph\n\t- nested\n" in env.note().read_text()
    env.journal("2026_12_24", "- graph notes https://example.com/graph\n\t- nested\n- more")
    assert env.run()["changed"] == ["000 Inbox/2026-12-24-logseq.md"]
    assert env.note().read_text().count("example.com/graph") == 1
    assert "- more" in env.note().read_text()


def test_later_goes_to_planner_and_the_rest_to_the_note(env):
    env.journal("2026_12_24", "- LATER **07:22** buy milk\n  whole\n- plain text\n- WAITING on Bob")
    env.run()
    assert "buy milk" in env.planner.read_text() and "plain text" not in env.planner.read_text()
    note = env.note().read_text()
    assert "plain text" in note and "WAITING on Bob" in note
    assert "milk" not in note and "whole" not in note
    assert env.planner.read_text().startswith("top\n") and env.planner.read_text().endswith("bottom\n")


def test_no_duplicate_task_when_lines_move(env):
    env.journal("2026_12_24", "- LATER buy milk\n- LATER read https://example.com/a")
    env.run()
    env.journal("2026_12_24", "- new first line\n- LATER buy milk\n- LATER Good read https://example.com/a")
    assert env.run()["tasks_added"] == 0
    assert env.planner.read_text().count("buy milk") == 1


def test_task_already_imported_by_another_machine(env):
    env.planner.write_text("- [ ] A title — https://example.com/a  _(📅 2026-12-24 · journal/2026_12_24:7)_\n"
                           "- [ ] call Bob about it  _(📅 2026-12-20 · journal/2026_12_20:1)_\n")
    env.journal("2026_12_24", "- LATER https://example.com/a\n- LATER call Bob")
    assert env.run()["tasks_added"] == 1


def test_youtube_links_are_told_apart(env):
    env.journal("2026_12_24", "- LATER https://youtube.com/watch?v=aaa\n- LATER https://youtube.com/watch?v=bbb")
    assert env.run()["tasks_added"] == 2


def test_second_run_changes_nothing(env):
    env.journal("2026_12_24", "- LATER buy milk\n- text")
    env.page("Bread", "- flour")
    env.run()
    vault, out = env.snapshot(env.vault), env.snapshot(env.out)
    result = env.run()
    assert not (result["created"] or result["changed"] or result["tasks_added"])
    assert env.snapshot(env.vault) == vault and env.snapshot(env.out) == out


def test_logseq_is_never_written(env):
    env.journal("2026_12_24", "- LATER buy milk\n- text [[Bread]]")
    env.page("Bread", "- flour")
    before = env.snapshot(env.graph)
    env.run()
    assert env.snapshot(env.graph) == before


def test_older_days_are_left_out(env):
    env.journal("2026_12_23", "- old\n- LATER old task")
    env.journal("2026_12_24", "- new")
    assert env.run()["tasks_added"] == 0
    assert not env.note("2026-12-23").exists() and env.note().exists()


def test_new_and_changed_pages(env):
    env.page("Bread", "- flour")
    env.run()
    assert "- flour" in env.page_note("Bread").read_text()
    env.page("Bread", "- flour\n- water")
    env.run()
    assert "- water" in env.page_note("Bread").read_text()


def test_existing_page_copy_is_adopted_and_later_updated(env):
    env.page("Bread", "- flour")
    env.page_note("Bread").parent.mkdir()
    env.page_note("Bread").write_text(
        "> Synced from LogSeq page: `pages/Bread.md`  \n> Sync date: 2026-06-01\n\n- flour")
    before = env.page_note("Bread").read_text()
    r = env.run()
    assert not r["created"] and not r["conflicts"] and env.page_note("Bread").read_text() == before
    env.page("Bread", "- flour\n- water")
    env.run()
    assert "- water" in env.page_note("Bread").read_text()


def test_unknown_existing_note_is_a_conflict(env):
    env.note().write_text("my own note")
    env.journal("2026_12_24", "- text")
    assert env.run()["conflicts"] == 1
    assert env.note().read_text() == "my own note"


def test_edited_note_is_left_alone(env, capsys):
    env.journal("2026_12_24", "- text")
    env.page("Bread", "- flour")
    env.run()
    env.note().write_text(env.note().read_text() + "mine\n")
    env.page_note("Bread").write_text("mine")
    env.journal("2026_12_24", "- text\n- more")
    env.page("Bread", "- flour\n- water")
    capsys.readouterr()
    assert env.run()["conflicts"] == 2
    assert "more" not in env.note().read_text() and env.page_note("Bread").read_text() == "mine"
    assert "Conflict, left alone: 000 Inbox/2026-12-24-logseq.md (edited" in capsys.readouterr().out
    assert env.run()["conflicts"] == 2  # still counted, logged once
    assert "Conflict" not in capsys.readouterr().out


def test_moved_note_is_not_recreated(env):
    env.journal("2026_12_24", "- text")
    env.run()
    env.note().rename(env.vault / "filed.md")
    env.journal("2026_12_24", "- text\n- more")
    assert env.run()["conflicts"] == 1
    assert not env.note().exists()


def test_old_page_tasks_are_not_imported_again(env):
    env.page("Old", "- LATER ancient task", old=True)
    env.journal("2026_12_24", "- text")
    assert env.run()["tasks_added"] == 0
    env.page("Old", "- LATER ancient task\n- LATER fresh task")
    assert env.run()["tasks_added"] == 1
    assert "fresh task" in env.planner.read_text() and "ancient" not in env.planner.read_text()


@pytest.mark.parametrize("block", [
    f"- password: {FAKE}", f"- wifi password\n\t- {FAKE}", f"- password:\n- {FAKE}", f"- {FAKE}",
    f"- ghp_{FAKE}", f"- LATER save api key = {FAKE}", f"- LATER do this\n\t- token: {FAKE}",
    f"- API_KEY={FAKE}", f"- **Password**: {FAKE}", f"- postgres://me:{FAKE}@db.example.com/x",
    f"- recovery codes\n- {FAKE}\n- 1234-5678", f"- the password is {FAKE}",
    f"- https://example.com/?token={FAKE}",
    f"-----BEGIN OPENSSH PRIVATE KEY-----\n{FAKE}\n{FAKE}\n-----END OPENSSH PRIVATE KEY-----",
])
def test_secrets_never_leave_logseq(env, capsys, block):
    env.journal("2026_12_24", f"- before\n{block}\n- see you after lunch")
    env.page("Keys", f"- before\n{block}\n- see you after lunch")
    r = env.run()
    everything = "".join(p.read_text() for d in (env.vault, env.out) for p in d.rglob("*") if p.is_file())
    out = capsys.readouterr().out
    assert FAKE not in everything and FAKE not in out
    assert r["secrets_skipped"] >= 2 and "journals/2026_12_24.md:" in out
    for f in (env.note(), env.page_note("Keys")):
        assert "before" in f.read_text() and "see you after lunch" in f.read_text()


@pytest.mark.parametrize("codes", [
    ["482915736", "571846293", "693127485"], ["ab12c-3de4f", "gh56i-7jk8l", "mn90o-1pq2r"],
    ["4829 1573", "5718 4629", "6931 2748"],
])
@pytest.mark.parametrize("prefix", ["- ", "  "])
def test_unlabelled_code_lists_are_left_out(env, codes, prefix):
    env.page("Misc", "- before\n-\n" + "\n".join(prefix + c for c in codes) + "\n- see you after lunch")
    env.run()
    note = env.page_note("Misc").read_text()
    assert not any(c in note for c in codes) and "before" in note and "see you after lunch" in note


def test_pages_left_out_by_name(env, capsys):
    env.page("Recovery codes", "- anything\n- LATER a task")
    env.page("Bank", "- account\n- LATER pay")
    env.journal("2026_12_24", "- [[Bank]] [[Recovery codes]]")
    config._cache["LOGSEQ_SKIP_PAGES"] = "bank, Other"
    assert env.run()["tasks_added"] == 0
    assert not env.page_note("Bank").exists() and not env.page_note("Recovery codes").exists()
    assert "pages/Recovery codes.md:1" in capsys.readouterr().out


@pytest.mark.parametrize("line", [
    "- https://www.linkedin.com/posts/someone_Some-Post-ugcPost-7431234567890123456-AbCd?rcm=ACoAAB12345678901234567",
    "- how passwords work", "- reset my password tomorrow", "- tokens per second", "- meeting 2026-12-24 at 10:30",
])
def test_ordinary_lines_are_kept(line):
    assert li.secret_lines([line]) == (set(), [])


def test_short_number_lists_are_kept():
    for text in (["2026-12-24", "2026-12-25", "2026-12-26"], ["chapter 1", "chapter 2", "chapter 3"],
                 ["milk", "bread", "butter"], ["482915736", "571846293"]):
        assert li.secret_lines([f"- {t}" for t in text]) == (set(), [])


def test_dry_run_writes_nothing(env):
    env.journal("2026_12_24", "- LATER buy milk\n- text")
    env.page("Bread", "- flour")
    before = env.snapshot(env.vault)
    r = env.run(dry_run=True)
    assert len(r["created"]) == 2 and r["changed"] == [PLANNER]
    assert env.snapshot(env.vault) == before and not sync_agent._STATE_FILE.exists()


def test_two_runs_at_once(env, capsys):
    env.journal("2026_12_24", "- text")
    env.out.mkdir()
    code = "import fcntl,sys,time;f=open(sys.argv[1],'a');fcntl.flock(f,fcntl.LOCK_EX);print('on',flush=True);time.sleep(30)"
    other = subprocess.Popen([sys.executable, "-c", code, str(sync_agent._LOCK_FILE)], stdout=subprocess.PIPE)
    try:
        other.stdout.readline()
        assert env.run()["locked"] and not env.note().exists()
        assert "another sync is still running" in capsys.readouterr().out
    finally:
        other.kill()
        other.wait()
    assert not env.run()["locked"] and env.note().exists()  # a dead run doesn't block the next


def test_unreadable_file_is_an_error_and_retried(env, capsys):
    from ui.commands import cmd_sync
    bad = env.graph / "journals" / "2026_12_24.md"
    bad.write_bytes(b"\xff\xfe bad")
    assert cmd_sync("") is False
    assert "FINISHED WITH ERRORS" in capsys.readouterr().out
    env.journal("2026_12_24", "- text")
    assert cmd_sync("") is True and env.note().exists()


def test_failed_run_is_visible(env, capsys, monkeypatch):
    from ui.commands import cmd_sync
    (env.graph / "journals").rmdir()
    assert cmd_sync("") is False
    assert "Sync FAILED: FileNotFoundError" in capsys.readouterr().out
    monkeypatch.setattr(sys, "argv", ["main.py", "--sync"])
    import main
    with pytest.raises(SystemExit) as e:
        main.main()
    assert e.value.code == 1


def test_damaged_state_stops_the_run(env):
    env.out.mkdir()
    sync_agent._STATE_FILE.write_text("{broken")
    env.journal("2026_12_24", "- text")
    with pytest.raises(ValueError):
        env.run()
    assert not env.note().exists()
