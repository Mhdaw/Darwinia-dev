"""Loopback telemetry server. Every request reads a short, consistent WAL snapshot."""
import json
import sys
from collections import defaultdict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.resources import files
from statistics import fmean
from urllib.parse import parse_qs, urlsplit

from .archive import Archive, columns
from .broker import queue_status
from .mycelium import bridge_candidates
from .selection import build_grid, compute_pareto_front
from .workspace import summarize

_routes = {"/api/overview", "/api/latest", "/api/events", "/api/candidates", "/api/agents", "/api/map_elites"}
_listed_bridges = 50  # Per pair of islands. A large archive can have tens of thousands.


class _Server(ThreadingHTTPServer):
    request_queue_size = 64  # Every open page sends several requests at once.

    def handle_error(self, request, client_address):
        if not isinstance(sys.exception(), ConnectionError):  # A page may close during a reply.
            super().handle_error(request, client_address)


class DashboardServer:
    def __init__(self, archive, config):
        self.archive = Archive(archive.root, readonly=True)
        self.config = config

    def _agents(self, candidates, front, worktrees, dispatches, reserved):
        groups = defaultdict(list)
        counts = defaultdict(int)
        for c in candidates:
            groups[c.agent_id, c.role, c.tier].append(c)
        for agent, role, tier, payload in dispatches:
            # A batch log belongs to the dispatcher. Its open slots are listed as reserved.
            if agent and not json.loads(payload).get("agents"):
                key = next((k for k in groups if k[:2] == (agent, role) and tier in (None, k[2])),
                           (agent, role, tier))
                counts[key] += 1
                groups[key]
        active = {w["agent_id"] or w["task_id"]: w["task_id"] for w in worktrees
                  if w["status"] in {"active", "submitted"}}
        for agent in (*reserved, *active):
            if not any(key[0] == agent for key in groups):
                groups[agent, "pending", None]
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
        if route not in _routes:
            raise KeyError(route)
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
            if route == "/api/latest":
                newest = db.execute("SELECT event_id FROM events ORDER BY rowid DESC LIMIT 1").fetchone()
                return {"event_id": newest and newest[0], "broker": queue_status(self.archive, db)}
            worktrees = [dict(row) for row in db.execute(
                "SELECT * FROM worktrees WHERE status!='pruned' ORDER BY created_at"
            ) if not island or row["island"] == island]
            if route == "/api/overview":
                return {
                    "project_name": self.config.project_name,
                    "objectives": [o.model_dump() for o in self.config.objectives],
                    "descriptors": [d.model_dump() for d in self.config.descriptors],
                    "broker": queue_status(self.archive, db), "worktrees": worktrees,
                    "islands": summarize(self.archive, self.config, db, island),
                    "event_filters": {field: [row[0] for row in db.execute(
                        f"SELECT DISTINCT {field} FROM events WHERE {field} IS NOT NULL"
                    )] for field in ("agent_id", "role", "event_type")},
                }
            rows = self.archive.candidates(island, db)
            if route == "/api/agents":
                dispatches = db.execute(
                    "SELECT agent_id,role,tier,payload FROM events WHERE event_type='task_dispatched' "
                    "AND (? IS NULL OR island=?)", (island, island)).fetchall()
                reserved = [row[0] for row in db.execute(
                    "SELECT agent_id FROM dispatches WHERE candidate_id IS NULL AND (? IS NULL OR island=?)"
                    + (" AND withdrawn=0" if "withdrawn" in columns(db, "dispatches") else ""),
                    (island, island))]
        # Compute cross-island comparisons after releasing the read transaction.
        if route == "/api/map_elites":
            groups = defaultdict(list)
            for c in rows:
                groups[c.island].append(c)
            cells = [
                {"island": name, "cell": list(key), "candidate_id": c.id, "metrics": c.metrics}
                for name, group in groups.items() for key, c in build_grid(group, self.config).items()
            ]
            listed, total = [], 0
            for a in groups:
                for b in groups:
                    pairs = bridge_candidates(rows, a, b, self.config.objectives)
                    listed.extend(pairs[:_listed_bridges])
                    total += len(pairs)
            return {"cells": cells, "bridges": listed, "bridge_count": total}
        front = {c.id for c in compute_pareto_front(rows, self.config.objectives)}
        if route == "/api/agents":
            return self._agents(rows, front, worktrees, dispatches, reserved)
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
                bound = self.server.server_address[0]
                name = self.headers.get("Host", bound).rsplit(":", 1)[0].lower()
                try:
                    url = urlsplit(self.path)
                    if bound.startswith("127.") and name not in {"localhost", bound, host.lower()}:
                        # Another website can point its own domain at this computer to read the replies.
                        self.reply(403, {"error": "Open the dashboard by its local address"})
                    elif url.path == "/":
                        self.reply(200, page)
                    elif url.path not in _routes:
                        self.reply(404, {"error": "Unknown endpoint"})
                    else:
                        params = {name: values[0] for name, values in parse_qs(url.query).items()}
                        self.reply(200, dashboard.query(url.path, params))
                except ConnectionError:
                    raise
                except ValueError as exc:
                    self.reply(400, {"error": str(exc)})
                except Exception as exc:  # Without a reply, the page could not say what is wrong.
                    self.reply(500, {"error": f"{type(exc).__name__}: {exc}"})

            def reply(self, status, data):
                html = isinstance(data, bytes)
                body = data if html else json.dumps(data, allow_nan=False).encode()
                self.send_response(status)
                self.send_header("Content-Type", f"{'text/html' if html else 'application/json'}; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("Content-Security-Policy",
                                 "default-src 'self'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; "
                                 "object-src 'none'; base-uri 'none'; frame-ancestors 'none'")
                self.end_headers()
                self.wfile.write(body)

        return _Server((host, port), Handler)
