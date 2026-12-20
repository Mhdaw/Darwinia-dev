"""Read-only HTTP telemetry over the populated TSP archive, entirely on loopback."""
import json
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPConnection
from threading import Event, Thread

import pytest

from darwinia import Candidate


@pytest.fixture
def get(tsp_workspace):
    with tsp_workspace.dashboard.serve(port=0) as server:
        assert server.server_address[0] == "127.0.0.1"
        assert server.server_port > 0
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        thread.start()

        def request(path, expected=200):
            conn = HTTPConnection("127.0.0.1", server.server_port, timeout=5)
            try:
                conn.request("GET", path)
                response = conn.getresponse()
                body = response.read().decode()
                assert response.status == expected, (path, body[:300])
                if expected != 200:
                    return
                if path == "/":
                    assert response.headers.get_content_type() == "text/html"
                    return body
                assert response.headers.get_content_type() == "application/json"
                return json.loads(body)
            finally:
                conn.close()

        try:
            yield request
        finally:
            server.shutdown()
            thread.join(timeout=5)
            assert not thread.is_alive()


def test_dashboard_routes_and_filters(tsp_workspace, get):
    ws = tsp_workspace
    original_log = ws.archive.telemetry.read_bytes()
    html = get("/").lower()
    assert "darwinia" in html and "<style" in html and "<script" in html
    assert "dark" in html
    assert all(field in html for field in (
        "stagnation_anchor", "stagnation_count", "stagnation_triggered", "min_improvement_pct"
    ))

    overview = get("/api/overview")
    assert overview["project_name"] == ws.config.project_name
    assert overview["objectives"] == [o.model_dump() for o in ws.config.objectives]
    assert overview["islands"] == ws.status()["islands"]
    legacy = overview["islands"]["island-legacy"]
    assert legacy["stagnation_anchor"] == legacy["pareto"][0]["metrics"]["tour_length"]
    assert legacy["min_improvement_pct"] == 0 and not legacy["stagnation_triggered"]
    assert overview["broker"]["queue_depth"] == 0
    assert overview["worktrees"] == []

    candidates = get("/api/candidates")
    assert len(candidates) == 4
    front = {entry["id"] for island in overview["islands"].values() for entry in island["pareto"]}
    for item in candidates:
        assert Candidate.model_fields.keys() <= item.keys()
        assert item["pareto"] is (item["id"] in front)
    genesis = get("/api/candidates?island=island-genesis")
    assert {c["agent_id"] for c in genesis} == {"mistake", "explorer", "repair"}

    agents = {a["agent_id"]: a for a in get("/api/agents")}
    assert set(agents) == {c["agent_id"] for c in candidates}
    for agent in agents.values():
        assert {"role", "tier", "tasks", "valid_rate", "pareto_wins", "avg_runtime_ms",
                "active_worktree", "recent_failures"} <= agent.keys()
        assert agent["tasks"] == 1
    assert agents["mistake"]["valid_rate"] == 0 and agents["mistake"]["recent_failures"]
    assert agents["repair"]["valid_rate"] == 1 and agents["repair"]["pareto_wins"] == 1
    assert agents["repair"]["avg_runtime_ms"] >= 0

    events = get("/api/events?limit=200")
    assert events == ws.archive.events(limit=200)
    assert get("/api/events?limit=2") == events[-2:]
    query = "/api/events?island=island-genesis&agent=repair&role=mutator&type=stage_finished"
    stages = get(query)
    assert stages == ws.archive.events(island="island-genesis", agent_id="repair",
                                       role="mutator", event_type="stage_finished")
    assert [event["payload"]["stage"] for event in stages] == ["smoke", "proxy", "full"]
    get("/api/events?limit=bad", expected=400)
    get("/api/unknown", expected=404)

    grid = get("/api/map_elites")
    assert len(grid["cells"]) == 3
    assert {cell["candidate_id"] for cell in grid["cells"]} == {c["id"] for c in candidates if c["valid"]}
    assert all({"island", "cell", "candidate_id"} <= cell.keys() for cell in grid["cells"])
    assert any("tour_length" in bridge["objectives"] and bridge["island_b"] == "island-genesis"
               for bridge in grid["bridges"])
    assert ws.archive.telemetry.read_bytes() == original_log
    assert ws.archive.events() == events


def test_dashboard_during_evaluation(tsp_workspace, get, monkeypatch):
    """Hold the real broker lock across a read without timing-dependent sleeps."""
    ws = tsp_workspace
    entered, release = Event(), Event()
    evaluate = ws.broker._evaluate

    def pause_evaluator(*args):
        entered.set()
        assert release.wait(timeout=15)
        return evaluate(*args)

    monkeypatch.setattr(ws.broker, "_evaluate", pause_evaluator)
    path = ws.root / "trial.py"
    path.write_text("PARADIGM = 'index_order'\ndef solve(coords): return list(range(len(coords)))\n")
    queued = ws.submit(path, agent_id="live", wait=False)
    assert get("/api/overview")["broker"]["queue_depth"] == 1
    with ThreadPoolExecutor(max_workers=1) as pool:
        worker = pool.submit(ws.broker.run_worker)
        try:
            assert entered.wait(timeout=5)
            assert get("/api/overview")["broker"]["running"] == 1
            assert get("/api/events?agent=live&type=job_started")[-1]["candidate_id"] == queued["id"]
        finally:
            release.set()
        worker.result(timeout=15)
    assert get("/api/overview")["broker"]["running"] == 0
    completed = next(c for c in get("/api/candidates") if c["id"] == queued["id"])
    assert completed["valid"] and completed["stage_reached"] == "full"
    assert get("/api/events?agent=live&type=job_done")[-1]["candidate_id"] == queued["id"]
