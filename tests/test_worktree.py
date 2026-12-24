"""Git integration using only disposable local repositories."""

import json
import shutil
import subprocess
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from conftest import cli, make_project, wait_until
from darwinia import Workspace
from darwinia.archive import Archive
from darwinia.worktree import WorktreeManager, resolve_root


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


def submitted(manager, task):
    with manager.archive.transaction() as db:
        db.execute("UPDATE worktrees SET status='submitted' WHERE task_id=?", (task,))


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
    for name in ("../escape", "-b", ".git", "a/b", "foo..bar", "a.lock"):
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
        submitted(manager, task)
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


def install_hook(root, folder, script):
    """Run a script after every checkout, whatever hook folder the computer normally uses."""
    folder.mkdir(exist_ok=True)
    path = folder / "post-checkout"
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
    install_hook(manager.archive.root, tmp_path / "hooks", "echo no network >&2; exit 1\n")
    with pytest.warns(UserWarning, match="no network"):
        record = manager.create("lab", "task")
    assert record["status"] == "active" and Path(record["path"], "problem.md").is_file()
    submitted(manager, "task")
    assert manager.prune("task")["status"] == "pruned"


def test_slow_checkout_does_not_block_other_commands(tmp_path):
    manager = repository(tmp_path / "project")
    started, release = tmp_path / "started", tmp_path / "release"
    install_hook(manager.archive.root, tmp_path / "hooks",
                 f"touch '{started}'\nwhile [ ! -e '{release}' ]; do sleep 0.05; done\n")
    with ThreadPoolExecutor(1) as pool:
        creation = pool.submit(manager.create, "lab", "slow")
        try:
            wait_until(started.exists)
            with manager.archive.transaction(timeout=1) as db:
                manager.archive.emit(db, "note")
            assert [w["status"] for w in manager.list()] == ["creating"]
        finally:
            release.touch()
        assert creation.result(timeout=10)["status"] == "active"


def test_killed_creation_can_be_cleaned_up(tmp_path, monkeypatch):
    manager = repository(tmp_path)
    checkout = manager._checkout

    def killed(*args):
        checkout(*args)
        raise KeyboardInterrupt

    with monkeypatch.context() as patch, pytest.raises(KeyboardInterrupt):
        patch.setattr(manager, "_checkout", killed)
        manager.create("lab", "task")
    assert [w["status"] for w in manager.list()] == ["creating"]
    assert manager.prune_stale(force=True)["skipped"] == 1  # Another process may still be at work.
    assert manager.prune("task", force=True)["status"] == "pruned"
    assert not (tmp_path / ".darwinia/worktrees/task").exists()


def test_failed_creation_can_be_repeated(tmp_path):
    manager = repository(tmp_path)
    with pytest.raises(ValueError, match="Cannot use base ref 'missing'"):
        manager.create("lab", "task", base_ref="missing")
    assert manager.list() == [] and not git(tmp_path, "branch", "--list", "darwinia/*")
    git(tmp_path, "branch", "darwinia/lab/task")
    with pytest.raises(RuntimeError, match="already exists"):
        manager.create("lab", "task")
    assert git(tmp_path, "branch", "--list", "darwinia/lab/task")  # Somebody else's branch.
    git(tmp_path, "branch", "-d", "darwinia/lab/task")
    assert manager.create("lab", "task")["status"] == "active"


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


def test_force_removes_read_only_folders(tmp_path):
    manager = repository(tmp_path)
    tree = Path(manager.create("lab", "task")["path"])
    cache = tree / "modules/cache"
    cache.mkdir(parents=True)
    (cache / "module.txt").write_text("cached")
    cache.chmod(0o555)
    assert manager.prune("task", force=True)["status"] == "pruned"
    assert not tree.exists()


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
    submitted(ws.worktree, "task")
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


def test_withdrawal_marks_the_checkout_of_its_own_reservation(tmp_path):
    ws = Workspace.init(make_project(tmp_path / "project"))
    for task in ("first", "second"):
        ws.log_event("task_dispatched", "ops", "lead", {"agents": ["a"]}, "lab")
        ws.worktree.create("lab", task, agent_id="a")
    ws.log_event("task_withdrawn", "ops", "a", {"generation": 1}, "lab")
    assert {w["task_id"]: w["status"] for w in ws.worktree.list()} == {"first": "withdrawn", "second": "active"}


@pytest.mark.parametrize("named", [False, True])
def test_withdrawal_never_guesses_between_checkouts(tmp_path, named):
    ws = Workspace.init(make_project(tmp_path / "project"))
    ws.log_event("task_dispatched", "ops", "lead", {"agents": ["a"]}, "lab")
    for task in ("one", "two"):
        ws.worktree.create("lab", task, agent_id="a")

    def withdraw(**payload):
        ws.log_event("task_withdrawn", "ops", "a", {"generation": 1, **payload}, "lab")

    if named:
        with pytest.raises(ValueError, match="No unused checkout 'three'"):
            withdraw(task_id="three")
        assert ws.status()["islands"]["lab"]["pending_dispatches"]
        withdraw(task_id="two")
    else:
        with pytest.warns(UserWarning, match="one, two"):
            withdraw()
    assert not ws.status()["islands"]["lab"]["pending_dispatches"]
    assert {w["task_id"]: w["status"] for w in ws.worktree.list()} == {
        "one": "active", "two": "withdrawn" if named else "active"}
