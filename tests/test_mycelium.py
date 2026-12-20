"""Cross-workspace exchange, provenance and specialist discovery."""

import io
import tarfile

import pytest

from darwinia.archive import Archive
from darwinia.broker import Broker
from darwinia.config import lock_config
from darwinia.models import Candidate
from darwinia.mycelium import Mycelium

LEGACY = "island-legacy"
GENESIS = "island-genesis"


def workspace(path, score=12):
    path.mkdir()
    (path / "darwinia.yaml").write_text(
        "project_name: sync\nobjectives:\n"
        "  - {name: score, direction: maximize, primary: true}\n"
        "  - {name: time, direction: minimize}\n"
        "descriptors: [{name: family, kind: categorical}]\n"
    )
    (path / "eval.py").write_text(
        "import json, sys\n"
        f"print(json.dumps(dict(stage=sys.argv[-1], valid={score > 0}, "
        f"metrics=dict(score={score}, time=3), descriptors=dict(family='local'), "
        "diagnostics={}, failure_reason=None)))\n"
    )
    archive = Archive(path)
    config = lock_config(path)
    return Mycelium(archive, config, Broker(archive, config))


def add(ws, island, score, *, time=5, case=4, parent=None, directory=False, family="a"):
    path = ws.archive.root / f"{island}-{score}"
    if directory:
        path.mkdir()
        (path / "empty").mkdir()
        (path / "solver.py").write_text(f"value = {score}\n")
    else:
        path.write_text(f"value = {score}\n")
    candidate = Candidate(
        code_sha256=ws.archive.snapshot(path), island=island,
        generation=1 if parent else 0, parent_ids=[parent.id] if parent else [],
        valid=True, stage_reached="full", metrics={"score": score, "time": time},
        diagnostics={"sub_scores": {"hard": case}}, descriptors={"family": family},
    )
    with ws.archive.transaction() as db:
        ws.archive.add_candidate(db, candidate)
    return candidate


def test_elite_closure_facts_and_provenance_across_two_hops(tmp_path):
    a, b, c = [workspace(tmp_path / name) for name in "abc"]
    parent = add(a, LEGACY, 2)
    elite = add(a, LEGACY, 9, parent=parent, directory=True)
    other_cell = add(a, LEGACY, 3, family="b")
    evidence = add(a, LEGACY, 4)
    fact_id = a.archive.add_fact("The fixture supports an empty directory", evidence.id)
    add(a, LEGACY, 1)
    add(a, GENESIS, 10)
    path = tmp_path / "bundle.tar.gz"
    report = a.export(path, islands=[LEGACY])
    assert report["candidates"] == 4 and report["facts"] == 1
    with pytest.raises(FileExistsError):
        a.export(path)
    first = b.merge(path, target_island="island-peer")
    assert first["imported"] == 4 and first["facts"] == 1
    again = b.merge(path, target_island="island-peer")
    assert again["imported"] == again["facts"] == 0
    assert again["skipped"] == 4
    ids = {x.id for x in b.archive.candidates("island-peer")}
    assert ids == {parent.id, elite.id, other_cell.id, evidence.id}
    assert b.archive.get_candidate(elite.id).parent_ids == [parent.id]
    blob = b.archive.blob_path(elite.code_sha256)
    assert (blob / "empty").is_dir() and (blob / "solver.py").read_text() == "value = 9\n"
    assert len(b.archive.events(event_type="mycelium_merged")) == 2

    relay = tmp_path / "relay.tar.gz"
    b.export(relay, islands=["island-peer"])
    c.merge(relay)
    with c.archive.read() as db:
        assert {r[0] for r in db.execute("SELECT source_island FROM candidates")} == {LEGACY}
        assert db.execute("SELECT fact_id FROM verified_facts").fetchone()[0] == fact_id


def test_bridges_include_subcase_only_and_minimizing_objective(tmp_path):
    ws = workspace(tmp_path / "local")
    anchor = add(ws, LEGACY, 12)
    fast = add(ws, GENESIS, 10, time=3)
    specialist = add(ws, GENESIS, 8, time=6, case=8)
    add(ws, GENESIS, 6, time=9)
    matches = {r["candidate_b"]: r for r in ws.bridge(LEGACY, GENESIS)}
    assert set(matches) == {fast.id, specialist.id}
    assert matches[fast.id]["candidate_a"] == anchor.id
    assert matches[fast.id]["objectives"] == ["time"]
    assert matches[specialist.id]["objectives"] == []
    assert matches[specialist.id]["sub_scores"] == ["hard"]


