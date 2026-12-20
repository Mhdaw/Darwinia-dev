"""Loopback telemetry server. Every request reads a short, consistent WAL snapshot."""
import json
from collections import defaultdict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.resources import files
from statistics import fmean
from urllib.parse import parse_qs, urlsplit

from .archive import Archive
from .mycelium import bridge_candidates
from .selection import build_grid, compute_pareto_front
from .workspace import summarize


class DashboardServer:
    def __init__(self, archive, config):
        self.archive = Archive(archive.root, readonly=True)
        self.config = config

    def _agents(self, candidates, front, worktrees, dispatches):
        groups = defaultdict(list)
        counts = defaultdict(int)
        for c in candidates:
            groups[c.agent_id, c.role, c.tier].append(c)
        for agent, role, tier, payload in dispatches:
            agents = json.loads(payload).get("agents")
            if agents:
                # A batch log belongs to the dispatcher. Count its tasks under their assignees.
                for member in agents:
                    if not any(key[0] == member for key in groups):
                        groups[member, "pending", None]
            elif agent:
                counts[agent, role, tier] += 1
                groups[agent, role, tier]
        active = {w["agent_id"]: w["task_id"] for w in worktrees if w["agent_id"]}
        for owner in active:
            if not any(key[0] == owner for key in groups):
                groups[owner, "pending", None]
        rows = []
        for (agent, role, tier), entries in groups.items():
            runs = [c for c in entries if c.stage_reached != "none" or c.failure_reason]
            times = [c.metrics["runtime_ms"] for c in runs if c.valid and "runtime_ms" in c.metrics]
            rows.append({
                "agent_id": agent, "role": role, "tier": tier,
                "tasks": max(len(entries), counts[agent, role, tier]),
                "valid_rate": sum(c.valid for c in runs) / len(runs) if runs else 0,
                "pareto_wins": sum(c.id in front for c in runs),
                "avg_runtime_ms": fmean(times) if times else None,
                "active_worktree": active.get(agent),
                "recent_failures": [c.failure_reason for c in runs if c.failure_reason][-3:],
                "candidate_ids": [c.id for c in entries],
            })
        return sorted(rows, key=lambda row: (-row["pareto_wins"], row["agent_id"]))

    def query(self, route, params):
        island = params.get("island")
        agent = params.get("agent", params.get("agent_id"))
        role = params.get("role")
        with self.archive.read() as db:
            if route == "/api/events":
                limit = int(params.get("limit", 200))
                if not 1 <= limit <= 5000:
                    raise ValueError("limit must be between 1 and 5000")
                return self.archive.events(limit, db=db, island=island, agent_id=agent, role=role,
                                           event_type=params.get("type", params.get("event_type")))
            if route not in {"/api/overview", "/api/candidates", "/api/agents", "/api/map_elites"}:
                raise KeyError(route)
            worktrees = [dict(row) for row in db.execute(
                "SELECT * FROM worktrees WHERE status!='pruned' ORDER BY created_at"
            ) if not island or row["island"] == island]
            if route == "/api/overview":
                broker = dict.fromkeys(("queued", "running", "done", "cached", "failed"), 0)
                broker.update(db.execute("SELECT status,count(*) FROM jobs GROUP BY status"))
                broker["queue_depth"] = broker["queued"]
                return {
                    "project_name": self.config.project_name,
                    "objectives": [o.model_dump() for o in self.config.objectives],
                    "descriptors": [d.model_dump() for d in self.config.descriptors],
                    "broker": broker, "worktrees": worktrees,
                    "islands": summarize(self.archive, self.config, db, island),
                }
            rows = self.archive.candidates(island, db)
            dispatches = db.execute(
                "SELECT agent_id,role,tier,payload FROM events WHERE event_type='task_dispatched' "
                "AND (? IS NULL OR island=?)", (island, island)
            ).fetchall() if route == "/api/agents" else []
        # Compute cross-island comparisons after releasing the read transaction.
        if route == "/api/map_elites":
            groups = defaultdict(list)
            for c in rows:
                groups[c.island].append(c)
            cells = [
                {"island": name, "cell": list(key), "candidate_id": c.id, "metrics": c.metrics}
                for name, group in groups.items() for key, c in build_grid(group, self.config).items()
            ]
            pairs = []
            for a in groups:
                for b in groups:
                    if a != b:
                        pairs.extend(bridge_candidates(rows, a, b, self.config.objectives))
            return {"cells": cells, "bridges": pairs}
        front = {c.id for c in compute_pareto_front(rows, self.config.objectives)}
        if route == "/api/agents":
            return self._agents(rows, front, worktrees, dispatches)
        return [
            {**c.model_dump(), "pareto": c.id in front} for c in rows
            if (not agent or c.agent_id == agent) and (not role or c.role == role)
            and (not params.get("tier") or c.tier == params["tier"])
        ]

    def serve(self, host="127.0.0.1", port=8765):
        """Return a bound server, allowing callers to choose their own lifecycle."""
        page = files("darwinia").joinpath("dashboard_ui.html").read_bytes()
        dashboard = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                url = urlsplit(self.path)
                if url.path == "/":
                    self.reply(200, page, "text/html")
                    return
                params = {name: values[0] for name, values in parse_qs(url.query).items()}
                try:
                    data = dashboard.query(url.path, params)
                except KeyError:
                    self.reply(404, b'{"error":"Unknown endpoint"}')
                except ValueError as exc:
                    self.reply(400, json.dumps({"error": str(exc)}).encode())
                else:
                    self.reply(200, json.dumps(data, allow_nan=False).encode())

            def reply(self, status, body, mime="application/json"):
                self.send_response(status)
                self.send_header("Content-Type", mime + "; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("Content-Security-Policy",
                                 "default-src 'self'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; "
                                 "object-src 'none'; base-uri 'none'; frame-ancestors 'none'")
                self.end_headers()
                self.wfile.write(body)

        return ThreadingHTTPServer((host, port), Handler)
