import json
import subprocess
import sys
from pathlib import Path

import pytest

from conftest import example_folder, invalid_solver, randomized_solver, two_opt_solver, cli, git, make_project
from darwinia import EvalResult, Workspace

genesis_island = "island-genesis"
legacy_island = "island-legacy"


def test_full_session(tmp_path):
    root = make_project(tmp_path / "tsp")
    assert cli(root, "init")["islands"][genesis_island]["quarantined"]
    seed = cli(root, "archaeology", "seed", "seed_legacy.py", "--island", legacy_island,
               "--hypothesis", "Greedy warm start")
    assert seed["valid"] and seed["generation"] == 0
    checkouts = []
    for task in ("quick", "deep"):
        record = cli(root, "worktree", "create", "--island", genesis_island, "--task-id", task, "--agent", task)
        work = Path(record["path"])
        assert not (work / "seed_legacy.py").exists()
        assert Workspace.open(work).root == root
        assert list(Workspace.open(work).status()["islands"]) == [genesis_island]
        with pytest.raises(ValueError):
            Workspace.open(work).mycelium.bridge(legacy_island, genesis_island)
        checkouts.append(work)

    def submit(work, agent, code, name, track="directed"):
        path = work / name
        path.write_text(code)
        git(work, "add", name)
        git(work, "commit", "-qm", f"Add {name}")
        return cli(work, "submit", name, "--island", genesis_island, "--role", "paradigm_breaker",
                   "--tier", "frontier", "--agent", agent, "--track", track,
                   "--hypothesis", "Improve edge choice", "--delta", "Change search", "--stage", "full")

    fast, deep = checkouts
    bad = submit(fast, "quick", invalid_solver, "bad.py")
    assert bad["stage_reached"] == "smoke" and not bad["valid"]
    cli(root, "log", "--type", "task_dispatched", "--role", "orchestrator", "--agent", "lead",
        "--island", genesis_island, "--payload", '{"agents":["quick","deep"]}')
    quick = submit(fast, "quick", randomized_solver, "quick.py", "mathematical")
    improved = submit(deep, "deep", two_opt_solver, "opt.py")
    assert quick["generation"] == improved["generation"] == 2
    assert improved["worktree_branch"] == "darwinia/island-genesis/deep"
    assert quick["valid"] and improved["valid"]
    assert improved["metrics"]["tour_length"] < seed["metrics"]["tour_length"] < quick["metrics"]["tour_length"]
    assert len(improved["diagnostics"]["sub_scores"]) == 10
    assert improved["metrics"]["runtime_ms"] >= 0
    status = cli(root, "status", "--compact")
    genesis = status["islands"][genesis_island]
    assert genesis["niches"] == 2
    expected = {improved["id"]}
    if quick["metrics"]["runtime_ms"] < improved["metrics"]["runtime_ms"]:
        expected.add(quick["id"])
    assert {c["id"] for c in genesis["pareto"]} == expected
    assert "permutation" in cli(root, "autopsy", "--island", genesis_island)[0]["failure_reason"]
    bridge = cli(root, "mycelium", "bridge", legacy_island, genesis_island)
    assert any(p["candidate_b"] == improved["id"] and "tour_length" in p["objectives"] for p in bridge)
    bundle = tmp_path / "run.tar.gz"
    cli(root, "mycelium", "export", str(bundle))
    peer = make_project(tmp_path / "peer")
    Workspace.init(peer)
    assert cli(peer, "mycelium", "merge", str(bundle))["imported"] == 3
    assert cli(peer, "mycelium", "merge", str(bundle))["imported"] == 0
    for task in ("quick", "deep"):
        cli(root, "worktree", "prune", task)
    ws = Workspace.open(root)
    assert not ws.worktree.list()
    assert ws.archive.blob_path(improved["code_sha256"]).read_text() == two_opt_solver
    events = ws.archive.events()
    assert [json.loads(line) for line in ws.archive.telemetry.read_text().splitlines()] == events
    assert {"initialized", "worktree_created", "task_dispatched", "job_queued", "job_started",
            "stage_finished", "job_done", "job_failed", "pareto_improved", "weight_adjusted",
            "autopsy_logged", "mycelium_exported", "worktree_pruned"} <= {e["event_type"] for e in events}
    assert [e["payload"]["stage"] for e in events if e["event_type"] == "stage_finished"
            and e["candidate_id"] == bad["id"]] == ["smoke"]


@pytest.mark.parametrize("stage,size", [("smoke", 1), ("proxy", 3), ("full", 10)])
def test_fixed_instances(stage, size):
    def run():
        raw = subprocess.check_output([sys.executable, "-B", str(example_folder / "eval.py"),
                                      "--candidate", str(example_folder / "seed_legacy.py"), "--stage", stage])
        return EvalResult.model_validate_json(raw)
    first, second = run(), run()
    assert first.valid and first.metrics["tour_length"] == second.metrics["tour_length"]
    assert len(first.diagnostics["sub_scores"]) == size
    assert first.descriptors["paradigm"] == "nearest_neighbor"
    if stage == "smoke":
        assert first.metrics["runtime_ms"] < 50


@pytest.fixture
def judge(tmp_path):
    root = make_project(tmp_path / "tsp")
    ws = Workspace.init(root)

    def submit(code, **options):
        path = root / "solver.py"
        path.write_text(code)
        return ws.submit(path, **options)

    return submit


@pytest.mark.parametrize("module", ["seed_legacy", "eval"])
def test_candidate_cannot_use_files_of_the_project(judge, module):
    result = judge(f"import {module}\ndef solve(coords): return list(range(len(coords)))\n")
    assert not result["valid"] and "ModuleNotFoundError" in result["failure_reason"]


def test_candidate_output_and_files_stay_out_of_the_result(judge, tmp_path):
    result = judge(
        "import os, subprocess\nfrom pathlib import Path\nprint('loading')\n"
        "def solve(coords):\n"
        "    print('solving')\n    subprocess.run(['echo', 'helper'])\n    os.write(1, b'raw')\n"
        "    Path('notes.txt').write_text('scratch')\n    return list(range(len(coords)))\n")
    assert result["valid"], result["failure_reason"]
    assert not (tmp_path / "tsp/notes.txt").exists()


def test_lazy_solver_is_timed_until_it_has_finished(judge):
    result = judge("""
import time
def solve(coords):
    for city in range(len(coords)):
        time.sleep(0.002)
        yield city
""")
    assert result["valid"] and result["metrics"]["runtime_ms"] > 10


def test_directory_candidate_runs_under_its_own_module_name(tmp_path):
    (tmp_path / "candidate.py").write_text("def order(coords):\n    return list(range(len(coords)))\n")
    (tmp_path / "solver.py").write_text("""
from concurrent.futures import ProcessPoolExecutor
from multiprocessing import get_context
import candidate
def solve(coords):
    with ProcessPoolExecutor(1, get_context("spawn")) as pool:
        return pool.submit(route, coords).result(timeout=20)
def route(coords):
    return candidate.order(coords)
""")
    output = subprocess.check_output(
        [sys.executable, example_folder / "eval.py", "--candidate", tmp_path, "--stage", "smoke"], text=True)
    assert json.loads(output)["failure_reason"] is None


def test_unseeded_candidate_is_still_reproducible(judge):
    code = ("import random\ndef solve(coords):\n    order = list(range(len(coords)))\n"
            "    random.shuffle(order)\n    return order\n")
    first, second = judge(code), judge(code + "# another snapshot\n")
    assert second["status"] == "done"
    assert first["metrics"]["tour_length"] == second["metrics"]["tour_length"]
