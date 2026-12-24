"""Git checkout lifecycle and discovery of the one primary Darwinia archive."""

import errno
import os
import re
import shutil
import signal
import subprocess
import time
import warnings
from contextlib import contextmanager, suppress
from pathlib import Path

from filelock import FileLock, Timeout

from .archive import Archive
from .models import now
from .selection import open_generations


class CheckoutBusyError(RuntimeError):
    """Another command is creating or removing the same checkout."""


@contextmanager
def _undisturbed():
    """Finish a short cleanup before the next signal counts. Git inherits this, so that a second
    Ctrl+C cannot end it in the middle of a change and leave its lock files behind."""
    if os.name != "posix":
        yield
        return
    before = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGINT, signal.SIGTERM, signal.SIGHUP})
    try:
        yield
    finally:
        signal.pthread_sigmask(signal.SIG_SETMASK, before)


def _git(root: Path, *args: str, data: bytes = b"") -> str:
    # Keep an explicit external Git directory for its own working tree only.
    # Linked checkouts must discover their own HEAD and index through -C.
    env = os.environ.copy()
    for key in ("GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_INDEX_FILE"):
        env.pop(key, None)
    env["LANGUAGE"] = "en"  # Git also translates the lock reason that is compared below.
    if (os.environ.get("GIT_DIR") and not (root / ".git").exists()
            and Path(os.environ.get("GIT_WORK_TREE", ".")).resolve() == root):
        env["GIT_DIR"] = str(Path(os.environ["GIT_DIR"]).resolve())
        env["GIT_WORK_TREE"] = str(root)
    with subprocess.Popen(["git", "-C", str(root), *args], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, env=env) as process:
        try:
            output, error = process.communicate(data)
        except BaseException:
            process.terminate()  # Git then removes its lock files. A killed Git leaves them behind.
            with suppress(subprocess.TimeoutExpired):
                process.wait(10)
            process.kill()
            raise
    if process.returncode:
        raise RuntimeError(error.decode(errors="replace").strip() or "Git operation failed")
    return output.decode(errors="surrogateescape").rstrip("\n")


