"""One durable priority queue and one evaluator at a time per workspace."""

import json
import math
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from contextlib import contextmanager, suppress
from pathlib import Path
from threading import TIMEOUT_MAX, Thread
from uuid import uuid4

from filelock import FileLock, Timeout

from .archive import Archive
from .config import EvaluatorTamperedError, verify_evaluator
from .guard import stop_session
from .models import Candidate, EvalResult, ProjectConfig, Stage, now

stages = ("smoke", "proxy", "full")
terminal_states = ("done", "failed", "cached")
_guard = Path(__file__).with_name("guard.py")
_max_attempts = 3
_max_result_bytes = 16 * 2**20
_log_tail_bytes = 4000


@contextmanager
def _pipe():
    reader, writer = os.pipe()
    with open(reader, "rb", buffering=0) as source, open(writer, "wb", buffering=0) as sink:
        if min(reader, writer) > 2:
            yield source, sink
        else:  # Standard streams are closed, and those of the child would replace this pipe.
            with _pipe() as another:
                yield another


def _drain(stream, kept, limit, tail):
    """Read to the end so the evaluator never blocks, keeping a bounded part in memory."""
    with suppress(ValueError, OSError):  # The stream is closed under an abandoned reader.
        while chunk := stream.read(65536):
            if tail:
                kept += chunk
                del kept[:-limit]
            elif len(kept) <= limit:
                kept += chunk


def _listen(report, told):
    """Read the guard's report up to its line break. The pipe itself can stay open for longer,
    because every process that another thread forks at this moment inherits it."""
    with suppress(ValueError, OSError):
        while not told.endswith(b"\n") and (chunk := report.read(64)):
            told += chunk


def _execute(command, cwd, timeout):
    """Return the exit code, the standard output and the end of the standard error."""
    posix = os.name == "posix"
    with _pipe() as (lifeline, hold), _pipe() as (report, status):
        options = {}
        if posix:
            shared = (lifeline.fileno(), status.fileno())
            command = [sys.executable, "-I", "-S", "-B", str(_guard), *map(str, shared), *command]
            options = {"pass_fds": shared, "start_new_session": True}
        proc = subprocess.Popen(command, cwd=cwd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, bufsize=0, **options)
        lifeline.close()
        status.close()
        told, stdout, stderr = bytearray(), bytearray(), bytearray()
        reporter, *readers = (Thread(target=target, args=args, daemon=True) for target, *args in (
            (_listen, report, told), (_drain, proc.stdout, stdout, _max_result_bytes, False),
            (_drain, proc.stderr, stderr, _log_tail_bytes, True)))
        patience = 0.2  # Nobody needs the output of an evaluator that had to be stopped.

        def stop():
            if posix:
                with suppress(OSError):  # The guard may have ended at the same moment.
                    hold.write(b"x")
            else:
                proc.kill()
            proc.wait()

        try:
            for reader in (reporter, *readers):
                reader.start()
            if posix:
                # The report ends with the evaluator. Its last helpers may take a moment longer.
                reporter.join(min(timeout, TIMEOUT_MAX))
                if reporter.is_alive():
                    stop()
                    reporter.join(5)  # The guard has ended, so its report is complete.
                    # While this command was suspended, the evaluator can have finished by itself.
                    if not told.endswith(b"\n") or told.endswith(b" -9\n"):
                        raise subprocess.TimeoutExpired(command, timeout)
                proc.wait()
            else:
                proc.wait(timeout)
            patience = 5
        except BaseException:
            stop()
            raise
        finally:
            with suppress(RuntimeError):  # A signal can arrive before a reader has started.
                reporter.join(patience)
            session, _, code = told.decode().partition(" ")
            if session and not code:  # Somebody has stopped the guard alone.
                stop_session(int(session))
            deadline = time.monotonic() + patience
            for reader in readers:
                with suppress(RuntimeError):
                    reader.join(max(0, deadline - time.monotonic()))
            proc.stdout.close()
            proc.stderr.close()
    if len(stdout) > _max_result_bytes:
        raise ValueError(f"evaluator printed more than {_max_result_bytes} bytes to standard output")
    return int(code or proc.returncode), bytes(stdout), bytes(stderr)


def queue_status(archive: Archive, db: sqlite3.Connection) -> dict:
    """Count jobs. A running job whose worker has died is reported as interrupted."""
    counts = dict.fromkeys(("queued", "running", *terminal_states, "interrupted"), 0)
    counts.update(db.execute("SELECT status, COUNT(*) FROM jobs GROUP BY status"))
    if counts["running"]:
        # A live worker holds this lock from before it claims a job until the job is terminal.
        with suppress(Timeout, OSError), FileLock(archive.state / "broker.lock", timeout=0):
            counts["interrupted"], counts["running"] = counts["running"], 0
    return {"queue_depth": counts["queued"], **counts}


