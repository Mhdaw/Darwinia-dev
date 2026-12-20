"""Exercise the broker with real Python subprocesses and a shared on-disk queue."""

import json
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

from darwinia.archive import Archive
from darwinia.broker import Broker
from darwinia.config import EvaluatorTamperedError, lock_config
from darwinia.models import Candidate

EVALUATOR = """
import json, sys, time
from pathlib import Path

path = Path(sys.argv[2])
stage = sys.argv[4]
mode = path.read_text()
path.write_text("changed by evaluator")
with open("calls", "a") as log:
    print(mode, stage, "start", file=log, flush=True)
    if mode.startswith("parallel"):
        time.sleep(0.02)
    if mode == "timeout":
        time.sleep(30)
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
elif mode == "crash":
    sys.exit(7)
print(json.dumps(result))
"""


@pytest.fixture
def broker(tmp_path):
    (tmp_path / "eval.py").write_text(EVALUATOR)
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
    (broker.archive.root / "eval.py").write_text(EVALUATOR + "\n# changed")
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
