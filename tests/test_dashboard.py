"""Read-only HTTP telemetry over the populated TSP archive, entirely on loopback."""
import json
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPConnection
from threading import Event, Thread

import pytest

from darwinia import Candidate, Workspace


@pytest.fixture
def get(tsp_workspace):
    with tsp_workspace.dashboard.serve(port=0) as server:
        assert server.server_address[0] == "127.0.0.1"
        assert server.server_port > 0
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        thread.start()

        def request(path, expected=200, host=None):
            conn = HTTPConnection("127.0.0.1", server.server_port, timeout=5)
            try:
                conn.request("GET", path, headers={"Host": host} if host else {})
                response = conn.getresponse()
                body = response.read().decode()
                assert response.status == expected, (path, body[:300])
                if expected != 200:
                    assert response.headers.get_content_type() == "application/json"
                    return json.loads(body)["error"]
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
    assert "invalid literal" in get("/api/events?limit=bad", expected=400)
    assert "between" in get("/api/events?limit=0", expected=400)
    assert "Invalid" in get("http://[", expected=400, host="localhost")
    get("/api/unknown", expected=404)
    assert get("/api/latest") == {"event_id": events[-1]["event_id"], "broker": overview["broker"]}
    assert {"repair", "explorer"} <= set(overview["event_filters"]["agent_id"])
    assert {"job_done", "stage_finished"} <= set(overview["event_filters"]["event_type"])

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


def test_only_local_names_may_read_the_dashboard(tsp_workspace, get, monkeypatch):
    for name in ("localhost:8765", "127.0.0.1", "LOCALHOST"):
        assert get("/api/latest", host=name)["event_id"]
    # A website can point its own domain at this computer.
    for name in ("example.com", "example.com:8765", "127.0.0.1.example.com"):
        assert "local address" in get("/api/latest", host=name, expected=403)

    tsp_workspace.archive.db_path.rename(tsp_workspace.archive.db_path.with_suffix(".moved"))
    assert "OperationalError" in get("/api/overview", expected=500)


@pytest.fixture
def small(tmp_path):
    (tmp_path / "eval.py").write_text("pass")
    (tmp_path / "darwinia.yaml").write_text(
        "project_name: small\nobjectives: [{name: cost, direction: minimize, primary: true}]\n"
        "descriptors: [{name: family, kind: categorical}]\n")
    return Workspace.init(tmp_path)


def insert(ws, island, count, **fields):
    defaults = {"stage_reached": "full", "valid": True, "descriptors": {"family": "a"}}
    with ws.archive.transaction() as db:
        for i in range(count):
            ws.archive.add_candidate(db, Candidate(**{
                "code_sha256": f"{island}{i}".encode().hex().ljust(64, "0"), "island": island,
                "metrics": {"cost": i + (100 if island == "island-legacy" else 0)}, **defaults, **fields}))


def test_agents_with_open_reservations_and_checkouts_are_listed(small):
    ws = small
    ws.log_event("task_dispatched", "orchestrator", "main", {"agents": ["waiting", "aborted"]}, "lab")
    ws.log_event("task_withdrawn", "orchestrator", "aborted", {"generation": 1}, "lab")
    ws.log_event("task_dispatched", "scout", "single", {"task": "Read the notes"}, "lab", tier="mid")
    insert(ws, "lab", 1, agent_id="done", role="mutator", tier="frontier", failure_reason="slow", valid=False)
    ws.log_event("task_dispatched", "mutator", "done", {}, "lab")
    with ws.archive.transaction() as db:
        for task, agent in (("notes", None), ("solver", "done")):
            db.execute("INSERT INTO worktrees VALUES(?,'lab','b','p',?,'active','now')", (task, agent))
    rows = {row["agent_id"]: row for row in ws.dashboard.query("/api/agents", {})}
    assert {name: (row["role"], row["tier"], row["tasks"], row["active_worktree"]) for name, row in rows.items()} == {
        "waiting": ("pending", None, 0, None), "single": ("scout", "mid", 1, None),
        "done": ("mutator", "frontier", 1, "solver"), "notes": ("pending", None, 0, "notes")}
    assert rows["done"]["recent_failures"] == ["slow"]
    assert ws.dashboard.query("/api/agents", {"island": "island-genesis"}) == []


def test_large_archives_send_a_limited_number_of_bridges(small):
    insert(small, "island-legacy", 1)
    insert(small, "island-genesis", 60)
    grid = small.dashboard.query("/api/map_elites", {})
    assert len(grid["bridges"]) == 50 and grid["bridge_count"] == 60


def test_older_archive_can_be_opened_by_the_dashboard_first(small):
    insert(small, "island-legacy", 2)
    small.log_event("task_dispatched", "ops", "lead", {"agents": ["a"]}, "island-legacy")
    with small.archive.transaction() as db:
        for table, column in (("dispatches", "withdrawn"), ("dispatches", "task_id"), ("jobs", "attempts"),
                              ("jobs", "python"), ("islands", "stagnation_anchor")):
            db.execute(f"ALTER TABLE {table} DROP COLUMN {column}")
    dashboard = Workspace.open(small.root, readonly=True).dashboard
    island = dashboard.query("/api/overview", {})["islands"]["island-legacy"]
    assert island["pending_dispatches"] == [{"generation": 1, "agent_id": "a"}]
    assert island["stagnation_anchor"] == 100
    assert [row["agent_id"] for row in dashboard.query("/api/agents", {})] == ["local", "a"]
    assert Workspace.open(small.root).status()["islands"]["island-legacy"]["stagnation_anchor"] == 100


def test_worktree_paths_follow_a_moved_project(small, tmp_path):
    with small.archive.transaction() as db:
        db.execute("INSERT INTO worktrees VALUES('task','lab','b','/old/place','a','active','now')")
    assert small.worktree.list()[0]["path"] == str(tmp_path / ".darwinia/worktrees/task")
