import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from darwinia import Workspace
from darwinia.cli import app


def command(*args, expected=0):
    result = CliRunner().invoke(app, [*args, "--json"])
    assert result.exit_code == expected, (result.output, result.exception)
    return json.loads(result.output)


@pytest.fixture
def project(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    Path("eval.py").write_text("""
import sys, json
from pathlib import Path
score = float(Path(sys.argv[2]).read_text())
print(json.dumps(dict(stage=sys.argv[4], valid=score>=0, metrics={"cost": score},
    descriptors={"method":str(score)}, diagnostics={},
    failure_reason="negative" if score < 0 else None)))
""")
    Path("darwinia.yaml").write_text("""
project_name: integration
objectives: [{name: cost, direction: minimize, primary: true}]
descriptors: [{name: method, kind: categorical}]
""")
    Path("solver.py").write_text("1")
    Path("memory.md").write_text("keep this")
    return tmp_path


def test_agent_session(project):
    init = command("init")
    ws = Workspace.open()
    assert init == ws.status() == command("init")
    assert Path("memory.md").read_text() == "keep this"
    island = "island-genesis"
    assert init["islands"][island]["quarantined"]
    event = command("log", "--type", "task_dispatched", "--role", "orchestrator", "--agent", "lead",
                    "--island", island, "--payload", '{"agents":["a","b"]}')
    assert event["payload"]["generation"] == 1
    args = ["submit", "solver.py", "--island", island, "--role", "mutator", "--tier", "frontier",
            "--track", "mathematical", "--hypothesis", "compare", "--delta", "replace search",
            "--stage", "full"]
    queued = command(*args, "--agent", "a", "--no-wait")
    assert queued["status"] == "queued" and not queued["valid"]
    assert command("broker", "status")["queue_depth"] == 1
    assert command("broker", "run")["done"] == 1
    assert ws.status()["islands"][island]["directed_weight"] == .70
    Path("solver.py").write_text("2")
    other = command(*args, "--agent", "b", "--parent", queued["id"])
    assert other["generation"] == 1 and other["mechanism_delta"] == "replace search"
    assert other["track"] == "mathematical" and other["parent_ids"] == [queued["id"]]
    parents = command("sample", "--island", island, "--mode", "crossover", "--seed", "33")
    assert len(parents) == 2 and {Path(p["path"]).read_text() for p in parents} == {"1", "2"}
    assert command("status", "--compact") == ws.status(compact=True)
    assert ws.status()["islands"][island]["directed_weight"] == .80
    cached = command(*args, "--agent", "c", "--parent", queued["id"], "--parent", other["id"])
    assert cached["status"] == "cached" and len(cached["parent_ids"]) == 2
    assert ws.status()["islands"][island]["stagnation_count"] == 1
    assert not command("autopsy")
    assert not command("worktree", "list")
    assert command("log", "--type", "custom", "--role", "ops", "--agent", "x",
                   "--payload", "[]", expected=1)["error"] == "ValueError"


def test_sdk_seed_quarantine_and_history(project):
    ws = Workspace.init(project)
    seed = ws.archaeology.seed_legacy("solver.py")
    assert seed["valid"] and seed["generation"] == 0
    with pytest.raises(ValueError, match="Genesis"):
        ws.submit("solver.py", parent_ids=[seed["id"]])
    assert not ws.sample("island-genesis", "crossover", seed=1)
    assert ws.sample("island-legacy", "exploit", seed=1)[0]["id"] == seed["id"]
    Path("solver.py").write_text("-2")
    bad = ws.submit("solver.py")
    assert ws.autopsy("island-genesis")[0]["id"] == bad["id"]
    assert not ws.autopsy("island-legacy")
    assert not ws.status()["islands"]["island-genesis"]["pareto"]


def test_json_errors(project):
    assert "init" in command("status", expected=1)["message"]
    assert command("submit", "solver.py", expected=2)["error"]
    Workspace.init(project)
    assert command("sample", "--island", "bad", "--mode", "unknown", expected=1)["error"]


def test_reopen_checks_evaluator(project):
    from darwinia import EvaluatorTamperedError
    Workspace.init(project)
    Path("eval.py").write_text("raise RuntimeError")
    with pytest.raises(EvaluatorTamperedError):
        Workspace.open(project)


def test_logged_withdrawal_unblocks_later_generations(project):
    ws = Workspace.init(project)
    island = "island-genesis"
    ws.log_event("task_dispatched", "orchestrator", "ops", {"agents": ["a", "b"]}, island)
    ws.submit("solver.py", agent_id="a")
    ws.submit("solver.py", agent_id="c")
    assert ws.status()["islands"][island]["pending_dispatches"] == [
        {"generation": 1, "agent_id": "b"}]
    command("log", "--type", "task_withdrawn", "--role", "mutator", "--agent", "b",
            "--island", island, "--payload", '{"generation":1}')
    assert ws.status()["islands"][island]["pending_dispatches"] == []
    assert ws.status()["islands"][island]["stagnation_count"] == 1
    assert len(ws.archive.events(event_type="task_withdrawn")) == 1


@pytest.mark.parametrize("direction,sign", [("maximize", 1), ("minimize", -1)])
def test_stagnation_tracks_cumulative_primary_gain(project, direction, sign):
    config = project / "darwinia.yaml"
    config.write_text(config.read_text().replace("minimize", direction)
                      + "min_improvement_pct: 0.5\nstagnation_window: 5\n")
    ws = Workspace.init(project)
    island = "island-legacy"
    path = project / "solver.py"
    path.write_text("100")
    ws.archaeology.seed_legacy(path)
    assert ws.status()["islands"][island]["stagnation_anchor"] == 100
    score = 100
    for generation in range(1, 6):
        score *= 1 + sign * .0005
        path.write_text(str(score))
        result = ws.submit(path, island=island)
        status = command("status", "--compact")["islands"][island]
        assert status["stagnation_anchor"] == 100
        assert status["min_improvement_pct"] == .5
        assert status["stagnation_count"] == generation
        assert status["stagnation_triggered"] is (generation == 5)
        assert status["pareto"][0]["id"] == result["id"]
    assert status["valid_full"] == 6 and status["directed_weight"] == .55
    assert len(ws.archive.events(event_type="pareto_improved")) == 5
    overview = Workspace.open(project, readonly=True).dashboard.query("/api/overview", {})
    assert overview["islands"][island]["stagnation_triggered"]
    assert overview["islands"]["island-genesis"]["stagnation_anchor"] is None

    # +0.6% from the anchor is less than +0.5% from the last micro-gain.
    score = 100 + sign * .6
    path.write_text(str(score))
    Workspace.open(project).submit(path, island=island)
    status = command("status", "--compact")["islands"][island]
    assert status["stagnation_anchor"] == score and status["stagnation_count"] == 0
    assert not status["stagnation_triggered"] and status["directed_weight"] == .65
    assert ws.archive.events(event_type="generation_finished")[-1]["payload"]["stagnation_anchor"] == score


def test_stagnation_uses_closed_batches_and_best_primary(project):
    with (project / "darwinia.yaml").open("a") as f:
        f.write("min_improvement_pct: 0.5\n")
    ws = Workspace.init(project)
    island = "island-genesis"
    ws.log_event("task_dispatched", "ops", "lead", {"agents": ["a", "b"]}, island)
    ws.submit("solver.py", island=island, agent_id="a")
    assert ws.status()["islands"][island]["stagnation_anchor"] is None
    Path("solver.py").write_text("2")
    ws.submit("solver.py", island=island, agent_id="b")
    assert ws.status()["islands"][island]["stagnation_anchor"] == 1
    for stage in ("smoke", "proxy"):
        Path("solver.py").write_text("0")
        ws.submit("solver.py", island=island, stage=stage)
    assert ws.status()["islands"][island]["stagnation_count"] == 0
    Path("solver.py").write_text("-10")
    ws.submit("solver.py", island=island)
    status = ws.status()["islands"][island]
    assert status["stagnation_count"] == 1 and status["stagnation_anchor"] == 1


def test_existing_workspace_upgrade_and_default_threshold(project):
    ws = Workspace.init(project)
    ws.submit("solver.py")
    ws.submit("solver.py")
    with ws.archive.transaction() as db:
        db.execute("ALTER TABLE islands DROP COLUMN stagnation_anchor")
    lock = project / ".darwinia/config.lock.json"
    old = json.loads(lock.read_text())
    old.pop("min_improvement_pct")
    lock.write_text(json.dumps(old))
    for readonly in (True, False):
        state = Workspace.open(project, readonly=readonly).status()["islands"]["island-genesis"]
        assert state["stagnation_anchor"] == 1 and state["stagnation_count"] == 1
        assert state["min_improvement_pct"] == 0.0
    Path("solver.py").write_text("0.999999")
    ws.submit("solver.py")
    state = ws.status()["islands"]["island-genesis"]
    assert state["stagnation_anchor"] == .999999 and state["stagnation_count"] == 0


def test_foreign_facts_reach_new_genesis_only_as_evidence(tmp_path):
    from conftest import make_project
    ws = Workspace.init(make_project(tmp_path / "source"))
    seed = ws.archaeology.seed_legacy("seed_legacy.py")
    ws.archive.add_fact("The tour closes at the initial city.", seed["id"])
    bundle = tmp_path / "facts.tar.gz"
    ws.mycelium.export(bundle)
    peer = Workspace.init(make_project(tmp_path / "peer"))
    facts = peer.root / "verified_facts.md"
    facts.write_text("Manually verified domain constraints")
    peer.mycelium.merge(bundle)
    tree = peer.worktree.create("island-genesis", "fresh")
    text = (Path(tree["path"]) / facts.name).read_text()
    assert "The tour closes at the initial city." in text and "Manually verified" in text
    assert "seed_legacy.py" not in text and "island-legacy" not in text
    assert facts.read_text() == "Manually verified domain constraints"
