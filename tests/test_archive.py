import errno
import json
import os
import shutil
import sqlite3
import stat
import subprocess
import sys
import time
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
    stored = archive.blob_path(candidate.code_sha256)
    assert stored.read_text() == "answer = 42" and not stored.stat().st_mode & 0o222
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
    with pytest.raises(ValueError, match="Unsupported"):
        archive.snapshot(src)
    with pytest.raises(ValueError, match="own archive"):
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
    with pytest.raises(EvaluatorTamperedError, match="Restore the eval.py"):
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


def test_generated_entries_are_not_part_of_a_candidate(tmp_path):
    archive = Archive(tmp_path)
    source = tmp_path / "solver"
    source.mkdir()
    (source / "main.py").write_text("answer = 42")
    digest = archive.snapshot(source)
    for name in (".git", "__pycache__"):
        (source / name).mkdir()
        (source / name / "data").write_text("generated")
    (source / ".DS_Store").write_text("generated")
    assert archive.snapshot(source) == digest

    # An agent ran the stored code in place, which left a cache beside it.
    stored = archive.blob_path(digest)
    (stored / "__pycache__").mkdir()
    (stored / "__pycache__/main.pyc").write_text("generated")
    assert [p.name for p in archive.checkout(digest, tmp_path / "copy").iterdir()] == ["main.py"]


def test_older_snapshot_with_generated_entries_stays_usable(tmp_path):
    archive = Archive(tmp_path)
    source = tmp_path / "solver"
    (source / ".git").mkdir(parents=True)
    (source / ".git/HEAD").write_text("ref: refs/heads/main")
    (source / "main.py").write_text("answer = 42")
    digest = archive.digest(source)
    shutil.copytree(source, archive.state / "blobs" / digest / "source")
    copy = archive.checkout(digest, tmp_path / "copy")
    assert (copy / ".git/HEAD").is_file() and archive.digest(copy) == digest


def test_snapshot_replaces_a_copy_that_was_changed_on_disk(tmp_path):
    archive = Archive(tmp_path)
    source = tmp_path / "solver.py"
    source.write_text("answer = 42")
    digest = archive.snapshot(source)
    stored = archive.blob_path(digest)
    stored.chmod(0o644)
    stored.write_text("answer = 0")
    with pytest.raises(ValueError, match="integrity"):
        archive.checkout(digest, tmp_path)
    assert archive.snapshot(source) == digest
    assert archive.blob_path(digest).read_text() == "answer = 42"
    kept, = archive.state.glob("damaged-*")
    assert (kept / "candidate.py").read_text() == "answer = 0"


def test_failed_repair_leaves_the_stored_copy_in_place(tmp_path, monkeypatch):
    archive = Archive(tmp_path)
    source = tmp_path / "solver.py"
    source.write_text("answer = 42")
    stored = archive.blob_path(archive.snapshot(source))
    stored.chmod(0o644)
    stored.write_text("answer = 0")

    def full(*args):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(archive, "_copy", full)
    with pytest.raises(OSError, match="No space left"):
        archive.snapshot(source)
    assert stored.read_text() == "answer = 0" and not list(archive.state.glob("damaged-*"))


@pytest.mark.parametrize("directory", [False, True])
def test_archived_path_can_be_used_and_submitted_again(tmp_path, directory):
    archive = Archive(tmp_path)
    source = tmp_path / "solver.py"
    if directory:
        source = tmp_path / "solver"
        source.mkdir()
    (source / "main.py" if directory else source).write_text("answer = 42")
    digest = archive.snapshot(source)
    stored = archive.blob_path(digest)
    # Traces of agents that profiled, compiled or ran the stored code in place.
    for name in ("candidate.prof", "candidate"):
        stored.with_name(name).write_text("generated")
    if directory:
        (stored / "__pycache__").mkdir()
        (stored / "__pycache__/main.pyc.123").symlink_to("vanished")
    assert archive.blob_path(digest) == stored
    for path in (stored, source):
        assert archive.snapshot(path) == digest
    (tmp_path / "copy").mkdir()
    copy = archive.checkout(digest, tmp_path / "copy")
    assert archive.digest(copy) == digest and stored.exists()
    assert not list(archive.state.glob("damaged-*"))


@pytest.mark.skipif(not hasattr(os, "chflags"), reason="Only macOS and BSD can lock a file this way")
def test_locked_files_do_not_stay_locked(tmp_path):
    archive = Archive(tmp_path)
    library = tmp_path / "solver/lib"
    library.mkdir(parents=True)
    (library / "part.py").write_text("answer = 42")
    os.chflags(library, stat.UF_IMMUTABLE)
    try:
        digest = archive.snapshot(library.parent)
    finally:
        os.chflags(library, 0)
    copy = archive.checkout(digest, tmp_path / "copy")
    (copy / "lib/result.txt").write_text("The evaluator owns its copy")


