"""Git checkout lifecycle and discovery of the one primary Darwinia archive."""

import os
import re
import subprocess
from pathlib import Path

from .archive import Archive
from .models import now


def _git(root: Path, *args: str, data: bytes = b"") -> str:
    # Keep an explicit external Git directory for its own working tree only.
    # Linked checkouts must discover their own HEAD and index through -C.
    env = os.environ.copy()
    for key in ("GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_INDEX_FILE"):
        env.pop(key, None)
    if (os.environ.get("GIT_DIR") and not (root / ".git").exists()
            and Path(os.environ.get("GIT_WORK_TREE", ".")).resolve() == root):
        env["GIT_DIR"] = str(Path(os.environ["GIT_DIR"]).resolve())
        env["GIT_WORK_TREE"] = str(root)
    result = subprocess.run(
        ["git", "-C", str(root), *args], input=data, capture_output=True, env=env
    )
    if result.returncode:
        raise RuntimeError(result.stderr.decode(errors="replace").strip() or "Git operation failed")
    return result.stdout.decode(errors="surrogateescape").rstrip("\n")


def resolve_root(path: Path) -> Path:
    """Map even a subdirectory of a linked checkout to its primary workspace."""
    path = Path(path).resolve()
    if path.is_file():
        path = path.parent
    try:
        common, git_dir, checkout = _git(
            path, "rev-parse", "--path-format=absolute", "--git-common-dir", "--git-dir", "--show-toplevel"
        ).splitlines()
    except (RuntimeError, FileNotFoundError):
        # A Git repository is only required for worktree operations.
        primary = None
    else:
        tree = Path(checkout).resolve()
        primary = tree if git_dir == common else Path(common).resolve().parent
        if tree != primary:
            # Managed trees can belong to a nested workspace or have no YAML
            # in their checkout. The directory above .darwinia identifies it.
            if tree.parent.parts[-2:] == (".darwinia", "worktrees"):
                owner = tree.parents[2]
                if (owner / ".darwinia/archive.db").is_file() and (
                    owner.is_relative_to(primary)
                    or _git(owner, "rev-parse", "--path-format=absolute", "--git-common-dir") == common
                ):
                    return owner
            # An independently created linked checkout mirrors project paths.
            path = primary / path.relative_to(tree)
    for folder in (path, *path.parents):
        if (folder / ".darwinia/archive.db").is_file() or (folder / "darwinia.yaml").is_file():
            return folder
        if folder == primary:
            break
    return path


def _check_name(name: str) -> None:
    if (
        not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*", name)
        or ".." in name
        or name.endswith((".", ".lock"))
    ):
        raise ValueError(f"Invalid worktree name: {name!r}")


def _genesis_base(root: Path, facts) -> str:
    """Build a parentless commit containing only the two shared documents.

    This scopes the agent's initial files and branch history. Git worktrees
    still share an object database and are not a filesystem sandbox.
    """
    entries = []
    for name in ("problem.md", "verified_facts.md"):
        doc = root / name
        if doc.is_symlink():
            raise ValueError(f"Shared document cannot be a symbolic link: {name}")
        content = doc.read_bytes() if doc.is_file() else b""
        if name == "verified_facts.md" and facts:
            # Project verified facts into this checkout, keeping the user's notes intact.
            content += b"\n\n## Archived evidence\n\n"
            for fact in facts:
                content += f"- {fact['statement']} (evidence {fact['evidence_candidate_id'][:8]})\n".encode()
        if content or doc.is_file():
            oid = _git(root, "hash-object", "-w", "--stdin", data=content)
            entries.append(f"100644 blob {oid}\t{name}\n")
    tree = _git(root, "mktree", data="".join(entries).encode())
    return _git(
        root, "-c", "user.name=Darwinia", "-c", "user.email=darwinia@localhost",
        "commit-tree", tree, "-m", "Initialize quarantined Genesis workspace",
    )