def test_genesis_rejects_foreign_remapping_and_ancestry(tmp_path):
    source, dest = workspace(tmp_path / "s"), workspace(tmp_path / "d")
    parent = add(source, LEGACY, 3)
    path = tmp_path / "foreign.tar.gz"
    source.export(path)
    with pytest.raises(ValueError, match="Genesis"):
        dest.merge(path, target_island=GENESIS)
    add(source, GENESIS, 4, parent=parent)
    mixed = tmp_path / "mixed.tar.gz"
    source.export(mixed)
    with pytest.raises(ValueError, match="Genesis"):
        dest.merge(mixed)
    assert not dest.archive.candidates()


@pytest.mark.parametrize("score", [7, 0])
def test_reverification_uses_local_evaluator_and_checks_evidence(tmp_path, score):
    source = workspace(tmp_path / "source")
    destination = workspace(tmp_path / "target", score)
    c = add(source, GENESIS, 10)
    source.archive.add_fact("Fixture supports this candidate", c.id)
    path = tmp_path / "sync.tar.gz"
    source.export(path)
    with pytest.raises(ValueError, match="Evaluator mismatch"):
        destination.merge(path)
    assert not destination.archive.candidates()
    report = destination.merge(path, reverify=True)
    assert report["reverified"] == 1
    assert report["facts"] == int(score > 0)
    local = destination.archive.get_candidate(c.id)
    assert local.valid is (score > 0)
    assert local.metrics["score"] == score
    assert local.descriptors["family"] == "local"
    assert destination.merge(path, reverify=True)["reverified"] == 0


def test_corrupt_blob_is_rejected_before_publication(tmp_path):
    source, dest = workspace(tmp_path / "s"), workspace(tmp_path / "d")
    add(source, GENESIS, 10)
    path = tmp_path / "sync.tar.gz"
    source.export(path)
    corrupt = tmp_path / "corrupt.tar.gz"
    with tarfile.open(path) as src, tarfile.open(corrupt, "w:gz") as out:
        for member in src:
            data = src.extractfile(member).read()
            if member.name.startswith("blobs/"):
                data = b"x" * len(data)
            out.addfile(member, io.BytesIO(data))
    with pytest.raises(ValueError, match="corrupt"):
        dest.merge(corrupt)
    assert not dest.archive.candidates()
    assert not list((dest.archive.state / "blobs").iterdir())


def test_pending_work_is_excluded_until_completed(tmp_path):
    source, dest = workspace(tmp_path / "source"), workspace(tmp_path / "dest")
    path = source.archive.root / "queued.py"
    path.write_text("value = 1\n")
    queued = Candidate(code_sha256=source.archive.snapshot(path), island=GENESIS)
    with source.archive.transaction() as db:
        source.archive.add_candidate(db, queued)
        source.broker.enqueue(db, queued, "full")
    child = add(source, GENESIS, 8, parent=queued)
    previous = add(source, GENESIS, 7)
    before = tmp_path / "queued.tar.gz"
    assert source.export(before, elites_only=False)["candidates"] == 1
    assert dest.merge(before)["imported"] == 1
    assert dest.archive.candidates() == [previous]

    source.broker.run_worker()
    after = tmp_path / "completed.tar.gz"
    assert source.export(after, elites_only=False)["candidates"] == 3
    assert dest.merge(after)["imported"] == 2
    assert dest.archive.get_candidate(queued.id).stage_reached == "full"
    assert dest.archive.get_candidate(child.id).parent_ids == [queued.id]
    assert dest.merge(after)["imported"] == 0


