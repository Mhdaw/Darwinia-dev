"""Git checkout lifecycle and discovery of the one primary Darwinia archive."""

import os
import re
import shutil
import subprocess
import warnings
from contextlib import suppress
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


def primary_checkout(path: Path) -> tuple[Path, Path | None]:
    """Map a directory to the primary checkout of its repository, and name that checkout's top folder."""
    pointer = next((git for folder in (path, *path.parents) if (git := folder / ".git").exists()), None)
    try:
        common, git_dir, prefix, _ = _git(
            path, "rev-parse", "--git-common-dir", "--git-dir", "--show-prefix", "--show-toplevel"
        ).split("\n", 3)
    except (RuntimeError, FileNotFoundError):
        # Git is only required for worktree operations and to find the project of a linked checkout.
        if pointer and pointer.is_file():
            raise
        return path, None
    # Git's own spelling of the top folder can differ in letter case.
    tree = (path, *path.parents)[len(Path(prefix).parts)]
    shared = (path / common).resolve()
    # A bare repository or a separate Git directory has no primary checkout beside it.
    if (path / git_dir).resolve() == shared or shared.name != ".git" or _git(
        path, "config", "--type=bool", "--default=false", "core.bare"
    ) != "false":
        return path, tree
    # An independently created linked checkout mirrors project paths.
    return shared.parent / prefix, shared.parent


