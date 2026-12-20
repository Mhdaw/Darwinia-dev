"""Git checkout lifecycle and discovery of the one primary Darwinia archive."""

import re
import subprocess
from pathlib import Path

from .archive import Archive
from .models import now


def _git(root: Path, *args: str, data: bytes = b"") -> str:
    result = subprocess.run(
        ["git", "-C", str(root), *args], input=data, capture_output=True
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
        common, checkout = _git(
            path, "rev-parse", "--path-format=absolute", "--git-common-dir", "--show-toplevel"
        ).splitlines()
    except (RuntimeError, FileNotFoundError):
        # A Git repository is only required for worktree operations.
        primary = None
    else:
        tree = Path(checkout).resolve()
        primary = Path(common).resolve().parent
        if tree != primary:
            # Managed trees can belong to a nested workspace or have no YAML
            # in their checkout. The directory above .darwinia identifies it.
            if tree.parent.parts[-2:] == (".darwinia", "worktrees"):
                owner = tree.parents[2]
                if owner.is_relative_to(primary) and (owner / ".darwinia/archive.db").is_file():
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
        """Remove a submitted checkout. Force discards uncommitted changes and ignored files."""
        target = self._path(task_id)
        root = self.archive.root
        with self.archive.transaction() as db:
            row = db.execute("SELECT * FROM worktrees WHERE task_id=?", (task_id,)).fetchone()
            if row is None or row["status"] != "submitted":
                raise ValueError("Only a submitted, managed worktree can be pruned")
            record = dict(row)
            branch = record["branch"]
            if (
                record["path"] != str(target)
                or not (target / ".git").is_file()
                or _git(target, "rev-parse", "--show-toplevel") != str(target)
                or _git(target, "symbolic-ref", "HEAD") != f"refs/heads/{branch}"
                or resolve_root(target) != root
            ):
                raise ValueError("Worktree no longer matches its managed path or branch")
            if not force and _git(target, "status", "--porcelain", "-z", "--ignored", "--untracked-files=all"):
                raise ValueError("Refusing to prune a dirty worktree, including ignored files")
            if delete_branch:
                # A branch with unique commits may be the user's only copy.
                _git(root, "merge-base", "--is-ancestor", branch, "HEAD")
            flags = ["--force"] if force else []
            _git(root, "worktree", "remove", *flags, str(target))
            db.execute("UPDATE worktrees SET status='pruned' WHERE task_id=?", (task_id,))
            record["status"] = "pruned"
            self.archive.emit(
                db, "worktree_pruned", island=record["island"],
                agent_id=record["agent_id"], payload={**record, "force": force},
            )
        if delete_branch:
            _git(root, "branch", "-d", "--", branch)
        return record
