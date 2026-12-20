import json
import sqlite3
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor

import pytest
from pydantic import ValidationError

from darwinia.archive import Archive
from darwinia.config import EvaluatorTamperedError, lock_config
from darwinia.models import Candidate, DescriptorSpec, EvalResult, ProjectConfig


def test_reopen_and_deduplicate(tmp_path):
    archive = Archive(tmp_path)
    source = tmp_path / "algorithm.py"
    source.write_text("answer = 42")
    ids = []
    for agent in ("agent1", "agent2"):
        candidate = Candidate(code_sha256=archive.snapshot(source), island="alpha", agent_id=agent)
        with archive.transaction() as db:
            archive.add_candidate(db, candidate)
        ids.append(candidate.id)
    source.write_text("edited")
    assert archive.blob_path(candidate.code_sha256).read_text() == "answer = 42"
    assert len(list((archive.state / "blobs").iterdir())) == 1
    assert [c.id for c in archive.candidates()] == ids
    with archive.read() as db:
        assert db.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        with pytest.raises(sqlite3.OperationalError):
            db.execute("UPDATE candidates SET generation=55")
    code = """from darwinia.archive import Archive
from pathlib import Path
import json
archive = Archive(Path.cwd())
assert [json.loads(line) for line in archive.telemetry.read_text().splitlines()] == archive.events()
print(*[c.agent_id for c in archive.candidates()])
"""
    assert subprocess.check_output([sys.executable, "-c", code], cwd=tmp_path, text=True).strip() == "agent1 agent2"


def test_directory_and_symlink(tmp_path):
    archive = Archive(tmp_path)
    src = tmp_path / "solver"
    src.mkdir()
    (src / "a").write_text("1")
    digest = archive.snapshot(src)
    (src / "a").rename(src / "b")
    assert archive.snapshot(src) != digest
    assert (archive.blob_path(digest) / "a").read_text() == "1"
    (src / "link").symlink_to(src / "b")
    with pytest.raises(ValueError):
        archive.snapshot(src)
    with pytest.raises(ValueError):
        archive.snapshot(tmp_path)


def test_atomic_telemetry_and_replay(tmp_path, monkeypatch):
    archive = Archive(tmp_path)
    with pytest.raises(ValueError), archive.transaction() as db:
        archive.emit(db, "rolled_back")
        raise ValueError
    with monkeypatch.context() as patch:
        patch.setattr(archive, "flush_events", lambda: None)
        with archive.transaction() as db:
            archive.emit(db, "started")
            archive.emit(db, "completed", payload={"duration": 8})
    assert not archive.telemetry.read_bytes()
    with archive.telemetry.open("ab") as log:
        log.write(b'{"event_id":"')
    Archive(tmp_path)
    Archive(tmp_path)
    assert [json.loads(line) for line in archive.telemetry.read_text().splitlines()] == archive.events()
    assert [e["event_type"] for e in archive.events()] == ["started", "completed"]


def test_concurrent_logging(tmp_path):
    archive = Archive(tmp_path)

    def append(i):
        with archive.transaction() as db:
            archive.emit(db, "large", payload={"i": i, "text": "x" * 10000})

    with ThreadPoolExecutor(4) as pool:
        list(pool.map(append, range(16)))
    events = archive.events()
    assert len({e["event_id"] for e in events}) == 16
    assert [json.loads(line) for line in archive.telemetry.read_text().splitlines()] == events


def test_reinitialization_never_relocks_tampered_evaluator(tmp_path):
    path = tmp_path / "eval.py"
    path.write_text("pass")
    yaml = tmp_path / "darwinia.yaml"
    yaml.write_text("project_name: fixture\nobjectives: [{name: cost, direction: minimize, primary: true}]\n")
    locked = lock_config(tmp_path)
    assert locked.eval_sha256 and lock_config(tmp_path) == locked
    path.write_text("raise Exception")
    with pytest.raises(EvaluatorTamperedError):
        lock_config(tmp_path)
    yaml.write_text(yaml.read_text().replace(locked.eval_sha256, "null"))
    with pytest.raises(EvaluatorTamperedError):
        lock_config(tmp_path)


def test_strict_contracts():
    with pytest.raises(ValidationError):
        ProjectConfig(project_name="no primary", objectives=[])
    with pytest.raises(ValidationError):
        DescriptorSpec(name="speed", kind="binned", bins=[2, 1])
    with pytest.raises(ValidationError):
        EvalResult(stage="full", valid="yes", metrics={}, descriptors={}, diagnostics={},
                   failure_reason=None, typo=4)


@pytest.mark.parametrize("suffix", [".cpp", ".cu", ".rs", ".qasm", ".py", ""])
def test_single_file_snapshot_preserves_suffix(tmp_path, suffix):
    archive = Archive(tmp_path)
    path = tmp_path / ("solver" + suffix)
    path.write_bytes(b"candidate source")
    digest = archive.snapshot(path)
    blob = Archive(tmp_path).blob_path(digest)
    assert blob.name == "candidate" + suffix
    assert blob.read_bytes() == path.read_bytes()
    assert archive.snapshot(path) == digest


def test_same_bytes_cannot_silently_change_loader(tmp_path):
    archive = Archive(tmp_path)
    path = tmp_path / "solver.cpp"
    path.write_text("int main() {}")
    digest = archive.snapshot(path)
    renamed = path.rename(tmp_path / "solver.cu")
    with pytest.raises(ValueError, match="suffix"):
        archive.snapshot(renamed)
    assert archive.blob_path(digest).suffix == ".cpp"
