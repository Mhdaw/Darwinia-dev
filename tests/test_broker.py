"""Exercise the broker with real Python subprocesses and a shared on-disk queue."""

import json
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

from conftest import process_ended, wait_until
from darwinia.archive import Archive
from darwinia.broker import Broker
from darwinia.config import EvaluatorTamperedError, lock_config
from darwinia.models import Candidate

evaluator = """
import json, os, subprocess, sys, time
from pathlib import Path

path = Path(sys.argv[2])
stage = sys.argv[4]
mode = path.read_text()
path.write_text("changed by evaluator")
if mode.startswith("print:"):
    print(mode[6:])
    sys.exit()
if mode.startswith("helper"):
    helper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    Path("helper.pid").write_text(str(helper.pid))
while mode.startswith("wait-") and not Path(mode).exists():
    time.sleep(0.01)
with open("calls", "a") as log:
    print(mode, stage, "start", file=log, flush=True)
    if mode.startswith("parallel"):
        time.sleep(0.02)
    if mode in ("timeout", "helper-timeout"):
        time.sleep(30)
    if mode == "slow-full" and stage == "full":
        time.sleep(1.2)
    print(mode, stage, "finish", file=log)

valid = mode != "fail-" + stage
result = dict(stage=stage, valid=valid, metrics={"cost": 1.0},
              descriptors={"family": "demo", "radius": 4.0, "extra": True},
              diagnostics={"seen": mode}, failure_reason=None if valid else "invalid tour")
if mode == "extra-output":
    print("diagnostic text must go to stderr")
elif mode == "wrong-stage":
    result["stage"] = "full"
elif mode == "missing-cost":
    result["metrics"] = {}
elif mode == "bad-descriptor":
    result["descriptors"]["radius"] = "four"
elif mode == "bad-type":
    result["valid"] = "true"
elif mode == "nonfinite":
    result["diagnostics"]["x"] = float("nan")
elif mode.startswith("interpreter"):
    result["diagnostics"] = {"submitter": os.environ.get("submitter")}
elif mode == "flood":
    print("x" * 10**6)
    print("x" * 10**6, file=sys.stderr)
elif mode == "crash":
    print("noise " * 10**5 + "last words", file=sys.stderr)
    sys.exit(7)
print(json.dumps(result))
"""


@pytest.fixture
def broker(tmp_path):
    (tmp_path / "eval.py").write_text(evaluator)
    (tmp_path / "darwinia.yaml").write_text("""
project_name: test
objectives:
  - {name: cost, direction: minimize, primary: true}
descriptors:
  - {name: family, kind: categorical}
  - {name: radius, kind: binned, bins: [2, 4]}
stage_timeouts_s: {smoke: 1, proxy: 3, full: 3}
""")
    config = lock_config(tmp_path)
    return Broker(Archive(tmp_path), config)


def enqueue(broker, mode, stage="full", agent="worker"):
    archive = broker.archive
    path = archive.root / f"{agent}.py"
    path.write_text(mode)
    candidate = Candidate(code_sha256=archive.snapshot(path), island="test", agent_id=agent)
    with archive.transaction() as db:
        archive.ensure_island(db, candidate.island)
        archive.add_candidate(db, candidate)
        return broker.enqueue(db, candidate, stage)


def events(broker, name):
    lines = (broker.archive.state / "telemetry.jsonl").read_text().splitlines()
    return [event for event in map(json.loads, lines) if event["event_type"] == name]


def test_broker_cascade_failure_and_retry(broker):
    finished = []
    broker.on_finish = lambda db, c: finished.append(c.id)
    first = enqueue(broker, "fail-proxy")
    second = enqueue(broker, "fail-proxy")
    broker.run_worker()
    candidate = broker.archive.get_candidate(broker.job(first)["candidate_id"])
    assert candidate.stage_reached == "proxy"
    assert not candidate.valid and candidate.failure_reason == "invalid tour"
    assert broker.job(second)["status"] == "failed"
    assert [e["payload"]["stage"] for e in events(broker, "stage_finished")] == [
        "smoke", "proxy", "proxy"
    ]
    assert finished == [candidate.id, broker.job(second)["candidate_id"]]