@pytest.mark.parametrize("directory", [False, True])
def test_executable_files_stay_executable(tmp_path, directory):
    archive = Archive(tmp_path)
    source = tmp_path / "solver"
    script = source / "run.sh" if directory else source
    script.parent.mkdir(exist_ok=True)
    script.write_text("#!/bin/sh\necho 42\n")
    digest = archive.snapshot(source)
    script.chmod(0o755)  # Another submission of the same bytes.
    assert archive.snapshot(source) == digest
    (tmp_path / "copy").mkdir()
    copy = archive.checkout(digest, tmp_path / "copy")
    script = copy / "run.sh" if directory else copy
    assert subprocess.check_output([script], text=True) == "42\n"
    script.write_text("changed")  # The evaluator owns its copy.


@pytest.mark.parametrize("content", [
    b"not json\n", b'{"event_id": 1}\n', b'["list"]\n', b"unknown fragment", b"\xff\xfe\n",
    b'{"event_id":"00000000-0000-4000-8000-000000000000"}\n',
])
def test_unreadable_event_mirror_is_rebuilt(tmp_path, content):
    archive = Archive(tmp_path)
    with archive.transaction() as db:
        archive.emit(db, "started")
    archive.telemetry.write_bytes(content)
    with pytest.warns(UserWarning, match="Rebuilt"):
        Archive(tmp_path)
    assert next(archive.state.glob("telemetry.damaged-*")).read_bytes() == content
    with archive.transaction() as db:
        archive.emit(db, "completed")
    assert [json.loads(line) for line in archive.telemetry.read_text().splitlines()] == archive.events()
    assert len(archive.events()) == 2


def test_unavailable_event_mirror_does_not_fail_a_committed_command(tmp_path):
    archive = Archive(tmp_path)
    archive.telemetry.unlink(missing_ok=True)
    archive.telemetry.mkdir()
    with pytest.warns(UserWarning, match="Events are missing"), archive.transaction() as db:
        archive.emit(db, "started")
    archive.telemetry.rmdir()
    Archive(tmp_path)
    assert json.loads(archive.telemetry.read_text())["event_type"] == "started"


def test_opening_a_current_archive_does_not_wait_for_a_writer(tmp_path):
    archive = Archive(tmp_path)
    with archive.transaction() as db:
        archive.emit(db, "started")
        started = time.monotonic()
        Archive(tmp_path)
        assert time.monotonic() - started < 5


def test_state_folder_stays_out_of_git(tmp_path):
    archive = Archive(tmp_path)
    ignore = archive.state / ".gitignore"
    assert ignore.read_text() == "*\n"
    ignore.write_text("blobs/\n")
    Archive(tmp_path)
    assert ignore.read_text() == "blobs/\n"


def test_short_candidate_ids(tmp_path):
    archive = Archive(tmp_path)
    ids = ["12345678-0000-4000-8000-000000000001", "12345678-0000-4000-8000-000000000002",
           "87654321-0000-4000-8000-000000000003"]
    with archive.transaction() as db:
        for key in ids:
            archive.add_candidate(db, Candidate(id=key, code_sha256="a" * 64, island="lab"))
    assert archive.get_candidate("87654321").id == ids[2]
    assert archive.get_candidate(ids[0]).id == ids[0]
    for key, message in [("12345678", "Ambiguous"), ("8765432", "Unknown"), ("8765432_", "Unknown"), ("", "Unknown")]:
        with pytest.raises(KeyError, match=message):
            archive.get_candidate(key)


def test_facts_need_current_evidence(tmp_path):
    archive = Archive(tmp_path)
    passed = Candidate(code_sha256="a" * 64, island="lab", stage_reached="full", valid=True)
    partial = Candidate(code_sha256="b" * 64, island="lab", stage_reached="proxy", valid=True)
    with archive.transaction() as db:
        archive.add_candidate(db, passed)
        archive.add_candidate(db, partial)
    fact = archive.add_fact("Tours are closed", passed.id[:8])
    assert [f["fact_id"] for f in archive.verified_facts()] == [fact]
    assert archive.verified_facts()[0]["evidence_candidate_id"] == passed.id
    for statement, evidence in [("Tours are open", partial.id), ("  ", passed.id), (None, passed.id)]:
        with pytest.raises(ValueError):
            archive.add_fact(statement, evidence)
    with archive.transaction() as db:
        archive.update_result(db, passed.model_copy(update={"valid": False, "failure_reason": "retested"}))
    assert archive.verified_facts() == []


def test_missing_candidate_is_named(tmp_path):
    with pytest.raises(FileNotFoundError, match="No such file or directory: .*absent.py"):
        Archive(tmp_path).snapshot(tmp_path / "absent.py")
