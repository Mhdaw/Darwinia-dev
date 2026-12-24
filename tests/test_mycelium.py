"""Cross-workspace exchange, provenance and specialist discovery."""

import gzip
import io
import json
import os
import subprocess
import tarfile
from pathlib import Path

import pytest

from darwinia import Workspace
from darwinia.archive import Archive
from darwinia.broker import Broker
from darwinia.config import lock_config
from darwinia.models import Candidate
from darwinia.mycelium import Mycelium

legacy_island = "island-legacy"
genesis_island = "island-genesis"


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
    parent = add(a, legacy_island, 2)
    elite = add(a, legacy_island, 9, parent=parent, directory=True)
    other_cell = add(a, legacy_island, 3, family="b")
    evidence = add(a, legacy_island, 4)
    fact_id = a.archive.add_fact("The fixture supports an empty directory", evidence.id)
    add(a, legacy_island, 1)
    add(a, genesis_island, 10)
    path = tmp_path / "bundle.tar.gz"
    report = a.export(path, islands=[legacy_island])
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
        assert {r[0] for r in db.execute("SELECT source_island FROM candidates")} == {legacy_island}
        assert db.execute("SELECT fact_id FROM verified_facts").fetchone()[0] == fact_id


def test_bridges_include_subcase_only_and_minimizing_objective(tmp_path):
    ws = workspace(tmp_path / "local")
    anchor = add(ws, legacy_island, 12)
    fast = add(ws, genesis_island, 10, time=3)
    specialist = add(ws, genesis_island, 8, time=6, case=8)
    add(ws, genesis_island, 6, time=9)
    matches = {r["candidate_b"]: r for r in ws.bridge(legacy_island, genesis_island)}
    assert set(matches) == {fast.id, specialist.id}
    assert matches[fast.id]["candidate_a"] == anchor.id
    assert matches[fast.id]["objectives"] == ["time"]
    assert matches[specialist.id]["objectives"] == []
    assert matches[specialist.id]["sub_scores"] == ["hard"]


def test_genesis_rejects_foreign_remapping_and_ancestry(tmp_path):
    source, dest = workspace(tmp_path / "s"), workspace(tmp_path / "d")
    parent = add(source, legacy_island, 3)
    path = tmp_path / "foreign.tar.gz"
    source.export(path)
    with pytest.raises(ValueError, match="Genesis"):
        dest.merge(path, target_island=genesis_island)
    add(source, genesis_island, 4, parent=parent)
    mixed = tmp_path / "mixed.tar.gz"
    source.export(mixed)
    with pytest.raises(ValueError, match="Genesis"):
        dest.merge(mixed)
    assert not dest.archive.candidates()


def test_import_names_genesis_code_that_is_known_from_another_island(tmp_path):
    source, dest = workspace(tmp_path / "s"), workspace(tmp_path / "d")
    known, new = (add(source, genesis_island, score) for score in (3, 4))
    path = tmp_path / "sync.tar.gz"
    source.export(path, elites_only=False)
    (dest.archive.root / f"{legacy_island}-3").write_text("value = 3\n")
    add(dest, legacy_island, 3)
    with pytest.warns(UserWarning, match="another island") as caught:
        assert dest.merge(path)["imported"] == 2
    message, = (str(warning.message) for warning in caught)
    assert known.id in message and new.id not in message


@pytest.mark.parametrize("score", [7, 0])
def test_reverification_uses_local_evaluator_and_checks_evidence(tmp_path, score):
    source = workspace(tmp_path / "source")
    destination = workspace(tmp_path / "target", score)
    c = add(source, genesis_island, 10)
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
    add(source, genesis_island, 10)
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
    queued = Candidate(code_sha256=source.archive.snapshot(path), island=genesis_island)
    with source.archive.transaction() as db:
        source.archive.add_candidate(db, queued)
        source.broker.enqueue(db, queued, "full")
    child = add(source, genesis_island, 8, parent=queued)
    previous = add(source, genesis_island, 7)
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
    foreign = add(source, legacy_island, 10)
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
        assert db.execute("SELECT source_island FROM candidates").fetchone()[0] == legacy_island
        assert db.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 1


