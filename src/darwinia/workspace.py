"""Project-level API shared by coding harnesses and the CLI."""
from pathlib import Path

from .archive import Archive
from .archaeology import Archaeology
from .broker import Broker
from .config import load_config, lock_config, verify_evaluator
from .models import Candidate, ProjectConfig, new_id
from .mycelium import Mycelium
from .selection import Evolution, build_grid, compute_pareto_front, initial_anchor, stagnation_status
from .worktree import WorktreeManager, resolve_root

GENESIS = "island-genesis"
LEGACY = "island-legacy"


def summarize(archive, config, db, island=None, compact=False):
    """Build front and niche projections within a single consistent read."""
    query = "SELECT * FROM islands"
    args = ()
    if island is not None:
        query += " WHERE island=?"
        args = (island,)
    results = {}
    for row in db.execute(query + " ORDER BY island", args):
        name = row["island"]
        candidates = archive.candidates(name, db)
        front = compute_pareto_front(candidates, config.objectives)
        grid = build_grid(candidates, config)
        # A read-only dashboard can be the first opener of an older archive.
        anchor = dict(row).get("stagnation_anchor")
        if anchor is None and front:
            pending = {r[0] for r in db.execute(
                "SELECT generation FROM generations WHERE island=? AND closed=0", (name,)
            )}
            anchor = initial_anchor((c for c in candidates if c.generation not in pending), config)
        summary = {
            **dict(row), "quarantined": bool(row["quarantined"]),
            "math_weight": round(1 - row["directed_weight"], 12),
            **stagnation_status(config, anchor, row["stagnation_count"]),
            "pending_dispatches": [dict(task) for task in db.execute(
                "SELECT generation,agent_id FROM dispatches WHERE island=? AND withdrawn=0 "
                "AND candidate_id IS NULL ORDER BY generation,agent_id", (name,)
            )],
            "count": len(candidates), "valid_full": sum(
                c.valid and c.stage_reached == "full" for c in candidates
            ),
            "niches": len(grid), "pareto_count": len(front),
            "pareto": [{"id": c.id, "metrics": c.metrics} for c in (front[:5] if compact else front)],
        }
        if not compact:
            summary["map_elites"] = [
                {"cell": list(cell), "candidate_id": c.id} for cell, c in grid.items()
            ]
        results[name] = summary
    return results