def test_priority_fifo_and_partial_cache_across_restarts(broker):
    full = enqueue(broker, "same")
    proxy = enqueue(broker, "same", "proxy")
    smoke = enqueue(broker, "same", "smoke")
    other = enqueue(broker, "other", "smoke")
    assert broker.status()["queue_depth"] == 4
    broker.run_worker(until_job_id=other)
    assert broker.status()["queue_depth"] == 2
    assert broker.job(smoke)["status"] == "done"
    assert broker.job(full)["status"] == "queued"
    broker = Broker(Archive(broker.archive.root), broker.config)
    broker.run_worker()
    cached = enqueue(broker, "same")
    broker.run_worker()
    assert broker.job(cached)["status"] == "cached"
    assert [e["payload"]["job_id"] for e in events(broker, "job_started")] == [
        smoke, other, proxy, full, cached
    ]
    assert [e["payload"]["stage"] for e in events(broker, "stage_finished")] == [
        "smoke", "smoke", "proxy", "full"
    ]
    candidate = broker.archive.get_candidate(broker.job(cached)["candidate_id"])
    assert candidate.valid and candidate.stage_reached == "full"
    assert candidate.diagnostics == {"seen": "same"}
    assert broker.archive.blob_path(candidate.code_sha256).read_text() == "same"


@pytest.mark.parametrize("mode", [
    "timeout", "wrong-stage", "bad-type", "extra-output", "missing-cost",
    "bad-descriptor", "nonfinite", "crash",
])
def test_bad_evaluations_stop_at_smoke(broker, mode):
    job_id = enqueue(broker, mode)
    broker.run_worker()
    job = broker.job(job_id)
    assert job["status"] == "failed" and job["error"]
    if mode == "timeout":
        assert "timeout" in job["error"]
    assert [e["payload"]["stage"] for e in events(broker, "stage_finished")] == ["smoke"]


def test_tamper_checked_even_before_cache_hit(broker):
    enqueue(broker, "same")
    broker.run_worker()
    duplicate = enqueue(broker, "same")
    (broker.archive.root / "eval.py").write_text(evaluator + "\n# changed")
    with pytest.raises(EvaluatorTamperedError):
        broker.run_worker()
    assert broker.job(duplicate)["status"] == "failed"
    assert len(events(broker, "stage_finished")) == 3


def test_parallel_submitters_share_queue_and_evaluator(broker):
    ready = Barrier(4, timeout=10)

    def submit(i):
        worker = Broker(broker.archive, broker.config)
        job_id = enqueue(worker, f"parallel-{i % 3}", agent=f"agent-{i}")
        ready.wait()
        worker.run_worker(until_job_id=job_id)
        return worker.job(job_id)

    with ThreadPoolExecutor(max_workers=4) as pool:
        jobs = list(pool.map(submit, range(4)))
    assert len({job["candidate_id"] for job in jobs}) == 4
    assert sorted(job["status"] for job in jobs) == ["cached", "done", "done", "done"]
    calls = (broker.archive.root / "calls").read_text().splitlines()
    assert len(calls) == 18  # Three distinct snapshots, three stages, two markers per run.
    assert [line.split()[-1] for line in calls] == ["start", "finish"] * 9
    assert len(events(broker, "stage_finished")) == 9


def test_every_stage_has_its_own_time_limit(broker):
    job_id = enqueue(broker, "slow-full")  # Longer than the limit of the smoke stage.
    broker.run_worker()
    assert broker.job(job_id)["status"] == "done"


@pytest.mark.parametrize("mode,status", [("helper", "done"), ("helper-timeout", "failed")])
def test_helper_processes_end_with_the_evaluation(broker, mode, status):
    job_id = enqueue(broker, mode, "smoke")
    started = time.monotonic()
    broker.run_worker()
    assert time.monotonic() - started < 10  # The helper would hold the output open for a minute.
    assert broker.job(job_id)["status"] == status
    helper = int((broker.archive.root / "helper.pid").read_text())
    wait_until(lambda: process_ended(helper))


@pytest.mark.parametrize("value", [
    r'"\udcff"', "[" * 500 + "]" * 500, "[" * 100_000 + "]" * 100_000, "1" + "0" * 5000, "NaN", "1e999",
], ids=["surrogate", "nested", "deeply-nested", "digits", "nan", "infinite"])
def test_result_that_cannot_be_stored_fails_only_its_own_job(broker, value):
    result = ('{"stage": "smoke", "valid": true, "metrics": {"cost": 1}, "failure_reason": null, '
              '"descriptors": {"family": "x", "radius": 1}, "diagnostics": {"x": %s}}')
    bad = enqueue(broker, "print:" + result % value)
    good = enqueue(broker, "same")
    broker.run_worker()
    assert broker.job(bad)["status"] == "failed" and broker.job(bad)["error"]
    assert broker.job(good)["status"] == "done"


