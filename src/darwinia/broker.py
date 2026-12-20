"""One durable priority queue and one evaluator at a time per workspace."""

import json
import math
import os
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from contextlib import suppress
from pathlib import Path
from uuid import uuid4

from filelock import FileLock

from .archive import Archive
from .config import EvaluatorTamperedError, verify_evaluator
from .models import Candidate, EvalResult, ProjectConfig, Stage, now

STAGES = ("smoke", "proxy", "full")
TERMINAL = ("done", "failed", "cached")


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
        self.lock = FileLock(archive.state / "broker.lock")

    def enqueue(self, db: sqlite3.Connection, candidate: Candidate, target_stage: Stage) -> str:
        """Queue in the caller's submission transaction, without waiting for an evaluator."""
        job_id = str(uuid4())
        db.execute(
            """INSERT INTO jobs(job_id, candidate_id, target_stage, priority, status, enqueued_at)
               VALUES (?, ?, ?, ?, 'queued', ?)""",
            (job_id, candidate.id, target_stage, STAGES.index(target_stage), now()),
        )
        self.archive.emit(db, "job_queued", candidate=candidate,
                          payload={"job_id": job_id, "target_stage": target_stage})
        return job_id

    def job(self, job_id: str) -> dict:
        with self.archive.read() as db:
            row = db.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
        if row is None:
            raise KeyError(job_id)
        return dict(row)

    def status(self) -> dict:
        counts = dict.fromkeys(("queued", "running", *TERMINAL), 0)
        with self.archive.read() as db:
            counts.update(db.execute("SELECT status, COUNT(*) FROM jobs GROUP BY status"))
        return {"queue_depth": counts["queued"], **counts}

    def run_worker(self, until_job_id: str | None = None) -> dict:
        """Drain in priority order, or stop once the requested job is terminal."""
        processed = 0
        while True:
            # Only this lock spans a subprocess. SQLite remains available to other clients.
            with self.lock:
                if until_job_id is not None and self.job(until_job_id)["status"] in TERMINAL:
                    break
                job = self._claim()
                if job is None:
                    break
                self._run(job)
                processed += 1
        return {"processed": processed, **self.status()}

    def _claim(self) -> sqlite3.Row | None:
        with self.archive.transaction() as db:
            # Owning the exclusive worker lock proves a previous running job was interrupted.
            for row in db.execute("SELECT job_id, candidate_id FROM jobs WHERE status='running'").fetchall():
                db.execute("UPDATE jobs SET status='queued', started_at=NULL WHERE job_id=?",
                           (row["job_id"],))
                candidate = self.archive.get_candidate(row["candidate_id"], db=db)
                self.archive.emit(db, "job_requeued", candidate=candidate,
                                  payload={"job_id": row["job_id"]})
            job = db.execute(
                """SELECT * FROM jobs WHERE status='queued'
                   ORDER BY priority, enqueued_at, rowid LIMIT 1"""
            ).fetchone()
            if job is not None:
                db.execute("UPDATE jobs SET status='running', started_at=? WHERE job_id=?",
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
            for stage in STAGES[: job["priority"] + 1]:
                evaluator = verify_evaluator(self.archive.root, self.config)
                key = (candidate.code_sha256, self.config.eval_sha256, stage)
                with self.archive.read() as db:
                    row = db.execute(
                        """SELECT result FROM stage_results
                           WHERE code_sha256=? AND eval_sha256=? AND stage=?""", key
                    ).fetchone()
                start = time.monotonic()
                if row is None:
                    all_cached = False
                    result = self._evaluate(evaluator, candidate, stage)
                else:
                    result = EvalResult.model_validate_json(row["result"])
                elapsed = (time.monotonic() - start) * 1000
                candidate = candidate.model_copy(update={
                    "stage_reached": stage, **result.model_dump(exclude={"stage"})
                })
                with self.archive.transaction() as db:
                    if row is None and result.valid:
                        db.execute(
                            """INSERT INTO stage_results(code_sha256, eval_sha256, stage, result)
                               VALUES (?, ?, ?, ?)""", (*key, result.model_dump_json())
                        )
                    payload = {"job_id": job_id, "stage": stage, "valid": result.valid,
                               "metrics": result.metrics, "failure_reason": result.failure_reason,
                               "duration_ms": round(elapsed, 3)}
                    self.archive.emit(db, "stage_finished" if row is None else "stage_cached",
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

    def _evaluate(self, evaluator: Path, candidate: Candidate, stage: Stage) -> EvalResult:
        timeout = self.config.stage_timeouts_s[stage]
        try:
            # A fresh copy per stage also prevents generated files from changing later stages.
            with tempfile.TemporaryDirectory(prefix="darwinia-") as directory:
                source = self.archive.blob_path(candidate.code_sha256)
                target = Path(directory) / source.name
                if source.is_dir():
                    shutil.copytree(source, target, symlinks=True)
                else:
                    shutil.copyfile(source, target)
                if self.archive.digest(target) != candidate.code_sha256:
                    raise ValueError("Archived candidate differs from the submitted snapshot")
                verify_evaluator(self.archive.root, self.config)
                command = [sys.executable, "-B", str(evaluator), "--candidate", str(target),
                           "--stage", stage]
                with subprocess.Popen(
                    command, cwd=self.archive.root, stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=os.name == "posix",
                ) as proc:
                    try:
                        stdout, stderr = proc.communicate(timeout=timeout)
                    except BaseException:
                        if os.name == "posix":
                            with suppress(ProcessLookupError):
                                os.killpg(proc.pid, signal.SIGKILL)
                        else:
                            proc.kill()
                        proc.wait()
                        raise
                if proc.returncode:
                    detail = stderr[-1000:].decode("utf-8", "replace").strip()
                    raise ValueError(f"evaluator exited {proc.returncode}: {detail}")
                return self._parse(stdout, stage)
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
