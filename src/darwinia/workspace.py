"""Project-level API shared by coding harnesses and the CLI."""
from pathlib import Path

from .archive import Archive, columns
from .archaeology import Archaeology
from .broker import Broker, stages
from .config import check_inputs, load_config, lock_config, verify_evaluator
from .models import Candidate, ProjectConfig, new_id
from .mycelium import Mycelium
from .selection import (
    Evolution, build_grid, compute_pareto_front, distinct, initial_anchor, open_batches, stagnation_status
)
from .worktree import WorktreeManager, primary_checkout, resolve_root

genesis_island = "island-genesis"
legacy_island = "island-legacy"


def summarize(archive, config, db, island=None, compact=False):
    """Build front and niche projections within a single consistent read."""
    query = "SELECT * FROM islands"
    args = ()
    # A read-only dashboard can be the first opener of an older archive.
    unsubmitted = "candidate_id IS NULL" + (
        " AND withdrawn=0" if "withdrawn" in columns(db, "dispatches") else "")
    if island is not None:
        query += " WHERE island=?"
        args = (island,)
    results = {}
    for row in db.execute(query + " ORDER BY island", args):
        name = row["island"]
        candidates = archive.candidates(name, db)
        front = compute_pareto_front(candidates, config.objectives)
        grid = build_grid(candidates, config)
        anchor = dict(row).get("stagnation_anchor")
        if anchor is None and front:
            waiting = open_batches(db, name)
            anchor = initial_anchor((c for c in candidates if c.id not in waiting), config)
        if compact:  # Replays of one result must not hide the other trade-offs.
            shown = distinct(front, lambda c: tuple(c.metrics[o.name] for o in config.objectives))[:5]
        else:
            shown = front
        summary = {
            **dict(row), "quarantined": bool(row["quarantined"]),
            "math_weight": round(1 - row["directed_weight"], 12),
            **stagnation_status(config, anchor, row["stagnation_count"]),
            "pending_dispatches": [dict(task) for task in db.execute(
                "SELECT generation,agent_id FROM dispatches WHERE island=? AND "
                + unsubmitted + " ORDER BY generation,agent_id", (name,)
            )],
            "count": len(candidates), "valid_full": sum(
                c.valid and c.stage_reached == "full" for c in candidates
            ),
            "niches": len(grid), "pareto_count": len(front),
            "pareto": [{"id": c.id, "metrics": c.metrics} for c in shown],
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
        primary = primary_checkout(directory)[0]
        if primary != directory and (config is not None or not (project / ".darwinia/archive.db").is_file()):
            # All checkouts share one workspace, whose files can differ from the ones here.
            raise ValueError(f"This is a linked Git checkout. Run darwinia init in {primary}")
        if config is not None:
            import yaml
            check_inputs(project, config)
            with (project / "darwinia.yaml").open("x", encoding="utf-8") as file:
                yaml.safe_dump(config.model_dump(), file, sort_keys=False)
        config = lock_config(project)
        archive = Archive(project, directed_weight=config.initial_directed_weight)
        with archive.transaction() as db:
            for island in (legacy_island, genesis_island):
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
        archive = Archive(project, readonly=readonly, directed_weight=config.initial_directed_weight)
        return cls(directory, archive, config)

    def _owner(self, path):
        """Find the managed checkout that contains a path."""
        checkouts = self.archive.state / "worktrees"
        if checkouts not in path.parents:
            return None
        task = path.relative_to(checkouts).parts[0]
        owner = next((w for w in self._worktree.list() if w["task_id"] == task), None)
        if owner is None:  # Its island is unknown, so Genesis rules could not be applied.
            raise ValueError(f"Checkout {task!r} is not registered here. Run from the project root.")
        return owner

    def _scope(self, island):
        if self._managed and self._managed["island"] == genesis_island:
            if island not in (genesis_island, None):
                raise ValueError("Genesis is restricted to its own history")
            return genesis_island
        return island

    def _orchestrator_only(self):
        if self._scope(None) == genesis_island:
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

    def submit(self, path, island=genesis_island, role="mutator", tier="human", agent_id="local",
               hypothesis="", track="directed", parent_ids=None, mechanism_delta="",
               stage="full", wait=True):
        self._scope(island)
        file = self.directory / path
        owner = self._managed or self._owner(file.resolve())
        if owner and (owner["island"] != island or not file.resolve().is_relative_to(owner["path"])):
            raise ValueError("Candidate must belong to the submitting worktree and island")
        if track == "seed" and (island == genesis_island or parent_ids):
            raise ValueError("Legacy seeds cannot have parents or enter Genesis")
        if stage not in stages:
            raise ValueError(f"Unknown stage {stage!r}. Use smoke, proxy or full.")
        verify_evaluator(self.root, self.config)
        digest = self.archive.snapshot(file)
        with self.archive.transaction() as db:
            parents = [self.archive.get_candidate(parent_id, db) for parent_id in parent_ids or []]
            if island == genesis_island and any(parent.island != genesis_island for parent in parents):
                raise ValueError("Genesis cannot inherit external parents")
            if island == genesis_island and db.execute(
                "SELECT 1 FROM candidates WHERE code_sha256=? AND island!=?", (digest, genesis_island)
            ).fetchone():
                raise ValueError("Genesis cannot receive code that is archived on another island")
            candidate_id = new_id()
            generation = 0 if track == "seed" else self.evolution.assign(
                db, island, agent_id, candidate_id, owner["task_id"] if owner else None, stage)
            candidate = Candidate(
                id=candidate_id, code_sha256=digest, island=island, generation=generation,
                track=track, role=role, tier=tier, agent_id=agent_id,
                worktree_branch=owner["branch"] if owner else None, parent_ids=[p.id for p in parents],
                hypothesis=hypothesis, mechanism_delta=mechanism_delta,
            )
            self.archive.add_candidate(db, candidate)
            job_id = self.broker.enqueue(db, candidate, stage)
            if owner:
                if not db.execute("UPDATE worktrees SET status='submitted' "
                                  "WHERE task_id=? AND status NOT IN ('pruning','pruned')",
                                  (owner["task_id"],)).rowcount:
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
                                "diagnostics": c.diagnostics,
                                "path": str(self.archive.blob_path(c.code_sha256))})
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
                                        event_type.removeprefix("task_"), payload.get("task_id"))
        return event.model_dump()
