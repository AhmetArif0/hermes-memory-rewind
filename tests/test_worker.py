from __future__ import annotations

import os
import shutil
import subprocess
import sys
import textwrap
import time
from types import SimpleNamespace

import pytest
from conftest import PLUGIN_DIR, mrw

from memory_rewind.gitstore import REJOIN_REASON, GitStore
from memory_rewind.tracking import TrackingOptions
from memory_rewind.worker import take_snapshot


def test_queued_snapshot_lands_before_process_exit(home, data_dir, store):
    """A one-shot process that queues a snapshot and exits immediately must still record it."""
    code = textwrap.dedent(f"""
        import importlib.util, sys
        from pathlib import Path
        spec = importlib.util.spec_from_file_location(
            "mrw", {str(PLUGIN_DIR / "__init__.py")!r},
            submodule_search_locations=[{str(PLUGIN_DIR)!r}])
        mrw = importlib.util.module_from_spec(spec); sys.modules["mrw"] = mrw; spec.loader.exec_module(mrw)
        from mrw.worker import WORKER
        from mrw.tracking import TrackingOptions
        WORKER.submit(Path({str(home)!r}), Path({str(data_dir)!r}), TrackingOptions(), "turn end", "s1")
        # exit immediately, no explicit flush
    """)
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    proc = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, timeout=120)
    assert proc.returncode == 0, proc.stderr
    assert store.head() is not None, "the queued snapshot was lost at exit"
    assert store.log(limit=1)[0].subject == "turn end"


def test_worker_coalesces_requests_for_one_profile(home, data_dir, store, options):
    from memory_rewind.worker import SnapshotWorker
    worker = SnapshotWorker()
    for i in range(20):
        worker.submit(home, data_dir, options, f"after memory {i % 2}", f"s{i % 3}")
    assert worker.flush(timeout=60)
    assert 1 <= store.commit_count() <= 2  # at most the in-flight one plus one coalesced batch


def test_worker_records_provenance(home, data_dir, store, options):
    from memory_rewind.provenance import parse_body
    from memory_rewind.worker import SnapshotWorker
    worker = SnapshotWorker()
    worker.submit(home, data_dir, options, "after memory", "s1", platform="telegram",
                  call="memory: add (user)")
    assert worker.flush(timeout=60)
    newest = store.log(limit=1)[0]
    assert newest.subject == "after memory"
    origin = parse_body(newest.body)
    assert origin.calls == ["memory: add (user)"]
    assert origin.sessions == [("s1", "telegram")]


def test_request_merges_sessions_and_bounds_calls(home, data_dir, options):
    from memory_rewind.provenance import MAX_CALLS
    from memory_rewind.worker import SnapshotRequest
    request = SnapshotRequest(home, data_dir, options)
    request.add_session("s1", "")
    request.add_session("s2", "cli")
    request.add_session("s1", "telegram")  # learned later
    request.add_session("s1", "")  # an unknown platform never erases a known one
    assert request.sessions == {"s1": "telegram", "s2": "cli"}
    for i in range(MAX_CALLS + 5):
        request.add_call(f"memory: add ({i})")
    request.add_call("")
    assert len(request.calls) == MAX_CALLS and request.total_calls == MAX_CALLS + 5


# ── unchanged files: answered from their stats, without git ────────────────────────────────

@pytest.fixture
def git_calls(monkeypatch):
    calls = []
    real_run = GitStore._run

    def counting_run(self, args, **kwargs):
        calls.append(args[0])
        return real_run(self, args, **kwargs)

    monkeypatch.setattr(GitStore, "_run", counting_run)
    return calls


@pytest.fixture
def settled(snap, git_calls):
    """The newest version, after git has once found nothing to add to it."""
    head = snap("baseline")
    assert snap("checked by git") is None
    git_calls.clear()
    assert snap("unchanged") is None
    assert git_calls == [], "unchanged files must not cost a git call"
    return head


def _write(path, text, mtime_ns):
    path.write_text(text, newline="\n")
    os.utime(path, ns=(mtime_ns, mtime_ns))


def test_unchanged_turns_run_no_git(home, data_dir, store, git_calls, monkeypatch, caplog):
    """Through the callbacks Hermes calls at session and turn start."""
    monkeypatch.setattr(mrw, "resolve_home", lambda: home)
    monkeypatch.setattr(mrw, "resolve_data_dir", lambda: data_dir)
    hooks = {}
    mrw.register(SimpleNamespace(
        get_config=lambda _key, default: default, register_hook=hooks.__setitem__,
        register_command=lambda *_a, **_k: None, register_cli_command=lambda **_k: None))
    hooks["on_session_start"](session_id="s1", platform="cli")
    hooks["pre_llm_call"](session_id="s1", platform="cli")
    git_calls.clear()
    hooks["pre_llm_call"](session_id="s1", platform="cli")
    hooks["on_session_start"](session_id="s2", platform="cli")
    assert git_calls == [] and not caplog.records
    (home / "SOUL.md").write_text("edited between turns\n", newline="\n")
    hooks["pre_llm_call"](session_id="s2", platform="cli")
    newest = store.log(limit=1)[0]
    assert newest.subject == "turn start" and newest.changes == [("M", "SOUL.md")]


@pytest.mark.parametrize("edit,change", [
    (lambda home: _write(home / "SOUL.md", "You are Hermes, longer.\n",
                         (home / "SOUL.md").stat().st_mtime_ns), ("M", "SOUL.md")),
    (lambda home: _write(home / "SOUL.md", "You are Hermet.\n",
                         (home / "SOUL.md").stat().st_mtime_ns + 10**9), ("M", "SOUL.md")),
    (lambda home: (home / "skills" / "new.md").write_text("new", newline="\n"), ("A", "skills/new.md")),
    (lambda home: (home / "memories" / "USER.md").unlink(), ("D", "memories/USER.md")),
], ids=["size-only", "mtime-only", "new-file", "deleted-file"])
def test_a_change_after_unchanged_turns_is_recorded_at_once(home, store, snap, settled, edit, change):
    edit(home)
    assert snap("change")
    assert store.log(limit=1)[0].changes == [change]