def primary_checkout(path: Path) -> tuple[Path, Path | None]:
    """Map a directory to the primary checkout of its repository, and name that checkout's top folder."""
    pointer = next((git for folder in (path, *path.parents) if (git := folder / ".git").exists()), None)
    try:
        common, git_dir, prefix, inside = _git(
            path, "rev-parse", "--git-common-dir", "--git-dir", "--show-prefix", "--is-inside-work-tree"
        ).split("\n", 3)
    except (RuntimeError, FileNotFoundError):
        # Git is only required for worktree operations and to find the project of a linked checkout.
        # A folder with an archive is the project itself, even if its Git pointer leads nowhere.
        if pointer and pointer.is_file() and not any(
            (folder / ".darwinia/archive.db").is_file()
            for folder in (path, *path.parents) if folder.is_relative_to(pointer.parent)
        ):
            raise
        return path, None
    if inside != "true":  # Beside the checkouts of a bare repository, or in a Git directory.
        return path, None
    # Git's own spelling of the top folder can differ in letter case.
    tree = (path, *path.parents)[len(Path(prefix).parts)]
    shared = (path / common).resolve()
    # A bare repository or a separate Git directory has no primary checkout beside it. Ask the
    # shared directory, because Git can keep this setting where linked checkouts do not see it.
    if (path / git_dir).resolve() == shared or shared.name != ".git" or _git(
        shared, f"--git-dir={shared}", "config", "--type=bool", "--default=false", "core.bare"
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
        or name.lower().endswith((".", ".lock"))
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

    def _lock_path(self, task_id):
        # A task cannot be called *.lock, so this file never stands in the way of a checkout.
        return self.archive.state / "worktrees" / f"{task_id}.lock"

    @contextmanager
    def _exclusive(self, task_id, timeout):
        """Keep the creation and the removal of a checkout apart. A stopped command frees its lock."""
        lock = FileLock(self._lock_path(task_id))
        try:
            lock.acquire(timeout=timeout)
        except Timeout:
            raise CheckoutBusyError(f"Another command is still creating or removing {task_id}") from None
        try:
            yield
        finally:
            lock.release()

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
        with self._exclusive(task_id, timeout=0):
            self._create(record, target, base_ref)
        return record

    def _create(self, record, target, base_ref):
        task_id, island, agent_id = record["task_id"], record["island"], record["agent_id"]
        branch, base = record["branch"], None
        with self.archive.transaction() as db:
            if db.execute("SELECT 1 FROM worktrees WHERE task_id=?", (task_id,)).fetchone():
                raise ValueError(f"Worktree task already exists: {task_id}")
            if target.exists():
                raise ValueError(f"{target} exists, but not for a task with this name. Move it away, or choose "
                                 "another task ID.")
            db.execute(
                """INSERT INTO worktrees(task_id,island,branch,path,agent_id,status,created_at)
                   VALUES(:task_id,:island,:branch,:path,:agent_id,:status,:created_at)""",
                record,
            )
        try:
            commit = self._base(island, base_ref)
            self._check_unused(target, branch)
            base = commit  # From here on, everything with these names comes from this command.
            try:
                _git(self.archive.root, "branch", "--no-track", branch, base)
            except RuntimeError:
                base = None  # Another workspace in this repository was faster.
                raise
            # A checkout hook can take minutes. Every other command waits for an open transaction.
            self._checkout(target, branch)
            record["status"] = "active"
            with self.archive.transaction(timeout=600) as db:
                self.archive.ensure_island(db, island)
                db.execute("UPDATE worktrees SET status='active' WHERE task_id=? AND status='creating'", (task_id,))
                self.archive.bind_worktree(db, island, agent_id or task_id)
                self.archive.emit(
                    db, "worktree_created", island=island, agent_id=agent_id, payload=record
                )
        except BaseException:
            with _undisturbed():
                with self.archive.read() as db:  # A signal can also arrive just after everything has been recorded.
                    row = db.execute("SELECT status FROM worktrees WHERE task_id=?", (task_id,)).fetchone()
                if row["status"] == "creating" and (base is None or self._undo(target, branch, base)):
                    with self.archive.transaction() as db:
                        db.execute("DELETE FROM worktrees WHERE task_id=?", (task_id,))
                    self._lock_path(task_id).unlink(missing_ok=True)
            raise

    def _base(self, island, base_ref):
        root = self.archive.root
        if island == "island-genesis":
            return _genesis_base(root, self.archive.verified_facts())
        try:
            return _git(root, "rev-parse", "--verify", "--end-of-options", base_ref + "^{commit}")
        except RuntimeError as error:
            raise ValueError(f"Cannot use base ref {base_ref!r}: {error}") from None

    def _check_unused(self, target, branch):
        """Never take over a branch or a checkout that belongs to somebody else."""
        if self._has_branch(branch):
            raise ValueError(f"Branch {branch} already exists. Delete it, or choose another task ID.")
        entry = self._registered(target, branch)
        if entry:
            raise ValueError(f"Git still lists a checkout in {entry[0].removeprefix('worktree ')}, but that folder is "
                             "gone. Run git worktree repair if you have moved it, or else git worktree prune.")

    def _checkout(self, target, branch):
        try:
            _git(self.archive.root, "worktree", "add", str(target), branch)
        except RuntimeError as error:
            entry = self._registered(target, branch)
            if not entry or "locked initializing" in entry:
                raise
            # Git keeps the checkout when only its post-checkout hook fails.
            warnings.warn(f"Created {target}, but Git reported: {error}", stacklevel=4)

    def _undo(self, target, branch, base):
        """Remove what a failed creation has left. If that is impossible, prune --force can still finish it."""
        try:
            entry = self._registered(target, branch)
            self._delete(target, entry and entry[0].removeprefix("worktree "))
            # Without the expected commit, somebody else has already used the branch.
            if self._has_branch(branch):
                _git(self.archive.root, "update-ref", "-d", f"refs/heads/{branch}", base)
        except (OSError, ValueError, RuntimeError):
            return False
        return True

    def list(self, active_only: bool = True) -> list[dict]:
        """Include submitted trees until their checkout has been pruned."""
        where = " WHERE status != 'pruned'" if active_only else ""
        with self.archive.read() as db:
            # The task ID gives the current path, even after the project folder has moved.
            return [{**dict(row), "path": str(self.archive.state / "worktrees" / row["task_id"])}
                    for row in db.execute("SELECT * FROM worktrees" + where + " ORDER BY created_at, task_id")]

    def prune(self, task_id: str, delete_branch: bool = False, force: bool = False) -> dict:
        """Force also removes unsubmitted checkouts, including ignored files."""
        self._path(task_id)
        with self.archive.read() as db:
            self._prunable(db, task_id, force)
        with self._exclusive(task_id, timeout=30):
            return self._prune(task_id, delete_branch, force)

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
                with self._exclusive(task, timeout=0):
                    if self._prune(task, force=True, stale_only=True):
                        pruned += 1
            except CheckoutBusyError:
                continue
            except (OSError, RuntimeError, ValueError) as error:
                errors[task] = str(error)
        return {"scanned": len(trees), "pruned": pruned, "failed": len(errors),
                "skipped": len(trees) - pruned - len(errors), "errors": errors}

    @staticmethod
    def _slots(db, row):
        """Return the slots that the agents of a checkout hold in batches that are still open."""
        waiting = {g["generation"] for g in open_generations(db, row["island"]) if not g["complete"]}
        # Without an agent of its own, a checkout belongs to the agent that is called like its task.
        return [slot for slot in db.execute(
            """SELECT generation,candidate_id,task_id FROM dispatches WHERE island=:island AND withdrawn=0
               AND (agent_id=COALESCE(:agent_id,:task_id)
                    OR agent_id IN (SELECT agent_id FROM candidates WHERE worktree_branch=:branch))
               ORDER BY generation""", dict(row)) if slot["generation"] in waiting]

    @classmethod
    def _terminal(cls, db, row):
        if row["status"] in {"withdrawn", "failed", "cancelled", "archived", "pruning"}:
            return True
        # A submission is archived immediately, but its broker job may still be in progress. And until
        # its batch is complete, an agent can go on after a quick check or correct a full submission.
        if row["status"] != "submitted" or cls._slots(db, row) or db.execute(
            """SELECT 1 FROM candidates c JOIN jobs j ON j.candidate_id=c.id
               WHERE c.worktree_branch=? AND j.status IN ('queued','running') LIMIT 1""",
            (row["branch"],),
        ).fetchone():
            return False
        # A quick check alone does not say that the work is finished.
        return cls._delivered(db, row) or bool(db.execute(
            "SELECT 1 FROM dispatches WHERE task_id=? AND withdrawn=1", (row["task_id"],)).fetchone())

    @staticmethod
    def _delivered(db, row):
        """Say whether a full submission has come from this checkout."""
        return bool(db.execute(
            """SELECT 1 FROM candidates c JOIN jobs j ON j.candidate_id=c.id
               WHERE c.worktree_branch=? AND j.target_stage='full' LIMIT 1""", (row["branch"],)).fetchone())

    @classmethod
    def _owed(cls, db, row):
        """Return the generation that still waits for a full submission from this checkout."""
        delivered = cls._delivered(db, row)
        # A reservation without a checkout can only be filled from one that the agent already has.
        return next((slot["generation"] for slot in cls._slots(db, row) if slot["candidate_id"] is None and (
            slot["task_id"] == row["task_id"] or slot["task_id"] is None and not delivered)), None)

    def _has_branch(self, branch):
        return bool(_git(self.archive.root, "branch", "--list", branch))

    def _registered(self, target, branch):
        """Return Git's own record of a managed checkout."""
        moved = None
        for text in _git(self.archive.root, "worktree", "list", "--porcelain").split("\n\n"):
            record = text.split("\n")
            path = Path(record[0].removeprefix("worktree "))
            exists = os.path.exists(path)  # Other checkouts can lie in a folder that this user cannot open.
            # Git can spell accented characters in a different way from the file system.
            if path == target or exists and target.exists() and path.samefile(target):
                return record
            # It also keeps the previous path after the project folder has moved.
            if not exists and path.parts[-3:] == target.parts[-3:] and f"branch refs/heads/{branch}" in record:
                moved = record
        return moved

    def _check_merged(self, branch):
        # The full name matters, because Git prefers a tag that is called like the branch.
        if _git(self.archive.root, "rev-list", "--max-count=1", f"HEAD..refs/heads/{branch}", "--"):
            # A branch with unique commits may be the user's only copy.
            raise RuntimeError(f"Branch {branch} has commits that are not in HEAD. "
                               "Merge it first, or prune without --delete-branch.")

    def _check(self, target, row, force):
        """Refuse to remove anything that has to be kept, and return Git's path for the checkout."""
        branch = row["branch"]
        entry = self._registered(target, branch) or []
        # The exclusive lock proves that a creation has stopped, and it may have left any part of its own
        # checkout. Git's lock is gone as soon as the checkout is complete. In all other cases, check the
        # primary repository's registry even when the checkout has lost its .git pointer. Never
        # recursively delete an unregistered path.
        partial = row["status"] == "creating" and (not entry or "locked initializing" in entry)
        ours = f"branch refs/heads/{branch}" in entry
        if not ours and not (force and (partial or not target.exists())):
            raise ValueError(f"Git does not have {branch} checked out in {target}. "
                             "Switch that checkout back to its branch, or remove the folder yourself.")
        if any(line.startswith("locked") and line != "locked initializing" for line in entry):
            raise ValueError(f"Git has locked this worktree. Run git worktree unlock {target} first.")
        pointer = target / ".git"
        if pointer.is_symlink() or pointer.is_dir():
            raise ValueError(f"{target} has become a repository of its own. Move it away first.")
        if not force:
            self._check_clean(target)
        # Another branch at this path means that the folder is gone and the record belongs to somebody else.
        return entry[0].removeprefix("worktree ") if entry and (partial or ours) else None

    def _check_clean(self, target):
        """Protect everything that would be lost with a submitted checkout."""
        if not (target / ".git").is_file() or resolve_root(target) != self.archive.root:
            raise ValueError("Worktree no longer matches its managed path")
        try:
            changes = _git(target, "status", "--porcelain", "-z", "--ignored", "--untracked-files=all")
        except RuntimeError as error:
            raise ValueError(f"Git cannot read this worktree ({error}). If the project has been moved, "
                             f"run git worktree repair {target} first.") from None
        if changes:
            raise ValueError("Refusing to prune a dirty worktree, including ignored files")
        # Git's status can leave out a repository inside the checkout. Its commits exist only here,
        # and those of a submodule remain in this checkout's Git directory after its files are gone.
        # Git also exits normally when it cannot look into a folder.
        def refuse(error):
            raise ValueError(f"Refusing to prune a worktree with an unreadable folder: {error.filename}")

        modules = target / _git(target, "rev-parse", "--git-path", "modules")
        nested = [folder for folder, folders, files in os.walk(target, onerror=refuse)
                  if ".git" in (*folders, *files) and folder != str(target)]
        if nested or modules.is_dir():
            raise ValueError(f"Refusing to prune a worktree that contains a submodule or another repository: "
                             f"{nested[0] if nested else modules}. Save its commits, then use --force.")

    @staticmethod
    def _erase(target):
        device = target.stat().st_dev
        target.chmod(0o700)
        for folder, names, _ in os.walk(target):
            for path in (Path(folder, name) for name in names):
                if path.is_symlink():
                    continue
                if path.stat().st_dev != device:
                    raise ValueError(f"Another volume is mounted in {path}. Unmount it first.")
                path.chmod(0o700)  # A module cache can contain read-only folders.
        shutil.rmtree(target)

    def _delete(self, target, recorded):
        """Delete a checkout before Git forgets it, so that a failed prune can be repeated."""
        deadline = time.monotonic() + 3
        while target.exists():
            try:
                self._erase(target)
            except OSError as error:
                # Git may still be writing into it, on its own, after an interrupted creation.
                if error.errno not in (errno.ENOTEMPTY, errno.ENOENT) or time.monotonic() > deadline:
                    raise
                time.sleep(0.05)
        if recorded is not None:
            try:
                _git(self.archive.root, "worktree", "remove", "--force", "--force", recorded)
            except RuntimeError:
                # That Git also removes its own record as soon as it notices that the folder is gone.
                if f"worktree {recorded}" in _git(self.archive.root, "worktree", "list", "--porcelain").split("\n"):
                    raise

    def _prunable(self, db, task_id, force, stale_only=False):
        """Return the row of a checkout that may be removed, or None if the sweep has to skip it."""
        row = db.execute("SELECT * FROM worktrees WHERE task_id=?", (task_id,)).fetchone()
        if stale_only:
            return row if row is not None and self._terminal(db, row) else None
        if row is None or row["status"] == "pruned":
            target = self._path(task_id)
            # macOS finds the folder of another task whose name differs only in upper and lower case.
            unused = target.exists() and not db.execute(
                "SELECT 1 FROM worktrees WHERE status!='pruned' AND task_id=? COLLATE NOCASE", (task_id,)).fetchone()
            raise ValueError("No matching managed worktree to prune"
                             + (f". No task uses {target}, so remove that folder yourself" if unused else ""))
        if not force and row["status"] != "submitted":
            raise ValueError("Only a submitted worktree can be pruned without --force")
        owed = None if force else self._owed(db, row)
        if owed is not None:
            raise ValueError(f"Generation {owed} still waits for a full submission from this worktree. "
                             "Withdraw the reservation first, or use --force.")
        return row

    def _prune(self, task_id, delete_branch=False, force=False, stale_only=False):
        target = self._path(task_id)
        root = self.archive.root
        with self.archive.read() as db:
            row = self._prunable(db, task_id, force, stale_only)
        if row is None:
            return None
        record = {**dict(row), "path": str(target), "status": "pruned"}
        branch = record["branch"]
        # An interrupted creation may have stopped before there was a branch.
        delete_branch = delete_branch and self._has_branch(branch)
        if delete_branch:
            self._check_merged(branch)
        recorded = self._check(target, row, force)
        with self.archive.transaction() as db:
            # The checks take time, so ask again. This status refuses new submissions from the
            # checkout, and allows any later sweep to finish an interrupted removal.
            row = self._prunable(db, task_id, force, stale_only)
            if row is None:
                return None
            if not force:  # Somebody may have saved a file while this command waited for the archive.
                self._check_clean(target)
            db.execute("UPDATE worktrees SET status='pruning' WHERE task_id=?", (task_id,))
        try:
            self._delete(target, recorded)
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
        self._lock_path(task_id).unlink(missing_ok=True)  # Nobody can create this task again.
        if delete_branch:
            self._check_merged(branch)
            # Plain -d also asks for a merge into the upstream branch, if there is one.
            _git(root, "branch", "-D", "--", branch)
        return record
