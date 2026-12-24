"""Git integration using only disposable local repositories."""

import json
import os
import shutil
import signal
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

from conftest import cli, make_project, wait_until
from darwinia import Workspace, worktree
from darwinia.archive import Archive
from darwinia.worktree import CheckoutBusyError, WorktreeManager, resolve_root


def git(root, *args):
    return subprocess.run(
        ["git", "-C", str(root), *args], check=True, text=True, capture_output=True
    ).stdout.strip()


def repository(root):
    root.mkdir(exist_ok=True)
    git(root, "init", "-q")
    git(root, "config", "user.name", "Test")
    git(root, "config", "user.email", "test@localhost")
    (root / "problem.md").write_text("Solve a puzzle")
    (root / "seed_legacy.py").write_text("legacy = True")
    (root / ".gitignore").write_text(".darwinia/\n*.local\n")
    git(root, "add", ".")
    git(root, "commit", "-qm", "Initial puzzle")
    (root / "verified_facts.md").write_text("A verified constraint")
    return WorktreeManager(Archive(root))


def submitted(manager, task, status="submitted"):
    with manager.archive.transaction() as db:
        db.execute("UPDATE worktrees SET status=? WHERE task_id=?", (status, task))


def reserve(ws, *agents):
    return ws.log_event("task_dispatched", "ops", "lead", {"agents": list(agents)}, "lab")["payload"]["generation"]


def checkout(ws, task, agent=None):
    return Path(ws.worktree.create("lab", task, agent_id=agent)["path"])


def send(ws, folder, agent, stage="full"):
    """Submit from a checkout or from the project folder, and return the generation."""
    return ws.submit(folder / "seed_legacy.py", island="lab", agent_id=agent, stage=stage)["generation"]


def statuses(ws):
    return {w["task_id"]: w["status"] for w in ws.worktree.list()}


def test_checkout_isolation_and_shared_archive(tmp_path):
    manager = repository(tmp_path)
    a = manager.create("island-genesis", "new", agent_id="maker")
    b = manager.create("island-legacy", "old")
    new, old = Path(a["path"]), Path(b["path"])
    assert new == tmp_path / ".darwinia/worktrees/new"
    assert git(new, "branch", "--show-current") == "darwinia/island-genesis/new"
    assert git(old, "branch", "--show-current") == "darwinia/island-legacy/old"
    assert {p.name for p in new.iterdir()} == {".git", "problem.md", "verified_facts.md"}
    assert (old / "seed_legacy.py").exists()
    assert "seed_legacy.py" not in git(new, "log", "--name-only", "--pretty=format:")
    assert not git(new, "status", "--porcelain")
    assert manager.list() == [a, b]
    for checkout in (new, old):
        (checkout / "src").mkdir()
        assert resolve_root(checkout / "src") == tmp_path
        assert resolve_root(checkout) == tmp_path
    (new / "solver.py").write_text("answer = 42")
    assert not (old / "solver.py").exists()
    git(new, "add", "solver.py")
    git(new, "commit", "-qm", "New candidate")
    submitted(manager, "new")
    assert manager.prune("new")["status"] == "pruned"
    assert not new.exists() and old.exists()
    assert manager.list() == [b]
    assert len(manager.list(active_only=False)) == 2
    assert git(tmp_path, "branch", "--list", a["branch"])
    with manager.archive.read() as db:
        events = db.execute(
            "SELECT event_type FROM events WHERE event_type LIKE 'worktree_%' ORDER BY rowid"
        ).fetchall()
    assert [r["event_type"] for r in events] == [
        "worktree_created", "worktree_created", "worktree_pruned"
    ]


def test_prune_preserves_unsubmitted_dirty_and_ignored_files(tmp_path):
    manager = repository(tmp_path)
    task = manager.create("island-a", "one")
    tree = Path(task["path"])
    with pytest.raises(ValueError):
        manager.prune("one")
    with pytest.raises(ValueError):
        manager.prune("unmanaged")
    with pytest.raises(ValueError):
        manager.create("island-b", "one")
    submitted(manager, "one")
    (tree / "notes.local").write_text("private")
    with pytest.raises(ValueError, match="dirty"):
        manager.prune("one")
    (tree / "draft.py").write_text("draft")
    with pytest.raises(ValueError, match="dirty"):
        manager.prune("one")
    assert (tree / "notes.local").read_text() == "private"
    assert (tree / "draft.py").read_text() == "draft"
    clean = manager.create("island-b", "two")
    submitted(manager, "two")
    manager.prune("two", delete_branch=True)
    assert not git(tmp_path, "branch", "--list", clean["branch"])


def test_managed_and_external_nested_checkout(tmp_path):
    root = tmp_path / "repo"
    repository(root)
    nested = root / "example"
    nested.mkdir()
    manager = WorktreeManager(Archive(nested))
    tree = Path(manager.create("island-genesis", "task")["path"])
    assert resolve_root(tree) == nested
    other = tmp_path / "other"
    git(root, "worktree", "add", "-b", "foreign", str(other))
    (other / "example/sub").mkdir(parents=True)
    assert resolve_root(other / "example/sub") == nested
    assert resolve_root(other) == root
    assert resolve_root(nested) == nested


def test_non_git_discovery_and_invalid_names(tmp_path):
    folder = tmp_path / "offline"
    folder.mkdir()
    (tmp_path / "darwinia.yaml").touch()
    assert resolve_root(folder) == tmp_path
    manager = repository(tmp_path)
    for name in ("../escape", "-b", ".git", "a/b", "foo..bar", "a.lock", "a.LOCK"):
        with pytest.raises(ValueError):
            manager.create("clean", name)
        with pytest.raises(ValueError):
            manager.create(name, "clean")
    assert manager.list() == []


def test_force_prunes_submitted_cache_and_preserves_archive(tmp_path):
    manager = repository(tmp_path)
    record = manager.create("island-a", "cached")
    tree = Path(record["path"])
    solver = tree / "solver.py"
    solver.write_text("answer = 42\n")
    (tree / ".gitignore").write_text("__pycache__/\n")
    git(tree, "add", "solver.py", ".gitignore")
    git(tree, "commit", "-qm", "Save solver before cleanup")
    digest = manager.archive.snapshot(solver)
    submitted(manager, "cached")
    cache = tree / "__pycache__" / "solver.pyc"
    cache.parent.mkdir()
    cache.write_bytes(b"disposable")
    assert git(tree, "status", "--porcelain") == ""
    with pytest.raises(ValueError, match="dirty"):
        manager.prune("cached")
    assert cache.is_file()
    with pytest.raises(RuntimeError):
        manager.prune("cached", delete_branch=True, force=True)
    assert cache.is_file()
    assert manager.prune("cached", force=True)["status"] == "pruned"
    assert not tree.exists()
    assert git(tmp_path, "branch", "--list", record["branch"])
    assert manager.archive.blob_path(digest).read_text() == "answer = 42\n"
    assert manager.archive.events(event_type="worktree_pruned")[-1]["payload"]["force"] is True