def test_evaluator_output_is_bounded(broker, monkeypatch):
    monkeypatch.setattr("darwinia.broker._max_result_bytes", 1000)
    flood, crash = enqueue(broker, "flood"), enqueue(broker, "crash")
    broker.run_worker()
    assert "more than 1000 bytes" in broker.job(flood)["error"]
    error = broker.job(crash)["error"]
    assert "exited 7" in error and error.endswith("last words") and len(error) < 2000


def test_unreadable_cache_entry_is_evaluated_again(broker):
    enqueue(broker, "same")
    broker.run_worker()
    with broker.archive.transaction() as db:
        db.execute("UPDATE stage_results SET result='{}' WHERE stage='proxy'")
    again = enqueue(broker, "same")
    broker.run_worker()
    assert broker.job(again)["status"] == "done"
    assert [e["payload"]["stage"] for e in events(broker, "stage_finished")] == [
        "smoke", "proxy", "full", "proxy"
    ]


def test_snapshot_changed_on_disk_is_never_scored(broker):
    job_id = enqueue(broker, "same")
    candidate = broker.archive.get_candidate(broker.job(job_id)["candidate_id"])
    stored = broker.archive.blob_path(candidate.code_sha256)
    stored.chmod(0o644)
    stored.write_text("better")
    broker.run_worker()
    assert broker.job(job_id)["status"] == "failed" and "integrity" in broker.job(job_id)["error"]


def test_interrupted_job_loses_its_turn_and_fails_after_three_attempts(broker):
    first, second = enqueue(broker, "first"), enqueue(broker, "second")
    with broker.archive.transaction() as db:
        db.execute("UPDATE jobs SET status='running', attempts=1 WHERE job_id=?", (first,))
    status = broker.status()
    assert (status["queued"], status["running"], status["interrupted"]) == (1, 0, 1)
    broker.run_worker()
    assert [e["payload"]["job_id"] for e in events(broker, "job_started")] == [second, first]
    assert broker.job(first)["status"] == "done"

    third, fourth = enqueue(broker, "third"), enqueue(broker, "fourth")
    with broker.archive.transaction() as db:
        db.execute("UPDATE jobs SET status='running', attempts=3 WHERE job_id=?", (third,))
    broker.run_worker()
    assert broker.job(third)["status"] == "failed" and "interrupted 3 times" in broker.job(third)["error"]
    assert broker.job(fourth)["status"] == "done"


def test_client_returns_when_its_own_job_is_done(broker):
    broker.config = broker.config.model_copy(
        update={"stage_timeouts_s": dict.fromkeys(("smoke", "proxy", "full"), 20)})
    root = broker.archive.root
    own, other = enqueue(broker, "wait-own", "smoke"), enqueue(broker, "wait-other", "proxy")
    with ThreadPoolExecutor(2) as pool:
        worker = pool.submit(broker.run_worker)
        wait_until(lambda: broker.job(own)["status"] == "running")
        client = pool.submit(Broker(broker.archive, broker.config).run_worker, until_job_id=own)
        (root / "wait-own").touch()
        try:
            client.result(timeout=10)
            assert broker.job(own)["status"] == "done"
            assert broker.job(other)["status"] in ("queued", "running")
        finally:
            (root / "wait-other").touch()
        worker.result(timeout=20)
    assert broker.job(other)["status"] == "done"


def test_job_runs_with_the_interpreter_that_submitted_it(broker, monkeypatch):
    wrapper = broker.archive.root / "python"
    wrapper.write_text(f'#!/bin/sh\nsubmitter=wrapper exec "{sys.executable}" "$@"\n')
    wrapper.chmod(0o755)
    with monkeypatch.context() as patch:
        patch.setattr(sys, "executable", str(wrapper))
        own = enqueue(broker, "interpreter")
        patch.setattr(sys, "executable", "/removed/python")
        removed = enqueue(broker, "interpreter-removed")
    broker.run_worker()

    def submitter(job_id):
        return broker.archive.get_candidate(broker.job(job_id)["candidate_id"]).diagnostics["submitter"]

    assert submitter(own) == "wrapper" and submitter(removed) is None