class Broker:
    def __init__(
        self,
        archive: Archive,
        config: ProjectConfig,
        on_finish: Callable[[sqlite3.Connection, Candidate], None] | None = None,
    ):
        self.archive = archive
        self.config = config
        self.on_finish = on_finish

    def enqueue(self, db: sqlite3.Connection, candidate: Candidate, target_stage: Stage) -> str:
        """Queue in the caller's submission transaction, without waiting for an evaluator."""
        job_id = str(uuid4())
        db.execute(
            """INSERT INTO jobs(job_id, candidate_id, target_stage, priority, status, enqueued_at, python)
               VALUES (?, ?, ?, ?, 'queued', ?, ?)""",
            (job_id, candidate.id, target_stage, stages.index(target_stage), now(), sys.executable),
        )
        self.archive.emit(db, "job_queued", candidate=candidate,
                          payload={"job_id": job_id, "target_stage": target_stage})
        return job_id

    def reopen(self, db: sqlite3.Connection, job_id: str, candidate: Candidate) -> None:
        """Queue a job again that failed before its first evaluation, such as after too many interruptions."""
        self.archive.update_result(db, candidate.model_copy(update={"failure_reason": None}))
        db.execute("UPDATE jobs SET status='queued', attempts=0, enqueued_at=?, started_at=NULL, finished_at=NULL, "
                   "error=NULL WHERE job_id=?", (now(), job_id))
        self.archive.emit(db, "job_requeued", candidate=candidate, payload={"job_id": job_id})

    def job(self, job_id: str) -> dict:
        with self.archive.read() as db:
            row = db.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
        if row is None:
            raise KeyError(f"Unknown job ID: {job_id}")
        return dict(row)

    def status(self) -> dict:
        with self.archive.read() as db:
            return queue_status(self.archive, db)

    def run_worker(self, until_job_id: str | None = None) -> dict:
        """Drain in priority order, or stop once the requested job is terminal."""
        processed = 0
        lock = FileLock(self.archive.state / "broker.lock")  # A lock cannot be shared with forked processes.

        def finished():
            return until_job_id is not None and self.job(until_job_id)["status"] in terminal_states

        while not finished():
            # Only this lock spans a subprocess. SQLite remains available to other clients.
            # A worker that holds it may finish the requested job long before it lets go.
            try:
                lock.acquire(timeout=-1 if until_job_id is None else 0.5)
            except Timeout:
                continue
            try:
                job = None if finished() else self._claim()
                if job is None:
                    break
                self._run(job)
                processed += 1
            finally:
                lock.release()
        return {"processed": processed, **self.status()}

    def _claim(self) -> sqlite3.Row | None:
        with self.archive.transaction() as db:
            # Owning the exclusive worker lock proves a previous running job was interrupted.
            for row in db.execute(
                "SELECT job_id, candidate_id, attempts FROM jobs WHERE status='running'"
            ).fetchall():
                candidate = self.archive.get_candidate(row["candidate_id"], db=db)
                if row["attempts"] >= _max_attempts:
                    # A job that keeps ending its worker must not block everything behind it.
                    self._finish(db, row["job_id"], candidate.model_copy(update={
                        "valid": False, "failure_reason": f"interrupted {row['attempts']} times before finishing. "
                        "Submit it again in the background, where no time limit applies."}), "failed")
                    continue
                # Everything that is waiting goes first, in case this job is what keeps ending its worker.
                # It does not wait for later jobs as well. Clients stop after their own job, so nobody
                # would ever finish it, and its generation could not close.
                db.execute("UPDATE jobs SET status='queued', started_at=NULL, enqueued_at=? WHERE job_id=?",
                           (now(), row["job_id"]))
                self.archive.emit(db, "job_requeued", candidate=candidate,
                                  payload={"job_id": row["job_id"]})
            job = db.execute(
                "SELECT * FROM jobs WHERE status='queued' "
                "ORDER BY CASE WHEN attempts>0 THEN ? ELSE priority END, enqueued_at, rowid LIMIT 1",
                (len(stages) - 1,),
            ).fetchone()
            if job is not None:
                db.execute("UPDATE jobs SET status='running', started_at=?, attempts=attempts+1 WHERE job_id=?",
                           (now(), job["job_id"]))
                candidate = self.archive.get_candidate(job["candidate_id"], db=db)
                self.archive.emit(db, "job_started", candidate=candidate,
                                  payload={"job_id": job["job_id"]})
            return job

    def _run(self, job: sqlite3.Row) -> None:
        candidate = self.archive.get_candidate(job["candidate_id"])
        job_id = job["job_id"]
        all_cached = True
        try:
            for stage in stages[: job["priority"] + 1]:
                evaluator = verify_evaluator(self.archive.root, self.config)
                key = (candidate.code_sha256, self.config.eval_sha256, stage)
                with self.archive.read() as db:
                    row = db.execute(
                        """SELECT result FROM stage_results
                           WHERE code_sha256=? AND eval_sha256=? AND stage=?""", key
                    ).fetchone()
                start = time.monotonic()
                cached = None
                if row is not None:
                    with suppress(ValueError):  # An unreadable entry is evaluated again.
                        cached = EvalResult.model_validate_json(row["result"])
                result = cached
                if result is None:
                    all_cached = False
                    result = self._evaluate(evaluator, candidate, stage, job["python"])
                elapsed = (time.monotonic() - start) * 1000
                candidate = candidate.model_copy(update={
                    "stage_reached": stage, **result.model_dump(exclude={"stage"})
                })
                # Wait out other writers rather than losing a finished evaluation.
                with self.archive.transaction(timeout=600) as db:
                    if cached is None and result.valid:
                        db.execute(
                            """INSERT OR REPLACE INTO stage_results(code_sha256, eval_sha256, stage, result)
                               VALUES (?, ?, ?, ?)""", (*key, result.model_dump_json())
                        )
                    payload = {"job_id": job_id, "stage": stage, "valid": result.valid,
                               "metrics": result.metrics, "failure_reason": result.failure_reason,
                               "duration_ms": round(elapsed, 3)}
                    self.archive.emit(db, "stage_finished" if cached is None else "stage_cached",
                                      candidate=candidate, payload=payload)
                    if not result.valid or stage == job["target_stage"]:
                        status = "cached" if all_cached else "done"
                        self._finish(db, job_id, candidate, status if result.valid else "failed")
                        return
        except EvaluatorTamperedError as exc:
            failed = candidate.model_copy(update={"valid": False, "failure_reason": str(exc)})
            with self.archive.transaction() as db:
                self._finish(db, job_id, failed, "failed")
            raise

    def _finish(self, db: sqlite3.Connection, job_id: str, candidate: Candidate, status: str):
        self.archive.update_result(db, candidate)
        db.execute("UPDATE jobs SET status=?, finished_at=?, error=? WHERE job_id=?",
                   (status, now(), candidate.failure_reason, job_id))
        self.archive.emit(db, f"job_{status}", candidate=candidate,
                          payload={"job_id": job_id, "status": status, "stage": candidate.stage_reached})
        if self.on_finish is not None:
            self.on_finish(db, candidate)

    def _evaluate(self, evaluator: Path, candidate: Candidate, stage: Stage, python: str | None) -> EvalResult:
        timeout = self.config.stage_timeouts_s[stage]
        if not python or not os.access(python, os.X_OK):
            python = sys.executable
        try:
            # A fresh copy per stage also prevents generated files from changing later stages.
            with tempfile.TemporaryDirectory(prefix="darwinia-", ignore_cleanup_errors=True) as directory:
                target = self.archive.checkout(candidate.code_sha256, Path(directory))
                verify_evaluator(self.archive.root, self.config)
                # The submitter's interpreter has the packages that the candidate was written for.
                command = [python, "-B", str(evaluator), "--candidate", str(target), "--stage", stage]
                code, stdout, stderr = _execute(command, self.archive.root, timeout)
                detail = stderr[-1000:].decode("utf-8", "replace").strip()
                if code:
                    raise ValueError(f"evaluator exited {code}: {detail}")
                try:
                    return self._parse(stdout, stage)
                except json.JSONDecodeError as exc:
                    raise ValueError(f"evaluator did not print one JSON result ({exc}). {detail}") from None
        except EvaluatorTamperedError:
            raise
        except subprocess.TimeoutExpired:
            reason = f"{stage} timeout after {timeout}s"
        except (ValueError, OSError, RecursionError, OverflowError) as exc:
            reason = f"{stage} evaluation error: {str(exc)[:1200]}"
        return EvalResult(stage=stage, valid=False, metrics={}, descriptors={},
                          diagnostics={}, failure_reason=reason)

    def _parse(self, stdout: bytes, stage: Stage) -> EvalResult:
        data = json.loads(stdout.decode("utf-8"))
        # The stdlib decoder accepts NaN and Infinity, even in nested diagnostics.
        json.dumps(data, allow_nan=False)
        result = EvalResult.model_validate(data, strict=True)
        # Fail this candidate now if its result cannot be stored, such as invalid Unicode.
        EvalResult.model_validate_json(result.model_dump_json())
        if result.stage != stage:
            raise ValueError(f"expected {stage} result, received {result.stage}")
        if result.valid:
            for objective in self.config.objectives:
                if objective.name not in result.metrics:
                    raise ValueError(f"missing objective {objective.name}")
            for spec in self.config.descriptors:
                value = result.descriptors.get(spec.name)
                if spec.kind == "binned":
                    if type(value) not in (int, float) or not math.isfinite(value):
                        raise ValueError(f"expected numeric descriptor {spec.name}")
                elif not isinstance(value, (str, int, float, bool)):
                    raise ValueError(f"expected categorical descriptor {spec.name}")
        return result