def test_force_cannot_bypass_worktree_ownership(tmp_path):
    manager = repository(tmp_path)
    record = manager.create("island-a", "owned")
    tree = Path(record["path"])
    with pytest.raises(ValueError, match="submitted"):
        manager.prune("owned")
    with pytest.raises(ValueError, match="managed"):
        manager.prune("not-managed", force=True)
    submitted(manager, "owned")
    git(tree, "switch", "-c", "different-branch")
    with pytest.raises(ValueError, match="branch"):
        manager.prune("owned", force=True)
    assert tree.is_dir()
    assert manager.list()[0]["status"] == "submitted"


@pytest.mark.parametrize("bulk", [False, True])
def test_withdrawn_checkout_cli(tmp_path, monkeypatch, bulk):
    root = make_project(tmp_path / "workspace")
    ws = Workspace.init(root)
    island = "island-genesis"
    event = cli(root, "log", "--type", "task_dispatched", "--role", "orchestrator",
                "--agent", "lead", "--island", island, "--payload", '{"agents":["a"]}')
    record = cli(root, "worktree", "create", "--task-id", "research",
                 "--island", island, "--agent", "a")
    tree = Path(record["path"])
    (tree / "notes").write_text("disposable")
    cli(root, "log", "--type", "task_withdrawn", "--role", "orchestrator",
        "--agent", "a", "--island", island,
        "--payload", json.dumps({"generation": event["payload"]["generation"]}))
    assert ws.worktree.list()[0]["status"] == "withdrawn"
    assert not ws.archive.candidates()
    with monkeypatch.context() as environment:
        environment.setenv("GIT_DIR", str(root / ".git"))
        environment.setenv("GIT_WORK_TREE", str(root))
        if bulk:
            result = cli(root, "worktree", "prune-stale", "--force")
            assert result == {"scanned": 1, "pruned": 1, "skipped": 0, "failed": 0, "errors": {}}
        else:
            (tree / ".git").unlink()
            assert cli(root, "worktree", "prune", "research", "--force")["status"] == "pruned"
    assert cli(root, "worktree", "list") == []
    assert cli(root, "worktree", "list", "--all")[0]["status"] == "pruned"
    assert not tree.exists() and str(tree) not in git(root, "worktree", "list", "--porcelain")
    assert git(root, "branch", "--list", record["branch"])
    assert len(ws.archive.events(event_type="worktree_pruned")) == 1
    assert ws.worktree.prune_stale(force=True)["scanned"] == 0


def test_research_only_force_and_missing_directory(tmp_path):
    manager = repository(tmp_path)
    first = Path(manager.create("lab", "research")["path"])
    (first / "draft.local").write_text("ignored notes")
    assert manager.prune_stale(force=True)["skipped"] == 1
    assert manager.prune("research", force=True)["status"] == "pruned"
    assert not first.exists()
    second = Path(manager.create("lab", "gone")["path"])
    git(tmp_path, "worktree", "remove", str(second))
    assert manager.prune("gone", force=True)["status"] == "pruned"
    assert not manager.list()


def test_external_git_dir_and_linked_checkout(tmp_path, monkeypatch):
    root = make_project(tmp_path / "workspace")
    metadata = tmp_path / "metadata"
    git(root, "init", "--separate-git-dir", str(metadata))
    ws = Workspace.init(root)
    record = ws.worktree.create("lab", "detached-metadata")
    tree = Path(record["path"])
    assert Workspace.open(tree).root == root
    (root / ".git").unlink()
    monkeypatch.setenv("GIT_DIR", str(metadata))
    monkeypatch.setenv("GIT_WORK_TREE", str(root))
    assert Workspace.open(tree).root == root
    assert cli(root, "worktree", "prune", record["task_id"], "--force")["status"] == "pruned"
    assert not tree.exists() and not ws.worktree.list()
    assert git(root, "branch", "--show-current") != record["branch"]


def test_bulk_cleanup_only_terminal_tasks(tmp_path):
    root = make_project(tmp_path / "project")
    ws = Workspace.init(root)
    island = "island-legacy"
    for generation, state in enumerate(("withdrawn", "failed", "cancelled", "active"), 1):
        ws.worktree.create(island, state, agent_id="reused")
        ws.log_event("task_dispatched", "ops", "lead", {"agents": ["reused"]}, island)
        if state != "active":
            ws.log_event("task_" + state, "ops", "reused", {"generation": generation}, island)
    archived = ws.worktree.create(island, "archived")
    queued = ws.worktree.create(island, "queued")
    for record in (archived, queued):
        ws.submit(Path(record["path"]) / "seed_legacy.py", island=island,
                  agent_id=record["task_id"], wait=record is archived)
    with pytest.raises(ValueError, match="force"):
        ws.worktree.prune_stale()
    assert ws.worktree.prune_stale(force=True) == {
        "scanned": 6, "pruned": 4, "skipped": 2, "failed": 0, "errors": {},
    }
    ws.broker.run_worker()
    assert ws.worktree.prune_stale(force=True)["pruned"] == 1
    assert [w["task_id"] for w in ws.worktree.list()] == ["active"]
    assert ws.status()["islands"][island]["pending_dispatches"] == [
        {"generation": 4, "agent_id": "reused"}]


def test_prune_stale_continues_after_branch_mismatch(tmp_path):
    manager = repository(tmp_path)
    for task in ("changed", "safe"):
        manager.create("lab", task)
        submitted(manager, task, "withdrawn")
    changed = tmp_path / ".darwinia/worktrees/changed"
    git(changed, "switch", "-c", "retain")
    result = manager.prune_stale(force=True)
    assert result["pruned"] == result["failed"] == 1
    assert "branch" in result["errors"]["changed"]
    assert changed.exists() and [t["task_id"] for t in manager.list()] == ["changed"]


def test_old_withdrawal_does_not_prune_new_checkout(tmp_path):
    ws = Workspace.init(make_project(tmp_path / "old"))
    ws.log_event("task_dispatched", "ops", "lead", {"agents": ["a"]}, "lab")
    ws.worktree.create("lab", "old", agent_id="a")
    ws.log_event("task_withdrawn", "ops", "a", {"generation": 1}, "lab")
    ws.worktree.create("lab", "new", agent_id="a")
    with ws.archive.transaction() as db:
        db.execute("ALTER TABLE dispatches DROP COLUMN task_id")
        db.execute("UPDATE worktrees SET status='active'")
    reopened = Workspace.open(ws.root)
    assert reopened.worktree.prune_stale(force=True)["pruned"] == 1
    assert [w["task_id"] for w in reopened.worktree.list()] == ["new"]


def test_upgrade_spares_a_checkout_that_a_reservation_may_need(tmp_path):
    ws = Workspace.init(make_project(tmp_path / "old"))
    for _ in range(2):
        ws.log_event("task_dispatched", "ops", "lead", {"agents": ["a"]}, "lab")
    ws.worktree.create("lab", "only", agent_id="a")
    with pytest.warns(UserWarning, match="another reservation"):
        ws.log_event("task_withdrawn", "ops", "a", {"generation": 2}, "lab")
    with ws.archive.transaction() as db:
        db.execute("ALTER TABLE dispatches DROP COLUMN task_id")
    reopened = Workspace.open(ws.root)
    assert [w["status"] for w in reopened.worktree.list()] == ["active"]
    assert reopened.worktree.prune_stale(force=True)["pruned"] == 0