class WorktreeManager:
    def __init__(self, archive: Archive):
        self.archive = archive

    def _path(self, task_id: str) -> Path:
        _check_name(task_id)
        target = self.archive.state / "worktrees" / task_id
        if target.resolve() != target.absolute() or target.is_symlink():
            raise ValueError("Managed worktree path cannot traverse a symbolic link")
        return target

    def create(
        self, island: str, task_id: str, base_ref: str = "HEAD", agent_id: str | None = None
    ) -> dict:
        _check_name(island)
        target = self._path(task_id)
        branch = f"darwinia/{island}/{task_id}"
        root = self.archive.root
        with self.archive.transaction() as db:
            if target.exists() or db.execute(
                "SELECT 1 FROM worktrees WHERE task_id=?", (task_id,)
            ).fetchone():
                raise ValueError(f"Worktree task already exists: {task_id}")
            self.archive.ensure_island(db, island)
            if island == "island-genesis":
                if base_ref != "HEAD":
                    raise ValueError("Genesis uses a clean root and cannot inherit a base branch")
                base = _genesis_base(root, self.archive.verified_facts(db))
            else:
                base = _git(root, "rev-parse", "--verify", "--end-of-options", base_ref + "^{commit}")
            _git(root, "worktree", "add", "-b", branch, str(target), base)
            record = dict(
                task_id=task_id, island=island, branch=branch, path=str(target),
                agent_id=agent_id, status="active", created_at=now(),
            )
            db.execute(
                """INSERT INTO worktrees(task_id,island,branch,path,agent_id,status,created_at)
                   VALUES(:task_id,:island,:branch,:path,:agent_id,:status,:created_at)""",
                record,
            )
            self.archive.bind_worktree(db, island, agent_id or task_id)
            self.archive.emit(
                db, "worktree_created", island=island, agent_id=agent_id, payload=record
            )
        return record

    def list(self, active_only: bool = True) -> list[dict]:
        """Include submitted trees until their checkout has been pruned."""
        where = " WHERE status != 'pruned'" if active_only else ""
        with self.archive.read() as db:
            return [dict(row) for row in db.execute(
                "SELECT * FROM worktrees" + where + " ORDER BY created_at, task_id"
            )]

    def prune(self, task_id: str, delete_branch: bool = False, force: bool = False) -> dict:
        """Force also removes unsubmitted checkouts, including ignored files."""
        record = self._prune(task_id, delete_branch, force, stale_only=False)
        _git(self.archive.root, "worktree", "prune")
        return record

    def prune_stale(self, force: bool = False) -> dict:
        """Sweep terminal tasks independently, leaving active reservations alone."""
        if not force:
            raise ValueError("prune-stale requires --force to discard terminal checkouts")
        trees = self.list()
        pruned = 0
        errors = {}
        for tree in trees:
            task = tree["task_id"]
            try:
                if self._prune(task, delete_branch=False, force=True, stale_only=True):
                    pruned += 1
            except (OSError, RuntimeError, ValueError) as error:
                errors[task] = str(error)
        if pruned:
            _git(self.archive.root, "worktree", "prune")
        return {"scanned": len(trees), "pruned": pruned, "failed": len(errors),
                "skipped": len(trees) - pruned - len(errors), "errors": errors}

    @staticmethod
    def _terminal(db, row):
        if row["status"] in {"withdrawn", "failed", "cancelled", "archived"}:
            return True
        # A submission is archived immediately, but its broker job may still
        # be in progress. A checkout can have more than one submission.
        return row["status"] == "submitted" and not db.execute(
            """SELECT 1 FROM candidates c JOIN jobs j ON j.candidate_id=c.id
               WHERE c.worktree_branch=? AND j.status IN ('queued','running') LIMIT 1""",
            (row["branch"],),
        ).fetchone()

    def _remove(self, target, branch, force):
        root = self.archive.root
        # Check the primary repository's registry even when the checkout has
        # lost its .git pointer. Never recursively delete an unregistered path.
        trees = _git(root, "worktree", "list", "--porcelain", "-z").split("\0\0")
        entry = next((t.split("\0") for t in trees if t.startswith(f"worktree {target}\0")), None)
        if entry is None and force and not target.exists():
            return  # Git cleanup succeeded before a previous SQLite commit.
        if not entry or f"branch refs/heads/{branch}" not in entry:
            raise ValueError("Worktree no longer matches its managed path or branch")
        pointer = target / ".git"
        if pointer.is_symlink():
            raise ValueError("Managed worktree Git pointer cannot be a symbolic link")
        if force and target.is_dir() and not pointer.exists():
            _git(root, "worktree", "repair")
        if not force:
            if not pointer.is_file() or resolve_root(target) != root:
                raise ValueError("Worktree no longer matches its managed path")
            if _git(target, "status", "--porcelain", "-z", "--ignored", "--untracked-files=all"):
                raise ValueError("Refusing to prune a dirty worktree, including ignored files")
        flags = ["--force"] if force else []
        _git(root, "worktree", "remove", *flags, str(target))

    def _prune(self, task_id, delete_branch, force, *, stale_only):
        target = self._path(task_id)
        root = self.archive.root
        with self.archive.transaction() as db:
            row = db.execute("SELECT * FROM worktrees WHERE task_id=?", (task_id,)).fetchone()
            if stale_only and (row is None or not self._terminal(db, row)):
                return None
            if row is None or row["status"] == "pruned" or row["path"] != str(target):
                raise ValueError("No matching managed worktree to prune")
            if not force and row["status"] != "submitted":
                raise ValueError("Only a submitted worktree can be pruned without --force")
            record = dict(row)
            branch = record["branch"]
            if delete_branch:
                # A branch with unique commits may be the user's only copy.
                _git(root, "merge-base", "--is-ancestor", branch, "HEAD")
            self._remove(target, branch, force)
            db.execute("UPDATE worktrees SET status='pruned' WHERE task_id=?", (task_id,))
            record["status"] = "pruned"
            self.archive.emit(
                db, "worktree_pruned", island=record["island"],
                agent_id=record["agent_id"], payload={**record, "force": force},
            )
        if delete_branch:
            _git(root, "branch", "-d", "--", branch)
        return record