def test_completed_bundle_repairs_older_unverified_import(tmp_path):
    source, dest = workspace(tmp_path / "s"), workspace(tmp_path / "d")
    candidate = add(source, legacy_island, 13)
    path = tmp_path / "finished.tar.gz"
    source.export(path)
    # Model a legacy --all import of a queued submission: no local job was created.
    pending = Candidate(id=candidate.id, code_sha256=candidate.code_sha256, island="peer")
    with dest.archive.transaction() as db:
        dest.archive.add_candidate(db, pending, source_island=legacy_island)
    dest.merge(path)
    local = dest.archive.get_candidate(candidate.id)
    assert local.valid and local.stage_reached == "full" and local.metrics == candidate.metrics
    assert local.island == "peer"
    assert len(dest.archive.events(event_type="mycelium_result_received")) == 1


def test_cpp_suffix_survives_transfer_and_broker_reverification(tmp_path):
    source = workspace(tmp_path / "source")
    file = source.archive.root / "solver.cpp"
    file.write_text("int main() { return 0; }\n")
    candidate = Candidate(code_sha256=source.archive.snapshot(file), island=genesis_island,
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
    candidate = add(source, legacy_island, 8)
    directory = tmp_path / "code"
    directory.mkdir()
    (directory / "candidate.cpp").write_text("int main() {}")
    folder = Candidate(code_sha256=source.archive.snapshot(directory), island=genesis_island,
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


def rewrite(source, target, change):
    """Copy a bundle, letting the test replace a member or drop it by returning None."""
    with tarfile.open(source) as src, tarfile.open(target, "w:gz") as out:
        for member in src:
            data = src.extractfile(member).read() if member.isfile() else b""
            if changed := change(member, data):
                member, data = changed
                member.size = len(data)
                out.addfile(member, io.BytesIO(data))
    return target


@pytest.mark.parametrize("name", [
    "blobs/{}/../../escape", "/blobs/{}", "blobs/{}/a/../b", "other/{}", "blobs/" + "0" * 64,
])
def test_bundle_cannot_write_outside_its_blobs(tmp_path, name):
    source, dest = workspace(tmp_path / "s"), workspace(tmp_path / "d")
    candidate = add(source, legacy_island, 1, directory=True)
    path = tmp_path / "sync.tar.gz"
    source.export(path)

    def rename(member, data):
        if member.name.endswith("solver.py"):
            member.name = name.format(candidate.code_sha256)
        return member, data

    with pytest.raises(ValueError, match="Unexpected bundle entry"):
        dest.merge(rewrite(path, tmp_path / "bad.tar.gz", rename))
    assert not dest.archive.candidates() and not list((dest.archive.state / "blobs").iterdir())


def test_names_with_backslashes_survive_an_exchange(tmp_path):
    source, dest = workspace(tmp_path / "s"), workspace(tmp_path / "d")
    folder = tmp_path / "solver"
    folder.mkdir()
    (folder / "a\\b.txt").write_text("legal on POSIX")
    candidate = Candidate(code_sha256=source.archive.snapshot(folder), island=legacy_island, stage_reached="full",
                          valid=True, metrics={"score": 1, "time": 1}, descriptors={"family": "a"})
    with source.archive.transaction() as db:
        source.archive.add_candidate(db, candidate)
    source.export(tmp_path / "sync.tar.gz")
    assert dest.merge(tmp_path / "sync.tar.gz")["imported"] == 1
    assert (dest.archive.blob_path(candidate.code_sha256) / "a\\b.txt").read_text() == "legal on POSIX"


@pytest.mark.parametrize("damage", ["checksum", "cut", "scores"])
def test_damaged_bundle_is_rejected(tmp_path, damage):
    source, dest = workspace(tmp_path / "s"), workspace(tmp_path / "d")
    add(source, legacy_island, 1)
    path = tmp_path / "sync.tar.gz"
    source.export(path)
    data = bytearray(path.read_bytes())
    if damage == "checksum":
        data[-8] ^= 1
    elif damage == "cut":
        del data[-20:]
    else:
        # Change one digit in the scores and keep the old checksum, as a damaged disk would.
        plain = gzip.decompress(data)
        altered = plain.replace(b'"metrics":{"score":1.0', b'"metrics":{"score":9.0')
        assert altered != plain
        data = bytearray(gzip.compress(altered)[:-8] + data[-8:])
    path.write_bytes(data)
    with pytest.raises(ValueError, match="Unreadable Mycelium bundle"):
        dest.merge(path)
    assert not dest.archive.candidates()


def test_conflicting_identities_import_nothing(tmp_path):
    source, dest = workspace(tmp_path / "s"), workspace(tmp_path / "d")
    known = add(source, legacy_island, 1)
    add(source, legacy_island, 2)
    other = Candidate(id=known.id, code_sha256="a" * 64, island=legacy_island)
    with dest.archive.transaction() as db:
        dest.archive.add_candidate(db, other)
    source.export(tmp_path / "sync.tar.gz", elites_only=False)
    with pytest.raises(ValueError, match="Conflicting candidate identity"):
        dest.merge(tmp_path / "sync.tar.gz")
    assert dest.archive.candidates() == [other]


def test_failed_export_leaves_no_partial_file(tmp_path):
    source = workspace(tmp_path / "s")
    candidate = add(source, legacy_island, 1)
    stored = source.archive.blob_path(candidate.code_sha256)
    stored.chmod(0o644)
    stored.write_text("damaged")
    path = tmp_path / "sync.tar.gz"
    with pytest.raises(ValueError, match="integrity"):
        source.export(path)
    assert not path.exists()
    source.archive.snapshot(source.archive.root / f"{legacy_island}-1")
    assert source.export(path)["blobs"] == 1


def test_interrupted_reverification_resumes(tmp_path, monkeypatch):
    source, dest = workspace(tmp_path / "s"), workspace(tmp_path / "d", 7)
    candidate = add(source, legacy_island, 1)
    source.archive.add_fact("Fixture supports this candidate", candidate.id)
    path = tmp_path / "sync.tar.gz"
    source.export(path)

    def interrupt(**_):
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(dest.broker, "run_worker", interrupt)
        with pytest.raises(KeyboardInterrupt):
            dest.merge(path, reverify=True)
    assert not dest.archive.get_candidate(candidate.id).valid
    report = dest.merge(path, reverify=True)
    assert (report["imported"], report["reverified"], report["facts"]) == (0, 1, 1)
    assert dest.archive.get_candidate(candidate.id).metrics["score"] == 7
    assert dest.merge(path, reverify=True)["reverified"] == 0

    # Too many interruptions end the job, but the same command still brings the result back.
    with dest.archive.transaction() as db:
        dest.archive.update_result(db, candidate.model_copy(update={
            "stage_reached": "none", "valid": False, "metrics": {}, "failure_reason": "interrupted 3 times"}))
        db.execute("UPDATE jobs SET status='failed', attempts=3")
    assert dest.merge(path, reverify=True)["reverified"] == 1
    assert dest.archive.get_candidate(candidate.id).metrics["score"] == 7
    assert dest.broker.status()["failed"] == 0


def test_import_cannot_use_up_the_generations_of_an_island(tmp_path):
    source, dest = workspace(tmp_path / "s"), workspace(tmp_path / "d")
    candidate = add(source, legacy_island, 1)
    with source.archive.transaction() as db:
        db.execute("UPDATE candidates SET generation=? WHERE id=?", (10**8 + 1, candidate.id))
    source.export(tmp_path / "sync.tar.gz")
    with pytest.raises(ValueError, match="Generation 100000001"):
        dest.merge(tmp_path / "sync.tar.gz")
    assert dest.archive.candidates() == []


def test_same_bytes_under_another_name_do_not_block_a_teammate(tmp_path):
    source, dest = workspace(tmp_path / "s"), workspace(tmp_path / "d")
    candidate = add(source, legacy_island, 1)
    local = tmp_path / "solver.py"
    local.write_text("value = 1\n")
    dest.archive.snapshot(local)
    source.export(tmp_path / "sync.tar.gz")
    with pytest.warns(UserWarning, match="already archived with suffix '.py'"):
        assert dest.merge(tmp_path / "sync.tar.gz")["imported"] == 1
    assert dest.archive.blob_path(candidate.code_sha256).name == "candidate.py"


def test_bundle_keeps_executables_and_leaves_out_the_local_account(tmp_path):
    source, dest = workspace(tmp_path / "s"), workspace(tmp_path / "d")
    folder = tmp_path / "solver"
    folder.mkdir()
    for name, mode in (("run.sh", 0o755), ("notes.txt", 0o644)):
        (folder / name).write_text(name)
        (folder / name).chmod(mode)
    candidate = Candidate(code_sha256=source.archive.snapshot(folder), island=legacy_island, stage_reached="full",
                          valid=True, metrics={"score": 1, "time": 1}, descriptors={"family": "a"})
    with source.archive.transaction() as db:
        source.archive.add_candidate(db, candidate)
    add(source, legacy_island, 2)
    path = tmp_path / "sync.tar.gz"
    source.export(path)
    with tarfile.open(path) as stream:
        assert {(m.uid, m.gid, m.uname, m.gname) for m in stream} == {(0, 0, "", "")}
    dest.merge(path)
    copy = dest.archive.checkout(candidate.code_sha256, tmp_path)
    assert os.access(copy / "run.sh", os.X_OK) and not os.access(copy / "notes.txt", os.X_OK)


def test_strongest_bridges_come_first_with_paths(tmp_path):
    ws = workspace(tmp_path / "local")
    anchor = add(ws, legacy_island, 5)
    add(ws, genesis_island, 1, time=4)
    best = add(ws, genesis_island, 6, time=3, case=8)
    pairs = ws.bridge(legacy_island, genesis_island)
    assert [len(p["objectives"]) + len(p["sub_scores"]) for p in pairs] == [3, 1]
    assert Path(pairs[0]["path_a"]).read_text() == "value = 5\n" and pairs[0]["candidate_a"] == anchor.id
    assert Path(pairs[0]["path_b"]).read_text() == "value = 6\n" and pairs[0]["candidate_b"] == best.id
    result = subprocess.run(["darwinia", "mycelium", "bridge", legacy_island, genesis_island, "--limit", "1", "--json"],
                            cwd=ws.archive.root, capture_output=True, text=True, timeout=30)
    assert json.loads(result.stdout) == pairs[:1] and "out of 2" in result.stderr


def test_import_sets_the_baseline_and_earns_no_progress(tmp_path):
    source, dest = workspace(tmp_path / "s"), workspace(tmp_path / "d")
    # The peer numbers its generations independently, so this one matches the open local batch.
    foreign = add(source, legacy_island, 20, time=1, parent=add(source, legacy_island, 2))
    path = tmp_path / "sync.tar.gz"
    source.export(path)
    ws = Workspace.open(dest.archive.root)
    solver = ws.root / "solver.py"
    solver.write_text("value = 11")
    ws.archaeology.seed_legacy(solver)
    assert ws.status()["islands"][legacy_island]["stagnation_anchor"] == 12
    ws.log_event("task_dispatched", "ops", "lead", {"agents": ["a"]}, legacy_island)
    solver.write_text("value = 12")
    ws.submit(solver, island=legacy_island, agent_id="a", wait=False)
    ws.mycelium.merge(path)
    assert ws.status()["islands"][legacy_island]["stagnation_anchor"] == 20
    ws.broker.run_worker()  # The local score of 12 is worse than the imported one.
    state = ws.status()["islands"][legacy_island]
    assert (state["stagnation_count"], state["stagnation_anchor"]) == (1, 20)
    assert [e["candidate_id"] for e in ws.archive.events(event_type="pareto_improved")] == []
    assert state["pareto"][0]["id"] == foreign.id