def install_hook(root, folder, name, script):
    """Run a script in one of Git's hooks, whatever hook folder the computer normally uses."""
    folder.mkdir(exist_ok=True)
    path = folder / name
    path.write_text("#!/bin/sh\n" + script)
    path.chmod(0o755)
    git(root, "config", "core.hooksPath", str(folder))


def test_moved_project_keeps_its_checkouts(tmp_path):
    ws = Workspace.init(make_project(tmp_path / "before"))
    ws.worktree.create("lab", "task")
    root = ws.root.rename(tmp_path / "after")
    tree = root / ".darwinia/worktrees/task"
    ws = Workspace.open(root)
    assert [w["path"] for w in ws.worktree.list()] == [str(tree)]
    assert Workspace.open(tree).root == root
    result = Workspace.open(tree).submit("seed_legacy.py", island="lab")
    assert result["valid"] and result["worktree_branch"] == "darwinia/lab/task"
    assert ws.worktree.prune("task", force=True)["status"] == "pruned"
    assert not tree.exists() and "task" not in git(root, "worktree", "list", "--porcelain")


def test_copied_project_leaves_the_original_alone(tmp_path):
    ws = Workspace.init(make_project(tmp_path / "original"))
    ws.worktree.create("lab", "task")
    root = tmp_path / "copy"
    shutil.copytree(ws.root, root, symlinks=True)
    tree = root / ".darwinia/worktrees/task"
    result = Workspace.open(tree).submit("seed_legacy.py", island="lab")
    copy = Workspace.open(root)
    assert [c.id for c in copy.archive.candidates()] == [result["id"]]
    assert ws.archive.candidates() == []
    with pytest.raises(ValueError, match="checked out"):
        copy.worktree.prune("task", force=True)
    assert Path(ws.worktree.list()[0]["path"], "problem.md").is_file()


def test_checkout_survives_a_failing_hook(tmp_path):
    manager = repository(tmp_path / "project")
    install_hook(manager.archive.root, tmp_path / "hooks", "post-checkout", "echo no network >&2; exit 1\n")
    with pytest.warns(UserWarning, match="no network"):
        record = manager.create("lab", "task")
    assert record["status"] == "active" and Path(record["path"], "problem.md").is_file()
    submitted(manager, "task")
    assert manager.prune("task")["status"] == "pruned"


@contextmanager
def slow_creation(manager, tmp_path):
    """Hold a creation in its checkout hook, and yield its pending result."""
    started, release = tmp_path / "started", tmp_path / "release"
    install_hook(manager.archive.root, tmp_path / "hooks", "post-checkout",
                 f"touch '{started}'\nwhile [ ! -e '{release}' ]; do sleep 0.05; done\n")
    with ThreadPoolExecutor(2) as pool:
        creation = pool.submit(manager.create, "lab", "slow")
        try:
            wait_until(started.exists)
            yield SimpleNamespace(result=creation.result, release=release, pool=pool)
        finally:
            release.touch()


def test_slow_checkout_does_not_block_other_commands(tmp_path):
    manager = repository(tmp_path / "project")
    with slow_creation(manager, tmp_path) as creation:
        with manager.archive.transaction(timeout=1) as db:
            manager.archive.emit(db, "note")
        assert [w["status"] for w in manager.list()] == ["creating"]
        creation.release.touch()
        assert creation.result(timeout=10)["status"] == "active"


def test_prune_waits_for_a_running_creation(tmp_path):
    manager = repository(tmp_path / "project")
    with slow_creation(manager, tmp_path) as creation:
        with pytest.raises(CheckoutBusyError, match="still creating"):
            with manager._exclusive("slow", timeout=0):
                pass
        assert manager.prune_stale(force=True)["skipped"] == 1
        removal = creation.pool.submit(manager.prune, "slow", force=True)
        with pytest.raises(TimeoutError):
            removal.result(timeout=0.5)
        creation.release.touch()
        assert creation.result(timeout=10)["status"] == "active"
        assert removal.result(timeout=10)["status"] == "pruned"
    state = manager.archive.state / "worktrees"
    assert manager.list() == [] and list(state.iterdir()) == []
    assert "slow" not in git(manager.archive.root, "worktree", "list")


@pytest.mark.parametrize("cleanup", ["finished", "stopped", "failed"])
def test_interrupted_creation(tmp_path, monkeypatch, cleanup):
    manager = repository(tmp_path)
    create = manager._checkout

    def interrupt(*args):
        raise KeyboardInterrupt

    def fail(*args):
        raise OSError("Resource busy")

    with monkeypatch.context() as patch, pytest.raises(KeyboardInterrupt):
        patch.setattr(manager, "_checkout", lambda *args: [create(*args), interrupt()])
        if cleanup != "finished":
            patch.setattr(manager, "_delete", interrupt if cleanup == "stopped" else fail)
        manager.create("lab", "task")
    if cleanup != "finished":
        assert [w["status"] for w in manager.list()] == ["creating"]
        assert manager.prune_stale(force=True)["skipped"] == 1  # Another process may still be at work.
        assert manager.prune("task", force=True, delete_branch=True)["status"] == "pruned"
    assert not git(tmp_path, "branch", "--list", "darwinia/*") and not manager.list()
    assert "task" not in git(tmp_path, "worktree", "list")
    assert list((tmp_path / ".darwinia/worktrees").iterdir()) == []


def test_interruption_after_the_creation_was_recorded(tmp_path, monkeypatch):
    manager = repository(tmp_path)
    transaction = manager.archive.transaction

    @contextmanager
    def interrupted(**options):
        with transaction(**options) as db:
            yield db
        if options:  # Only the last step of a creation has a time limit of its own.
            raise KeyboardInterrupt

    with monkeypatch.context() as patch, pytest.raises(KeyboardInterrupt):
        patch.setattr(manager.archive, "transaction", interrupted)
        manager.create("lab", "task")
    assert manager.list()[0]["status"] == "active"
    assert (tmp_path / ".darwinia/worktrees/task/problem.md").is_file()


