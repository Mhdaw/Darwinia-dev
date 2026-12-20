"""Git integration using only disposable local repositories."""

import subprocess
from pathlib import Path

import pytest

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
        manager.prune("owned", force=True)
    with pytest.raises(ValueError, match="managed"):
        manager.prune("not-managed", force=True)
    submitted(manager, "owned")
    git(tree, "switch", "-c", "different-branch")
    with pytest.raises(ValueError, match="branch"):
        manager.prune("owned", force=True)
    assert tree.is_dir()
    assert manager.list()[0]["status"] == "submitted"