def test_import_then_verify_once_preserves_uuid_and_origin(tmp_path):
    source, dest = workspace(tmp_path / "source"), workspace(tmp_path / "dest")
    foreign = add(source, LEGACY, 10)
    path = tmp_path / "initial.tar.gz"
    source.export(path)
    assert dest.merge(path, target_island="peer")["imported"] == 1
    assert dest.archive.get_candidate(foreign.id).metrics["score"] == 10
    result = dest.merge(path, reverify=True)
    assert result["imported"] == 0 and result["reverified"] == 1
    assert dest.merge(path, reverify=True)["reverified"] == 0
    verified = dest.archive.get_candidate(foreign.id)
    assert verified.metrics["score"] == 12 and verified.island == "peer"
    with dest.archive.read() as db:
        assert db.execute("SELECT source_island FROM candidates").fetchone()[0] == LEGACY
        assert db.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 1


def test_completed_bundle_repairs_older_unverified_import(tmp_path):
    source, dest = workspace(tmp_path / "s"), workspace(tmp_path / "d")
    candidate = add(source, LEGACY, 13)
    path = tmp_path / "finished.tar.gz"
    source.export(path)
    # Model a legacy --all import of a queued submission: no local job was created.
    pending = Candidate(id=candidate.id, code_sha256=candidate.code_sha256, island="peer")
    with dest.archive.transaction() as db:
        dest.archive.add_candidate(db, pending, source_island=LEGACY)
    dest.merge(path)
    local = dest.archive.get_candidate(candidate.id)
    assert local.valid and local.stage_reached == "full" and local.metrics == candidate.metrics
    assert local.island == "peer"
    assert len(dest.archive.events(event_type="mycelium_result_received")) == 1


def test_cpp_suffix_survives_transfer_and_broker_reverification(tmp_path):
    source = workspace(tmp_path / "source")
    file = source.archive.root / "solver.cpp"
    file.write_text("int main() { return 0; }\n")
    candidate = Candidate(code_sha256=source.archive.snapshot(file), island=GENESIS,
                          valid=True, stage_reached="full", metrics={"score": 12, "time": 3},
                          descriptors={"family": "compiled"})
    with source.archive.transaction() as db:
        source.archive.add_candidate(db, candidate)
    bundle = tmp_path / "compiled.tar.gz"
    source.export(bundle)
    root = tmp_path / "peer"
    root.mkdir()
    (root / "darwinia.yaml").write_text(
        "project_name: compiled\nobjectives: [{name: score, direction: maximize, primary: true}]\n")
    (root / "eval.py").write_text(
        "import json, sys\nfrom pathlib import Path\n"
        "suffix = Path(sys.argv[2]).suffix\n"
        "print(json.dumps(dict(stage=sys.argv[4], valid=suffix=='.cpp', metrics={'score': 1}, "
        "descriptors={}, diagnostics={'suffix': suffix}, failure_reason=None)))\n")
    config = lock_config(root)
    archive = Archive(root)
    destination = Mycelium(archive, config, Broker(archive, config))
    assert destination.merge(bundle, reverify=True)["reverified"] == 1
    result = archive.get_candidate(candidate.id)
    assert result.valid and result.stage_reached == "full"
    assert result.diagnostics == {"suffix": ".cpp"}
    assert archive.blob_path(candidate.code_sha256).suffix == ".cpp"


def test_legacy_bundle_without_suffix_and_single_entry_directory(tmp_path):
    source, dest = workspace(tmp_path / "s"), workspace(tmp_path / "d")
    candidate = add(source, LEGACY, 8)
    directory = tmp_path / "code"
    directory.mkdir()
    (directory / "candidate.cpp").write_text("int main() {}")
    folder = Candidate(code_sha256=source.archive.snapshot(directory), island=GENESIS,
                       stage_reached="full", valid=True, metrics={"score": 7, "time": 4},
                       descriptors={"family": "folder"})
    with source.archive.transaction() as db:
        source.archive.add_candidate(db, folder)
    current = tmp_path / "current.tar.gz"
    legacy = tmp_path / "legacy.tar.gz"
    source.export(current)
    with tarfile.open(current) as src, tarfile.open(legacy, "w:gz") as out:
        for member in src:
            member.pax_headers.pop("darwinia.suffix", None)
            out.addfile(member, src.extractfile(member) if member.isfile() else None)
    assert dest.merge(legacy)["imported"] == 2
    assert dest.archive.blob_path(candidate.code_sha256).name == "candidate.py"
    assert (dest.archive.blob_path(folder.code_sha256) / "candidate.cpp").is_file()