class Workspace:
    def __init__(self, directory: Path, archive: Archive, config: ProjectConfig):
        self.directory = directory
        self.archive = archive
        self.root = archive.root
        self.config = config
        self.evolution = Evolution(archive, config)
        self.broker = Broker(archive, config, self.evolution.finish)
        self.archaeology = Archaeology(self)
        self._worktree = WorktreeManager(archive)
        self._managed = self._owner(directory)

    @classmethod
    def init(cls, root=".", config: ProjectConfig | None = None):
        directory = Path(root).resolve()
        directory.mkdir(parents=True, exist_ok=True)
        project = directory if config is not None else resolve_root(directory)
        if config is not None:
            import yaml
            with (project / "darwinia.yaml").open("x", encoding="utf-8") as file:
                yaml.safe_dump(config.model_dump(), file, sort_keys=False)
        config = lock_config(project)
        archive = Archive(project)
        with archive.transaction() as db:
            for island in (LEGACY, GENESIS):
                archive.ensure_island(db, island)
            if not db.execute("SELECT 1 FROM events WHERE event_type='initialized'").fetchone():
                archive.emit(db, "initialized", payload={"project_name": config.project_name})
        (project / "candidates").mkdir(exist_ok=True)
        for name, template in {
            "verified_facts.md": "# Verified Facts\n",
            "reinvestigate_queue.md": "# Unverified leads\n",
            "memory.md": "## Verified Facts\n\n## Working Beliefs\n\n## Next Session Handoff\n",
        }.items():
            try:
                with (project / name).open("x", encoding="utf-8") as file:
                    file.write(template)
            except FileExistsError:
                pass
        return cls(directory, archive, config)

    @classmethod
    def open(cls, root=".", *, readonly=False):
        directory = Path(root).resolve()
        project = resolve_root(directory)
        if not (project / ".darwinia/archive.db").is_file() or not (project / ".darwinia/config.lock.json").is_file():
            raise ValueError("No initialized workspace here. Run darwinia init first.")
        config = load_config(project)
        verify_evaluator(project, config)
        return cls(directory, Archive(project, readonly=readonly), config)

    def _owner(self, path):
        if not path.is_relative_to(self.archive.state / "worktrees"):
            return None
        return next((w for w in self._worktree.list() if path.is_relative_to(w["path"])), None)

    def _scope(self, island):
        if self._managed and self._managed["island"] == GENESIS:
            if island not in (GENESIS, None):
                raise ValueError("Genesis is restricted to its own history")
            return GENESIS
        return island

    def _orchestrator_only(self):
        if self._scope(None) == GENESIS:
            raise ValueError("Use the primary workspace for cross-island operations")

    @property
    def worktree(self):
        self._orchestrator_only()
        return self._worktree

    @property
    def mycelium(self):
        self._orchestrator_only()
        return Mycelium(self.archive, self.config, self.broker)

    @property
    def dashboard(self):
        self._orchestrator_only()
        from .dashboard import DashboardServer
        return DashboardServer(self.archive, self.config)

    def status(self, compact=False, island=None):
        island = self._scope(island)
        with self.archive.read() as db:
            islands = summarize(self.archive, self.config, db, island, compact)
        report = {"project_name": self.config.project_name, "primary": self.config.primary.name,
                  "islands": islands}
        if self._scope(None) is None:
            report["broker"] = self.broker.status()
        return report

    def sample(self, island, mode, k=None, seed=None):
        self._scope(island)
        if k is None:
            k = 2 if mode == "crossover" else 1
        parents = self.evolution.draw(island, mode, k, seed)
        return [{"id": c.id, "island": c.island, "metrics": c.metrics,
                 "diagnostics": c.diagnostics, "descriptors": c.descriptors,
                 "path": str(self.archive.blob_path(c.code_sha256))} for c in parents]

    def submit(self, path, island=GENESIS, role="mutator", tier="human", agent_id="local",
               hypothesis="", track="directed", parent_ids=None, mechanism_delta="",
               stage="full", wait=True):
        self._scope(island)
        file = self.directory / path
        owner = self._managed or self._owner(file.resolve())
        if owner and (owner["island"] != island or not file.resolve().is_relative_to(owner["path"])):
            raise ValueError("Candidate must belong to the submitting worktree and island")
        if track == "seed" and (island == GENESIS or parent_ids):
            raise ValueError("Legacy seeds cannot have parents or enter Genesis")
        verify_evaluator(self.root, self.config)
        digest = self.archive.snapshot(file)
        with self.archive.transaction() as db:
            for parent_id in parent_ids or []:
                parent = self.archive.get_candidate(parent_id, db)
                if island == GENESIS and parent.island != GENESIS:
                    raise ValueError("Genesis cannot inherit external parents")
            candidate_id = new_id()
            generation = 0 if track == "seed" else self.evolution.assign(db, island, agent_id, candidate_id)
            candidate = Candidate(
                id=candidate_id, code_sha256=digest, island=island, generation=generation,
                track=track, role=role, tier=tier, agent_id=agent_id,
                worktree_branch=owner["branch"] if owner else None, parent_ids=parent_ids or [],
                hypothesis=hypothesis, mechanism_delta=mechanism_delta,
            )
            self.archive.add_candidate(db, candidate)
            job_id = self.broker.enqueue(db, candidate, stage)
            if owner:
                if not db.execute("UPDATE worktrees SET status='submitted' "
                                  "WHERE task_id=? AND status!='pruned'", (owner["task_id"],)).rowcount:
                    raise ValueError("Worktree has already been pruned")
                self.archive.emit(db, "worktree_submitted", candidate=candidate,
                                  payload={"task_id": owner["task_id"]})
        if wait:
            self.broker.run_worker(until_job_id=job_id)
        job = self.broker.job(job_id)
        record = self.archive.get_candidate(candidate_id)
        return {**record.model_dump(), "job_id": job_id, "status": job["status"]}

    def autopsy(self, island=None, limit=10):
        island = self._scope(island)
        if limit < 1:
            raise ValueError("limit must be positive")
        with self.archive.transaction() as db:
            results = []
            for c in reversed(self.archive.candidates(island, db)):
                if not c.failure_reason and not c.diagnostics.get("bottleneck") and (
                    c.valid or c.stage_reached == "none"
                ):
                    continue
                results.append({"id": c.id, "island": c.island, "agent_id": c.agent_id,
                                "stage": c.stage_reached, "failure_reason": c.failure_reason,
                                "diagnostics": c.diagnostics})
                if len(results) >= limit:
                    break
            self.archive.emit(db, "autopsy_logged", island=island,
                              payload={"ids": [r["id"] for r in results]})
        return results

    def log_event(self, event_type, role, agent_id, payload=None, island=None, tier=None):
        island = self._scope(island)
        payload = dict(payload or {})
        with self.archive.transaction() as db:
            if event_type == "task_dispatched" and "agents" in payload:
                payload["generation"] = self.evolution.dispatch(db, island, payload["agents"])
            event = self.archive.emit(db, event_type, role=role, agent_id=agent_id,
                                      payload=payload, island=island, tier=tier)
            if event_type == "task_withdrawn" or (
                event_type in {"task_failed", "task_cancelled"} and "generation" in payload
            ):
                self.evolution.withdraw(db, island, payload.get("generation"), agent_id,
                                        status=event_type.removeprefix("task_"))
        return event.model_dump()