def resolve_root(path: Path) -> Path:
    """Map even a subdirectory of a linked checkout to its primary workspace."""
    path = Path(path).resolve()
    if path.is_file():
        path = path.parent
    for folder in (path, *path.parents):
        # The location of a managed checkout names its workspace. Its Git pointer does not,
        # because the checkouts in a copied project still point at the original.
        if folder.parent.parts[-2:] == (".darwinia", "worktrees"):
            owner = folder.parents[2]
            if (owner / ".darwinia/archive.db").is_file():
                return owner
        if (folder / ".git").exists():
            break
    path, top = primary_checkout(path)
    for folder in (path, *path.parents):
        if (folder / ".darwinia/archive.db").is_file() or (folder / "darwinia.yaml").is_file():
            return folder
        if folder == top:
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
        if island == "island-genesis" and base_ref != "HEAD":
            raise ValueError("Genesis uses a clean root and cannot inherit a base branch")
        record = dict(
            task_id=task_id, island=island, branch=f"darwinia/{island}/{task_id}", path=str(target),
            agent_id=agent_id, status="creating", created_at=now(),
        )
        with self.archive.transaction() as db:
            if target.exists() or db.execute(
                "SELECT 1 FROM worktrees WHERE task_id=?", (task_id,)
            ).fetchone():
                raise ValueError(f"Worktree task already exists: {task_id}")
            db.execute(
                """INSERT INTO worktrees(task_id,island,branch,path,agent_id,status,created_at)
                   VALUES(:task_id,:island,:branch,:path,:agent_id,:status,:created_at)""",
                record,
            )
        try:
            # A checkout hook can take minutes. Every other command waits for an open transaction.
            self._checkout(island, target, record["branch"], base_ref)
        except BaseException:
            if not target.exists():  # Otherwise prune --force still needs the row to clean up.
                with self.archive.transaction() as db:
                    db.execute("DELETE FROM worktrees WHERE task_id=? AND status='creating'", (task_id,))
            raise
        record["status"] = "active"
        with self.archive.transaction(timeout=600) as db:
            self.archive.ensure_island(db, island)
            db.execute("UPDATE worktrees SET status='active' WHERE task_id=? AND status='creating'", (task_id,))
            self.archive.bind_worktree(db, island, agent_id or task_id)
            self.archive.emit(
                db, "worktree_created", island=island, agent_id=agent_id, payload=record
            )
        return record

    def _checkout(self, island, target, branch, base_ref):
        root = self.archive.root
        if island == "island-genesis":
            base = _genesis_base(root, self.archive.verified_facts())
        else:
            try:
                base = _git(root, "rev-parse", "--verify", "--end-of-options", base_ref + "^{commit}")
            except RuntimeError as error:
                raise ValueError(f"Cannot use base ref {base_ref!r}: {error}") from None
        _git(root, "branch", "--no-track", branch, base)
        try:
            _git(root, "worktree", "add", str(target), branch)
        except BaseException as error:
            entry = self._registered(branch)
            if isinstance(error, RuntimeError) and entry and "locked initializing" not in entry:
                # Git keeps the checkout when only its post-checkout hook fails.
                warnings.warn(f"Created {target}, but Git reported: {error}", stacklevel=3)
                return
            with suppress(OSError, ValueError, RuntimeError):
                self._remove(target, branch, force=True)
            with suppress(RuntimeError):
                # Without the expected commit, somebody else has already used the branch.
                _git(root, "update-ref", "-d", f"refs/heads/{branch}", base)
            raise

    def list(self, active_only: bool = True) -> list[dict]:
        """Include submitted trees until their checkout has been pruned."""
        where = " WHERE status != 'pruned'" if active_only else ""
        with self.archive.read() as db:
            # The task ID gives the current path, even after the project folder has moved.
            return [{**dict(row), "path": str(self.archive.state / "worktrees" / row["task_id"])}
                    for row in db.execute("SELECT * FROM worktrees" + where + " ORDER BY created_at, task_id")]

    def prune(self, task_id: str, delete_branch: bool = False, force: bool = False) -> dict:
        """Force also removes unsubmitted checkouts, including ignored files."""
        return self._prune(task_id, delete_branch, force, stale_only=False)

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
        return {"scanned": len(trees), "pruned": pruned, "failed": len(errors),
                "skipped": len(trees) - pruned - len(errors), "errors": errors}

    @staticmethod
    def _terminal(db, row):
        if row["status"] in {"withdrawn", "failed", "cancelled", "archived", "pruning"}:
            return True
        # A submission is archived immediately, but its broker job may still
        # be in progress. A checkout can have more than one submission, and
        # a quick check leaves its reservation open for the full request.
        return row["status"] == "submitted" and not db.execute(
            """SELECT 1 FROM candidates c JOIN jobs j ON j.candidate_id=c.id
               WHERE c.worktree_branch=? AND j.status IN ('queued','running')
               UNION ALL SELECT 1 FROM dispatches
               WHERE task_id=? AND candidate_id IS NULL AND withdrawn=0 LIMIT 1""",
            (row["branch"], row["task_id"]),
        ).fetchone()

    def _registered(self, branch):
        """Return Git's own record of the checkout that holds a branch."""
        trees = _git(self.archive.root, "worktree", "list", "--porcelain").split("\n\n")
        return next((t.split("\n") for t in trees if f"\nbranch refs/heads/{branch}\n" in t + "\n"), None)

    def _check_merged(self, branch):
        if _git(self.archive.root, "rev-list", "--max-count=1", f"HEAD..{branch}", "--"):
            # A branch with unique commits may be the user's only copy.
            raise RuntimeError(f"Branch {branch} has commits that are not in HEAD. "
                               "Merge it first, or prune without --delete-branch.")

    def _remove(self, target, branch, force):
        root = self.archive.root
        # Check the primary repository's registry even when the checkout has
        # lost its .git pointer. Never recursively delete an unregistered path.
        entry = self._registered(branch)
        if entry is None and force and not target.exists():
            return  # Git cleanup succeeded before a previous SQLite commit.
        recorded = Path(entry[0].removeprefix("worktree ")) if entry else target
        # Git keeps the previous path after the project folder has moved, and it can spell
        # accented characters in a different way from the file system.
        if entry is None or (recorded.exists() and not (target.exists() and recorded.samefile(target))):
            raise ValueError(f"Git does not have {branch} checked out in {target}. "
                             "Switch that checkout back to its branch, or remove the folder yourself.")
        if any(line.startswith("locked") and line != "locked initializing" for line in entry):
            raise ValueError(f"Git has locked this worktree. Run git worktree unlock {target} first.")
        pointer = target / ".git"
        if pointer.is_symlink():
            raise ValueError("Managed worktree Git pointer cannot be a symbolic link")
        if not force:
            if not pointer.is_file() or resolve_root(target) != root:
                raise ValueError("Worktree no longer matches its managed path")
            if _git(target, "status", "--porcelain", "-z", "--ignored", "--untracked-files=all"):
                raise ValueError("Refusing to prune a dirty worktree, including ignored files")
        # Git forgets a checkout even when it cannot delete every file. Deleting the files
        # first keeps the checkout registered, so a failed prune can be repeated.
        if target.exists():
            for folder, _, _ in os.walk(target):
                os.chmod(folder, 0o700)  # A module cache can contain read-only folders.
            shutil.rmtree(target)
        _git(root, "worktree", "remove", "--force", "--force", str(recorded))

    def _prune(self, task_id, delete_branch, force, *, stale_only):
        target = self._path(task_id)
        root = self.archive.root
        with self.archive.transaction() as db:
            row = db.execute("SELECT * FROM worktrees WHERE task_id=?", (task_id,)).fetchone()
            if stale_only and (row is None or not self._terminal(db, row)):
                return None
            if row is None or row["status"] == "pruned":
                raise ValueError("No matching managed worktree to prune")
            if not force and row["status"] != "submitted":
                raise ValueError("Only a submitted worktree can be pruned without --force")
            # Refuse new submissions from the checkout while it is removed outside the transaction.
            db.execute("UPDATE worktrees SET status='pruning' WHERE task_id=?", (task_id,))
        record = {**dict(row), "path": str(target), "status": "pruned"}
        branch = record["branch"]
        try:
            if delete_branch:
                self._check_merged(branch)
            self._remove(target, branch, force)
        except BaseException:
            with self.archive.transaction() as db:
                db.execute("UPDATE worktrees SET status=? WHERE task_id=? AND status='pruning'",
                           (row["status"], task_id))
            raise
        with self.archive.transaction(timeout=600) as db:
            db.execute("UPDATE worktrees SET status='pruned' WHERE task_id=?", (task_id,))
            # Another checkout of the same agent can take over an unused reservation.
            db.execute("UPDATE dispatches SET task_id=NULL WHERE task_id=? AND candidate_id IS NULL "
                       "AND withdrawn=0", (task_id,))
            self.archive.bind_worktree(db, record["island"], record["agent_id"] or task_id)
            self.archive.emit(
                db, "worktree_pruned", island=record["island"],
                agent_id=record["agent_id"], payload={**record, "force": force},
            )
        if delete_branch:
            self._check_merged(branch)
            # Plain -d also asks for a merge into the upstream branch, if there is one.
            _git(root, "branch", "-D", "--", branch)
        return record