def test_second_signal_does_not_disturb_the_cleanup(tmp_path):
    root = make_project(tmp_path / "project")
    ws = Workspace.init(root)
    started, cleaning, go = (tmp_path / name for name in ("started", "cleaning", "go"))
    hooks = tmp_path / "hooks"
    install_hook(root, hooks, "post-checkout", f"touch '{started}'; sleep 5\n")
    # This hook runs while Git holds the locks for deleting the branch.
    install_hook(root, hooks, "reference-transaction", f"""[ $1 = prepared ] || exit 0
while read old new name; do case $name$new in refs/heads/darwinia/lab/task0000*)
  touch '{cleaning}'; until [ -e '{go}' ]; do sleep 0.05; done;; esac; done\n""")
    process = subprocess.Popen(["darwinia", "worktree", "create", "--island", "lab", "--task-id", "task"], cwd=root,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    try:
        wait_until(started.exists)
        process.terminate()
        wait_until(cleaning.exists)
        os.killpg(process.pid, signal.SIGTERM)
        time.sleep(0.2)
    finally:
        go.touch()
    assert process.wait(timeout=10) == 143 and ws.worktree.list() == []
    assert not git(root, "branch", "--list", "darwinia/*") and not list((root / ".git").rglob("*.lock"))


def test_killed_creation_does_not_give_up_another_branch(tmp_path):
    """Git finishes a checkout on its own after its command has been killed, and then an agent uses it."""
    manager = repository(tmp_path)
    tree = manager.create("lab", "task")["path"]
    submitted(manager, "task", "creating")
    git(tree, "switch", "-qc", "own-work")
    with pytest.raises(ValueError, match="does not have darwinia/lab/task checked out"):
        manager.prune("task", force=True)
    git(tree, "switch", "-q", "darwinia/lab/task")
    assert manager.prune("task", force=True)["status"] == "pruned" and not Path(tree).exists()


def test_stopped_git_leaves_no_locks(tmp_path):
    root = make_project(tmp_path / "project")
    ws = Workspace.init(root)
    started = tmp_path / "started"  # This hook runs while Git holds the lock of the new branch.
    install_hook(root, tmp_path / "hooks", "reference-transaction",
                 f"[ $1 != prepared ] || [ -e '{started}' ] || {{ touch '{started}'; sleep 5; }}\n")
    create = ["worktree", "create", "--island", "lab", "--task-id", "task"]
    process = subprocess.Popen(["darwinia", *create], cwd=root, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    wait_until(started.exists)
    process.terminate()
    process.wait(timeout=10)
    assert ws.worktree.list() == [] and not list((root / ".git").rglob("*.lock"))
    assert cli(root, *create)["status"] == "active"


@pytest.mark.parametrize("number,left", [(signal.SIGTERM, []), (signal.SIGKILL, ["creating"])])
def test_creation_that_is_stopped_inside_git(tmp_path, number, left):
    root = make_project(tmp_path / "project")
    ws = Workspace.init(root)
    # This filter runs while Git writes the files, before it has finished the checkout.
    started = tmp_path / "started"
    git(root, "config", "filter.slow.smudge", f"touch '{started}'; sleep 5; cat")
    (root / ".gitattributes").write_text("*.md filter=slow\n")
    git(root, "add", ".gitattributes")
    git(root, "commit", "-qm", "Slow filter")
    create = ["worktree", "create", "--island", "lab", "--task-id", "task"]
    process = subprocess.Popen(["darwinia", *create], cwd=root, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    wait_until(started.exists)
    process.send_signal(number)
    process.wait(timeout=10)
    assert [w["status"] for w in ws.worktree.list()] == left
    if left:
        cli(root, "worktree", "prune", "task", "--force", "--delete-branch")
    folder = ws.archive.state / "worktrees"
    assert list(folder.iterdir()) == [] and not git(root, "branch", "--list", "darwinia/*")
    assert "task" not in git(root, "worktree", "list") and not list((root / ".git").rglob("*.lock"))
    git(root, "config", "--unset", "filter.slow.smudge")
    if not left:
        assert cli(root, *create)["status"] == "active"


def test_failed_creation_can_be_repeated(tmp_path):
    manager = repository(tmp_path)
    with pytest.raises(ValueError, match="Cannot use base ref 'missing'"):
        manager.create("lab", "task", base_ref="missing")
    assert manager.list() == [] and not git(tmp_path, "branch", "--list", "darwinia/*")
    git(tmp_path, "branch", "darwinia/lab/task")
    with pytest.raises(ValueError, match="already exists"):
        manager.create("lab", "task")
    assert git(tmp_path, "branch", "--list", "darwinia/lab/task")  # Somebody else's branch.
    git(tmp_path, "branch", "-d", "darwinia/lab/task")
    folder = tmp_path / ".darwinia/worktrees/task"
    folder.mkdir()  # For example, a hook's installer has gone on after its command was stopped.
    with pytest.raises(ValueError, match="not for a task with this name"):
        manager.create("lab", "task")
    with pytest.raises(ValueError, match="remove that folder yourself"):
        manager.prune("task", force=True)
    folder.rmdir()
    assert manager.create("lab", "task")["status"] == "active"


def test_prune_while_git_gives_up_a_killed_creation(tmp_path, monkeypatch):
    manager = repository(tmp_path)
    tree = Path(manager.create("lab", "task")["path"])
    with manager.archive.transaction() as db:
        db.execute("UPDATE worktrees SET status='creating'")
    erase = manager._erase
    monkeypatch.setattr(manager, "_erase", lambda target: [erase(target), git(tmp_path, "worktree", "prune")])
    manager.prune("task", force=True, delete_branch=True)
    assert not tree.exists() and manager.list() == [] and not git(tmp_path, "branch", "--list", "darwinia/*")


def test_prune_can_be_repeated_after_git_has_failed(tmp_path, monkeypatch):
    manager = repository(tmp_path)
    manager.create("lab", "task")
    run = worktree._git

    def refuse(root, *args, **options):
        if args[:2] == ("worktree", "remove"):
            raise RuntimeError("Permission denied")
        return run(root, *args, **options)

    with monkeypatch.context() as patch, pytest.raises(RuntimeError, match="Permission denied"):
        patch.setattr(worktree, "_git", refuse)
        manager.prune("task", force=True)
    assert manager.list()[0]["status"] == "active"
    manager.prune("task", force=True)
    assert manager.list() == [] and "darwinia/lab/task" not in git(tmp_path, "worktree", "list")


def test_branch_that_another_workspace_creates_at_the_same_time(tmp_path, monkeypatch):
    manager = repository(tmp_path)
    check = manager._check_unused

    def overtaken(target, branch):
        check(target, branch)
        git(tmp_path, "branch", branch)

    monkeypatch.setattr(manager, "_check_unused", overtaken)
    with pytest.raises(RuntimeError, match="already exists"):
        manager.create("lab", "task")
    assert git(tmp_path, "branch", "--list", "darwinia/lab/task") and manager.list() == []


def test_names_that_differ_only_in_letter_case(tmp_path):
    manager = repository(tmp_path)
    tree = Path(manager.create("lab", "Task")["path"])
    with pytest.raises(ValueError, match="No matching managed worktree") as failure:
        manager.prune("task", force=True)
    assert "remove that folder" not in str(failure.value) and tree.is_dir()


def test_git_record_of_an_earlier_workspace(tmp_path):
    first = repository(tmp_path)
    first.create("lab", "task")
    first.archive.state.rename(tmp_path / "earlier")
    manager = WorktreeManager(Archive(tmp_path))
    with pytest.raises(ValueError, match="worktree prune"):
        manager.create("other", "task")
    assert manager.list() == [] and not git(tmp_path, "branch", "--list", "darwinia/other/*")
    git(tmp_path, "worktree", "prune")
    assert Path(manager.create("other", "task")["path"], "problem.md").is_file()


@pytest.mark.parametrize("folder", ["bare.git", "hub/.git"])
def test_project_in_a_checkout_of_a_bare_repository(tmp_path, folder):
    source, bare, root = make_project(tmp_path / "source"), tmp_path / folder, tmp_path / "main"
    git(source, "clone", "-q", "--bare", str(source), str(bare))
    git(bare, "config", "user.name", "Test")
    git(bare, "config", "user.email", "test@localhost")
    git(bare, "worktree", "add", str(root))
    ws = Workspace.init(root)
    assert ws.root == root
    for island in ("lab", "island-genesis"):
        assert Workspace.open(ws.worktree.create(island, island)["path"]).root == root


def test_linked_checkout_shares_the_primary_workspace(tmp_path):
    root, linked = make_project(tmp_path / "primary"), tmp_path / "linked"
    git(root, "worktree", "add", str(linked))
    with pytest.raises(ValueError, match=f"Run darwinia init in {root}"):
        Workspace.init(linked)
    assert not (root / ".darwinia").exists() and not (linked / ".darwinia").exists()
    Workspace.init(root)
    assert Workspace.init(linked).root == Workspace.open(linked).root == root


def test_merged_branch_is_deleted_whatever_its_upstream(tmp_path):
    manager = repository(tmp_path / "project")
    root = manager.archive.root
    git(root, "init", "-q", "--bare", str(tmp_path / "remote.git"))
    git(root, "remote", "add", "origin", str(tmp_path / "remote.git"))
    record = manager.create("lab", "task")
    tree = Path(record["path"])
    git(tree, "push", "-q", "-u", "origin", record["branch"])
    (tree / "new.py").write_text("answer = 42")
    git(tree, "add", "new.py")
    git(tree, "commit", "-qm", "Improve the answer")
    submitted(manager, "task")
    with pytest.raises(RuntimeError, match="not in HEAD"):
        manager.prune("task", delete_branch=True)
    assert tree.is_dir() and manager.list()[0]["status"] == "submitted"
    git(root, "merge", "-q", record["branch"])
    manager.prune("task", delete_branch=True)
    assert not tree.exists() and not git(root, "branch", "--list", record["branch"])


def test_tag_does_not_stand_in_for_the_branch(tmp_path):
    manager = repository(tmp_path)
    tree = Path(manager.create("lab", "task")["path"])
    git(tree, "tag", "darwinia/lab/task")
    (tree / "solver.py").write_text("answer = 42")
    git(tree, "add", ".")
    git(tree, "commit", "-qm", "Better solver")
    submitted(manager, "task")
    with pytest.raises(RuntimeError, match="not in HEAD"):
        manager.prune("task", delete_branch=True)
    assert tree.is_dir() and git(tmp_path, "branch", "--list", "darwinia/lab/task")


@pytest.mark.skipif(os.geteuid() == 0, reason="Root can open every folder")
def test_unreadable_folder_blocks_a_plain_prune(tmp_path):
    manager = repository(tmp_path)
    tree = Path(manager.create("lab", "task")["path"])
    submitted(manager, "task")
    folder = tree / "results"
    folder.mkdir()
    (folder / "notes.md").write_text("Git does not mention this folder")
    folder.chmod(0o300)
    try:
        with pytest.raises(ValueError, match="unreadable folder"):
            manager.prune("task")
    finally:
        folder.chmod(0o700)
    assert (folder / "notes.md").is_file() and manager.list()[0]["status"] == "submitted"


@pytest.mark.skipif(os.geteuid() == 0, reason="Root can open every folder")
def test_inaccessible_checkout_of_somebody_else(tmp_path):
    manager = repository(tmp_path / "project")
    private = tmp_path / "private"
    git(tmp_path / "project", "worktree", "add", "-q", private / "theirs", "-b", "theirs")
    private.chmod(0)
    try:
        tree = Path(manager.create("lab", "task")["path"])
        submitted(manager, "task")
        assert manager.prune("task")["status"] == "pruned" and not tree.exists()
    finally:
        private.chmod(0o700)
    assert (private / "theirs/problem.md").is_file()


def test_file_saved_while_prune_waits_for_the_archive(tmp_path, monkeypatch):
    manager = repository(tmp_path)
    tree = Path(manager.create("lab", "task")["path"])
    submitted(manager, "task")
    check = manager._check

    def slow(*args):
        result = check(*args)
        (tree / "analysis.md").write_text("Saved after the check")
        return result

    monkeypatch.setattr(manager, "_check", slow)
    with pytest.raises(ValueError, match="dirty"):
        manager.prune("task")
    assert (tree / "analysis.md").is_file() and manager.list()[0]["status"] == "submitted"


def test_force_removes_read_only_folders(tmp_path):
    manager = repository(tmp_path)
    tree = Path(manager.create("lab", "task")["path"])
    cache = tree / "modules/cache"
    cache.mkdir(parents=True)
    (cache / "module.txt").write_text("cached")
    cache.chmod(0o555)
    assert manager.prune("task", force=True)["status"] == "pruned"
    assert not tree.exists()


def test_mounted_volume_is_never_emptied(tmp_path, monkeypatch):
    manager = repository(tmp_path)
    data = Path(manager.create("lab", "task")["path"], "data")
    data.mkdir()
    (data / "run.csv").write_text("measured once")
    stat = Path.stat

    def mounted(path, **options):
        result = stat(path, **options)
        return SimpleNamespace(st_dev=-1, st_mode=result.st_mode) if path == data else result

    monkeypatch.setattr(Path, "stat", mounted)
    with pytest.raises(ValueError, match="volume is mounted"):
        manager.prune("task", force=True)
    assert (data / "run.csv").is_file() and manager.list()[0]["status"] == "active"


@pytest.mark.parametrize("kind", ["submodule", "nested"])
def test_commits_inside_the_checkout_need_force(tmp_path, kind):
    library, root = tmp_path / "library", tmp_path / "project"
    repository(library)
    manager = repository(root)
    if kind == "submodule":
        git(root, "-c", "protocol.file.allow=always", "submodule", "--quiet", "add", str(library), "part")
        git(root, "commit", "-qm", "Use the library")
    # A submodule that nobody has filled is no reason to keep a checkout.
    submitted_empty = Path(manager.create("lab", "empty")["path"])
    submitted(manager, "empty")
    assert manager.prune("empty")["status"] == "pruned" and not submitted_empty.exists()

    tree = Path(manager.create("lab", "task")["path"])
    part = tree / "part"
    if kind == "submodule":
        git(tree, "-c", "protocol.file.allow=always", "submodule", "--quiet", "update", "--init")
    else:
        git(tree, "clone", "-q", str(library), str(part))
    git(part, "-c", "user.name=T", "-c", "user.email=t@localhost", "commit", "-q", "--allow-empty", "-m", "Only copy")
    git(tree, "add", "part")
    git(tree, "commit", "-qm", "Improve the library")
    submitted(manager, "task")
    assert git(tree, "status", "--porcelain", "--ignored") == ""
    with pytest.raises(ValueError, match="submodule or another repository"):
        manager.prune("task")
    assert git(part, "log", "-1", "--format=%s") == "Only copy"
    if kind == "submodule":
        git(tree, "submodule", "--quiet", "deinit", "--force", "part")  # The commit now exists only in .git.
        with pytest.raises(ValueError, match="submodule or another repository"):
            manager.prune("task")
    assert manager.prune("task", force=True)["status"] == "pruned"


def test_checkout_that_became_a_repository_is_kept(tmp_path):
    manager = repository(tmp_path)
    tree = Path(manager.create("lab", "task")["path"])
    (tree / ".git").rename(tmp_path / "pointer")
    git(tree, "init", "-q")
    submitted(manager, "task", "withdrawn")
    with pytest.raises(ValueError, match="repository of its own"):
        manager.prune("task", force=True)
    assert list(manager.prune_stale(force=True)["errors"]) == ["task"]
    assert (tree / ".git/HEAD").is_file() and manager.list()[0]["status"] == "withdrawn"


def test_branch_that_is_also_open_elsewhere(tmp_path):
    root = tmp_path / "project"
    manager = repository(root)
    for task, status in (("moved", "withdrawn"), ("both", "submitted")):
        manager.create("lab", task)
        submitted(manager, task, status)
    git(root, "worktree", "add", "-f", str(tmp_path / "a-review"), "darwinia/lab/both")
    assert manager.prune("both")["status"] == "pruned"
    git(root, "worktree", "move", str(root / ".darwinia/worktrees/moved"), str(tmp_path / "kept"))
    assert manager.prune_stale(force=True) == dict(scanned=1, pruned=1, failed=0, skipped=0, errors={})
    trees = git(root, "worktree", "list", "--porcelain")
    for name in ("a-review", "kept"):
        assert (tmp_path / name / "problem.md").is_file() and f"/{name}\n" in trees


def test_archive_beside_an_unusable_git_pointer(tmp_path):
    ws = Workspace.init(make_project(tmp_path / "project"))
    (ws.root / ".git").rename(tmp_path / "moved-away")
    (ws.root / ".git").write_text("gitdir: ../missing/.git/modules/project\n")
    (ws.root / "sub").mkdir()
    assert Workspace.open(ws.root / "sub").root == ws.root
    assert ws.submit("seed_legacy.py", island="lab")["valid"]
    (ws.root / ".darwinia").rename(tmp_path / "state")
    with pytest.raises(RuntimeError, match="not a git repository"):
        Workspace.open(ws.root)


def test_interrupted_plain_prune_leaves_the_checkout_alone(tmp_path, monkeypatch):
    manager = repository(tmp_path)
    tree = Path(manager.create("lab", "task")["path"])
    (tree / "solver.py").write_text("answer = 42  # not committed")
    submitted(manager, "task")
    seen = []

    def check(*args):
        seen.append(manager.list()[0]["status"])
        raise KeyboardInterrupt

    monkeypatch.setattr(manager, "_check_clean", check)
    with pytest.raises(KeyboardInterrupt):
        manager.prune("task")
    # A command that is killed here must not leave a status that allows the sweep to delete everything.
    assert seen == ["submitted"] and manager.list()[0]["status"] == "submitted"


def test_locked_checkout_is_kept(tmp_path):
    manager = repository(tmp_path)
    tree = manager.create("lab", "task")["path"]
    git(tmp_path, "worktree", "lock", tree)
    with pytest.raises(ValueError, match="worktree unlock"):
        manager.prune("task", force=True)
    assert Path(tree, "problem.md").is_file() and manager.list()[0]["status"] == "active"


@pytest.mark.parametrize("state", ["queued", "running"])
def test_unfinished_job_protects_its_checkout(tmp_path, state):
    ws = Workspace.init(make_project(tmp_path / "project"))
    tree = Path(ws.worktree.create("lab", "task")["path"])
    ws.submit(tree / "seed_legacy.py", island="lab", wait=False)
    with ws.archive.transaction() as db:
        db.execute("UPDATE jobs SET status=?", (state,))
    assert ws.worktree.prune_stale(force=True)["skipped"] == 1 and tree.is_dir()
    with ws.archive.transaction() as db:
        db.execute("UPDATE jobs SET status='done'")
    assert ws.worktree.prune_stale(force=True)["pruned"] == 1 and not tree.exists()


def test_quick_check_leaves_its_checkout_in_use(tmp_path):
    ws = Workspace.init(make_project(tmp_path / "project"))
    ws.log_event("task_dispatched", "ops", "lead", {"agents": ["a"]}, "lab")
    tree = Path(ws.worktree.create("lab", "task", agent_id="a")["path"])
    ws.submit(tree / "seed_legacy.py", island="lab", agent_id="a", stage="smoke")
    assert ws.worktree.prune_stale(force=True)["skipped"] == 1 and tree.is_dir()
    ws.submit(tree / "seed_legacy.py", island="lab", agent_id="a")
    assert ws.worktree.prune_stale(force=True)["pruned"] == 1


@pytest.mark.parametrize("end", ["submission", "withdrawal"])
def test_plain_prune_after_a_quick_check(tmp_path, end):
    ws = Workspace.init(make_project(tmp_path / "project"))
    reserve(ws, "a")
    tree = checkout(ws, "task", "a")
    send(ws, tree, "a", "smoke")
    with pytest.raises(ValueError, match="Generation 1 still waits for a full submission"):
        ws.worktree.prune("task")
    assert tree.is_dir() and statuses(ws) == {"task": "submitted"}
    if end == "submission":
        send(ws, tree, "a")
    else:
        ws.log_event("task_withdrawn", "ops", "a", {"generation": 1}, "lab")
    assert ws.worktree.prune("task")["status"] == "pruned"


def test_plain_prune_after_a_quick_check_for_an_earlier_generation(tmp_path):
    ws = Workspace.init(make_project(tmp_path / "project"))
    send(ws, checkout(ws, "trial", "a"), "a", "smoke")
    reserve(ws, "a")
    with pytest.raises(ValueError, match="Generation 2 still waits for a full submission"):
        ws.worktree.prune("trial")  # The agent has no other checkout so far.
    checkout(ws, "task", "a")
    ws.worktree.prune("trial")
    assert statuses(ws) == {"task": "active"}


def test_sweep_waits_until_the_batch_is_complete(tmp_path):
    ws = Workspace.init(make_project(tmp_path / "project"))
    reserve(ws, "a", "slow")
    one, two = (checkout(ws, task, "a") for task in ("one", "two"))
    for tree in (one, two):
        send(ws, tree, "a", "smoke")
    assert ws.worktree.prune_stale(force=True)["pruned"] == 0  # The agent may still choose either variant.
    send(ws, one, "a")
    (one / "solver.py").write_text("answer = 42  # A correction, which belongs to the same generation")
    assert ws.worktree.prune_stale(force=True)["pruned"] == 0 and (one / "solver.py").is_file()
    assert send(ws, ws.root, "slow") == send(ws, ws.root, "slow") - 1 == 1
    assert ws.worktree.prune_stale(force=True)["pruned"] == 1 and two.is_dir()
    ws.worktree.prune("two")  # Nothing complete came from the other variant, so it has to be named.
    assert ws.worktree.list() == []


def test_sweep_keeps_a_checkout_with_quick_checks_only(tmp_path):
    ws = Workspace.init(make_project(tmp_path / "project"))
    tree = checkout(ws, "task", "a")
    send(ws, tree, "a", "proxy")
    (tree / "notes.md").write_text("Work goes on")
    assert ws.worktree.prune_stale(force=True)["skipped"] == 1 and (tree / "notes.md").is_file()
    send(ws, tree, "a")
    assert ws.worktree.prune_stale(force=True)["pruned"] == 1


def test_sweep_knows_the_agents_of_a_checkout(tmp_path):
    ws = Workspace.init(make_project(tmp_path / "project"))
    tree = checkout(ws, "helper")  # Without an agent of its own, it belongs to the agent with this name.
    send(ws, tree, "b")
    for agent in ("helper", "b"):  # But it was b who used it.
        generation = reserve(ws, agent)
        assert ws.worktree.prune_stale(force=True)["pruned"] == 0 and tree.is_dir()
        ws.log_event("task_withdrawn", "ops", agent, {"generation": generation}, "lab")
    reserve(ws, "c")
    assert ws.worktree.prune_stale(force=True)["pruned"] == 1 and not tree.exists()


def test_checkout_cannot_submit_while_it_is_removed(tmp_path):
    ws = Workspace.init(make_project(tmp_path / "project"))
    tree = Path(ws.worktree.create("lab", "task")["path"])
    with ws.archive.transaction() as db:
        db.execute("UPDATE worktrees SET status='pruning'")
    with pytest.raises(ValueError, match="already been pruned"):
        ws.submit(tree / "seed_legacy.py", island="lab")
    assert ws.archive.candidates() == [] and ws.broker.status()["queued"] == 0


def test_sweep_reports_failure_to_the_shell(tmp_path):
    ws = Workspace.init(make_project(tmp_path / "project"))
    tree = ws.worktree.create("lab", "task")["path"]
    git(tree, "switch", "-qc", "other")
    submitted(ws.worktree, "task", "withdrawn")
    result = subprocess.run(["darwinia", "worktree", "prune-stale", "--force", "--json"], cwd=ws.root,
                            capture_output=True, text=True, timeout=30)
    assert result.returncode == 1 and list(json.loads(result.stdout)["errors"]) == ["task"]


def test_checkout_uses_its_own_reservation(tmp_path):
    ws = Workspace.init(make_project(tmp_path / "project"))
    trees = {}
    for task in ("first", "second"):
        ws.log_event("task_dispatched", "ops", "lead", {"agents": ["a"]}, "lab")
        trees[task] = Path(ws.worktree.create("lab", task, agent_id="a")["path"])
    for task, generation in (("second", 2), ("first", 1)):
        result = ws.submit(trees[task] / "seed_legacy.py", island="lab", agent_id="a")
        assert result["generation"] == generation


def test_leftover_checkout_does_not_keep_a_reservation(tmp_path):
    ws = Workspace.init(make_project(tmp_path / "project"))
    reserve(ws, "a", "b")
    checkout(ws, "leftover", "a")
    used = checkout(ws, "used", "a")
    assert send(ws, used, "a") == send(ws, ws.root, "b") == 1
    reserve(ws, "a", "b")  # Pairing follows the order of creation, so this one belongs to the leftover.
    assert ws.worktree.prune_stale(force=True)["pruned"] == 0 and used.is_dir()
    assert send(ws, used, "a") == send(ws, ws.root, "b") == 2


@pytest.mark.parametrize("order", ["other used", "used other", "used"])
def test_submission_while_two_batches_are_open(tmp_path, order):
    """Everything from a checkout belongs to its own batch until this batch is complete."""
    ws = Workspace.init(make_project(tmp_path / "project"))
    reserve(ws, "a", "slow")
    trees = {task: checkout(ws, task, "a") for task in order.split()}
    assert send(ws, trees["used"], "a") == 1
    reserve(ws, "a", "b")
    assert send(ws, trees["used"], "a") == send(ws, trees["used"], "a", "smoke") == 1
    tree = trees.get("other") or checkout(ws, "other", "a")
    assert send(ws, tree, "a", "smoke") == send(ws, tree, "a") == 2


@pytest.mark.parametrize("managed", [False, True])
def test_correction_while_the_only_submission_of_its_batch_is_queued(tmp_path, managed):
    ws = Workspace.init(make_project(tmp_path / "project"))
    folder = checkout(ws, "task", "a") if managed else ws.root

    def queue(stage="full"):
        return ws.submit(folder / "seed_legacy.py", island="lab", agent_id="a", stage=stage, wait=False)["generation"]

    reserve(ws, "a")
    assert [queue(), queue("smoke"), queue()] == [1, 1, 1]
    ws.broker.run_worker()
    # Without a reservation, each submission is a generation of its own.
    assert [queue(), queue("smoke"), queue()] == [2, 3, 4]
    ws.broker.run_worker()
    with ws.archive.read() as db:
        assert db.execute("SELECT COUNT(*) FROM generations WHERE closed=1").fetchone()[0] == 4


def test_correction_leaves_the_reservation_of_an_older_checkout_alone(tmp_path):
    ws = Workspace.init(make_project(tmp_path / "project"))
    trees = {}
    for task, other in (("first", "b"), ("second", "c")):
        reserve(ws, "a", other)
        trees[task] = checkout(ws, task, "a")
    assert [send(ws, trees["second"], "a", stage) for stage in ("full", "full", "smoke")] == [2, 2, 2]
    assert send(ws, ws.root, "b") == 1
    assert [send(ws, trees["first"], "a", stage) for stage in ("smoke", "full")] == [1, 1]


@pytest.mark.parametrize("stage", ["smoke", "full"])
def test_late_correction_leaves_the_next_checkout_alone(tmp_path, stage):
    ws = Workspace.init(make_project(tmp_path / "project"))
    reserve(ws, "a", "b")
    first = checkout(ws, "first", "a")
    assert send(ws, first, "a") == send(ws, ws.root, "b") == 1
    reserve(ws, "a", "c")
    second = checkout(ws, "second", "a")
    assert send(ws, first, "a", stage) == 3  # Its own batch has already closed.
    assert send(ws, ws.root, "c") == send(ws, second, "a", "smoke") == 2
    ws.worktree.prune_stale(force=True)
    assert second.is_dir() and send(ws, second, "a") == 2


def test_late_correction_leaves_an_earlier_checkout_alone(tmp_path):
    ws = Workspace.init(make_project(tmp_path / "project"))
    trees = {}
    for task in ("first", "second"):
        reserve(ws, "a")
        trees[task] = checkout(ws, task, "a")
    assert [send(ws, trees[task], "a") for task in ("second", "second", "first")] == [2, 3, 1]


def test_reservation_that_names_a_pruned_checkout(tmp_path):
    ws = Workspace.init(make_project(tmp_path / "project"))
    first = checkout(ws, "first", "a")
    assert send(ws, first, "a") == 1
    reserve(ws, "a")
    checkout(ws, "second", "a")
    ws.worktree.prune("second", force=True)
    with ws.archive.transaction() as db:  # Earlier versions left the name behind.
        db.execute("UPDATE dispatches SET task_id='second' WHERE generation=2")
    assert ws.worktree.prune_stale(force=True)["pruned"] == 0 and first.is_dir()
    assert send(ws, first, "a") == 2


def test_complete_batch_accepts_no_more_submissions(tmp_path):
    ws = Workspace.init(make_project(tmp_path / "project"))
    reserve(ws, "slow")
    reserve(ws, "a", "b")
    agents = ("a", "a", "b", "a", "b")  # The batch is open until the third submission.
    assert [send(ws, ws.root, agent) for agent in agents] == [2, 2, 2, 3, 4]
    assert send(ws, ws.root, "slow") == 1
    with ws.archive.read() as db:
        assert db.execute("SELECT COUNT(*) FROM generations WHERE closed=1").fetchone()[0] == 4


def test_withdrawal_marks_a_checkout_only_without_doubt(tmp_path):
    ws = Workspace.init(make_project(tmp_path / "project"))
    for task in ("first", "second"):
        reserve(ws, "a")
        checkout(ws, task, "a")
    with pytest.warns(UserWarning, match="still has another reservation.*first, second"):
        ws.log_event("task_withdrawn", "ops", "a", {"generation": 1}, "lab")
    assert statuses(ws) == {"first": "active", "second": "active"}
    ws.worktree.prune("first", force=True)
    ws.log_event("task_withdrawn", "ops", "a", {"generation": 2}, "lab")
    assert statuses(ws) == {"second": "withdrawn"}


def test_withdrawal_can_name_the_checkout_of_another_reservation(tmp_path):
    ws = Workspace.init(make_project(tmp_path / "project"))
    trees = {}
    for task in ("kept", "abandoned"):
        reserve(ws, "a")
        trees[task] = checkout(ws, task, "a")
    ws.log_event("task_withdrawn", "ops", "a", {"generation": 1, "task_id": "abandoned"}, "lab")
    assert statuses(ws) == {"kept": "active", "abandoned": "withdrawn"}
    # The remaining reservation now belongs to the checkout that was kept.
    reserve(ws, "a")
    trees["new"] = checkout(ws, "new", "a")
    assert [send(ws, trees[task], "a") for task in ("new", "kept")] == [3, 2]


@pytest.mark.parametrize("named", [False, True])
def test_withdrawal_never_guesses_between_checkouts(tmp_path, named):
    ws = Workspace.init(make_project(tmp_path / "project"))
    ws.log_event("task_dispatched", "ops", "lead", {"agents": ["a"]}, "lab")
    for task in ("one", "two"):
        ws.worktree.create("lab", task, agent_id="a")

    def withdraw(**payload):
        ws.log_event("task_withdrawn", "ops", "a", {"generation": 1, **payload}, "lab")

    if named:
        with pytest.raises(ValueError, match="No open checkout 'three'"):
            withdraw(task_id="three")
        assert ws.status()["islands"]["lab"]["pending_dispatches"]
        withdraw(task_id="two")
    else:
        with pytest.warns(UserWarning, match="one, two"):
            withdraw()
    assert not ws.status()["islands"]["lab"]["pending_dispatches"]
    assert {w["task_id"]: w["status"] for w in ws.worktree.list()} == {
        "one": "active", "two": "withdrawn" if named else "active"}

    # The checkout that was kept serves the next reservation, and can be given up with it.
    if not named:
        ws.worktree.prune("two", force=True)
    ws.log_event("task_dispatched", "ops", "lead", {"agents": ["a"]}, "lab")
    ws.log_event("task_withdrawn", "ops", "a", {"generation": 2}, "lab")
    assert ws.worktree.list()[0]["status"] == "withdrawn"


@pytest.mark.parametrize("named", [False, True])
def test_withdrawal_after_a_quick_check_spares_the_next_checkout(tmp_path, named, recwarn):
    ws = Workspace.init(make_project(tmp_path / "project"))
    ws.log_event("task_dispatched", "ops", "lead", {"agents": ["a", "b"]}, "lab")
    checked = Path(ws.worktree.create("lab", "checked", agent_id="a")["path"])
    ws.submit(checked / "seed_legacy.py", island="lab", agent_id="a", stage="smoke")
    ws.worktree.create("lab", "next", agent_id="a")
    ws.log_event("task_withdrawn", "ops", "a", {"generation": 1, **({"task_id": "checked"} if named else {})}, "lab")
    assert {w["task_id"]: w["status"] for w in ws.worktree.list()} == {
        "checked": "withdrawn" if named else "submitted", "next": "active"}
    assert not recwarn.list  # The sweep removes a checkout with a finished quick check anyway.
    assert ws.worktree.prune_stale(force=True)["pruned"] == 1
    assert [w["task_id"] for w in ws.worktree.list()] == ["next"]


def test_withdrawal_keeps_a_checkout_that_another_reservation_may_need(tmp_path):
    ws = Workspace.init(make_project(tmp_path / "project"))
    for _ in range(2):
        ws.log_event("task_dispatched", "ops", "lead", {"agents": ["a"]}, "lab")
    ws.worktree.create("lab", "only", agent_id="a")
    with pytest.warns(UserWarning, match="still has another reservation"):
        ws.log_event("task_withdrawn", "ops", "a", {"generation": 1}, "lab")
    assert [w["status"] for w in ws.worktree.list()] == ["active"]
    with ws.archive.read() as db:
        assert db.execute("SELECT task_id FROM dispatches WHERE generation=2").fetchone()[0] == "only"
    # The remaining reservation now owns the checkout, so this withdrawal is clear.
    ws.log_event("task_withdrawn", "ops", "a", {"generation": 2}, "lab")
    assert [w["status"] for w in ws.worktree.list()] == ["withdrawn"]


def test_two_checkouts_follow_the_order_of_their_reservations(tmp_path):
    ws = Workspace.init(make_project(tmp_path / "project"))
    for _ in range(2):
        ws.log_event("task_dispatched", "ops", "lead", {"agents": ["a"]}, "lab")
    trees = [Path(ws.worktree.create("lab", task, agent_id="a")["path"]) for task in ("first", "second")]
    generations = [ws.submit(tree / "seed_legacy.py", island="lab", agent_id="a")["generation"]
                   for tree in reversed(trees)]
    assert generations == [2, 1]


def test_only_an_open_reservation_holds_a_checkout(tmp_path):
    ws = Workspace.init(make_project(tmp_path / "project"))
    ws.worktree.create("lab", "kept", agent_id="a")
    assert ws.submit("seed_legacy.py", island="lab", agent_id="a")["generation"] == 1  # From the project folder.
    new = Path(ws.worktree.create("lab", "new", agent_id="a")["path"])
    for _ in range(2):
        ws.log_event("task_dispatched", "ops", "lead", {"agents": ["a"]}, "lab")
    generations = [ws.submit(tree / "seed_legacy.py", island="lab", agent_id="a")["generation"]
                   for tree in (new, new.with_name("kept"))]
    assert generations == [3, 2]