@pytest.mark.skipif(os.name == "nt", reason="Windows has no executable bit, and st_ctime is the creation time")
@pytest.mark.parametrize("edit", [
    lambda soul: soul.chmod(0o755),
    lambda soul: _write(soul, "You are Hermet.\n", soul.stat().st_mtime_ns),
], ids=["executable-bit", "same-size-and-mtime"])
def test_a_change_only_ctime_shows_is_recorded(home, store, snap, settled, edit):
    edit(home / "SOUL.md")
    assert snap("change")
    assert store.log(limit=1)[0].changes == [("M", "SOUL.md")]


def test_stats_as_new_as_the_index_are_not_trusted(home, store, snap, git_calls, monkeypatch):
    """Coarse file timestamps: a second edit can leave size and mtime as they were."""
    same_tick = (int(time.time()) + 3600) * 10**9
    real_stage = GitStore._stage

    def stage_dated(self, index, files):
        tree = real_stage(self, index, files)
        os.utime(index, ns=(same_tick, same_tick))
        return tree

    monkeypatch.setattr(GitStore, "_stage", stage_dated)
    soul = home / "SOUL.md"
    _write(soul, "version A\n", same_tick)
    snap("A")
    assert snap("checked by git") is None
    git_calls.clear()
    assert snap("again") is None
    assert git_calls, "a file as new as the index was trusted"
    _write(soul, "version B\n", same_tick)
    assert snap("B")
    assert store.read_blob("HEAD", "SOUL.md") == b"version B\n"


@pytest.mark.parametrize("name", ["productivity/notes", "new"], ids=["recorded-skill", "new-skill"])
def test_a_skill_put_back_after_git_staged_is_recorded_next(home, store, snap, settled, monkeypatch, name):
    """Hermes moves a skill aside to update it and back when that fails. Its files keep their stats."""
    skill, aside = home / "skills" / name, home / "skill.bak"
    if name == "new":
        skill.mkdir()
        (skill / "SKILL.md").write_text("new", newline="\n")
    else:
        (home / "SOUL.md").write_text("changed", newline="\n")
    real_stage = GitStore._stage

    def stage_during_update(self, index, files):
        skill.rename(aside)
        if name != "new":
            shutil.copytree(aside, skill)
            (skill / "SKILL.md").write_text("a failed update", newline="\n")
        try:
            return real_stage(self, index, files)
        finally:
            shutil.rmtree(skill, ignore_errors=True)
            aside.rename(skill)

    with monkeypatch.context() as patch:
        patch.setattr(GitStore, "_stage", stage_during_update)
        snap("raced")
    assert snap("turn start")
    assert store.read_blob("HEAD", f"skills/{name}/SKILL.md") == (skill / "SKILL.md").read_bytes()


def test_other_options_or_another_history_reach_git(home, data_dir, store, settled, tmp_path):
    assert take_snapshot(home, tmp_path / "other-data", TrackingOptions(), ["baseline"])
    assert take_snapshot(home, data_dir, TrackingOptions(track_soul=False), ["soul off"])
    assert store.log(limit=1)[0].changes == [("D", "SOUL.md")]


def test_a_head_put_back_by_an_import_reaches_git(home, store, snap, settled, git_calls):
    (home / "SOUL.md").write_text("You are Hermes, v2.\n", newline="\n")
    time.sleep(0.05)  # the index must get a later file timestamp (they step by up to 16 ms)
    second = snap("second")
    assert snap("checked by git") is None
    git_calls.clear()
    assert snap("unchanged") is None and git_calls == []
    assert store._publish(settled, second)  # the marker stays: a backup from before markers existed
    assert snap("turn start") is None
    assert store.head() == second


def test_a_cut_off_tip_reaches_git_even_when_the_head_is_the_same(store, snap, settled):
    """Another process recorded a version, then an import put back the head this process knows."""
    soul_only = store._stage(store.data_dir / "index.tmp.other", ["SOUL.md"])
    cut_off = store._out(["commit-tree", soul_only, "-p", settled, "-m", "other"], with_worktree=False)
    (store.tips / cut_off).touch()
    rejoined = snap("turn start")
    assert store.log(limit=1)[0].subject == f"turn start; {REJOIN_REASON}"
    assert store._is_ancestor(cut_off, rejoined)


@pytest.mark.parametrize("damage", [
    lambda store: shutil.rmtree(store.tips),
    lambda store: (store.repo / "HEAD").unlink(),
    lambda store: store._run(["pack-refs", "--all"], with_worktree=False),
], ids=["marker-gone", "HEAD-gone", "ref-packed"])
def test_a_history_that_plain_files_cannot_confirm_reaches_git(store, snap, settled, git_calls, damage):
    damage(store)
    git_calls.clear()
    assert snap("turn start") is None
    assert git_calls
    assert store.head() == settled and os.listdir(store.tips) == [settled]


def test_a_version_git_cannot_list_does_not_fail_the_snapshot(store, snap):
    """Restore takes a snapshot first, and must still run on a partly damaged history."""
    head = snap("baseline")
    skills = store._out(["rev-parse", f"{head}:skills"], with_worktree=False)
    damaged = store.repo / "objects" / skills[:2] / skills[2:]
    damaged.chmod(0o644)
    damaged.unlink()
    assert snap("before restoring") is None


def test_a_forgotten_history_starts_again(store, snap, settled):
    store.destroy()
    assert snap("fresh")
