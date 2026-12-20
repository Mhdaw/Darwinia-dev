"""Pure selection policies. The workspace owns sampling history and events."""

import json
from bisect import bisect_right
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from decimal import Decimal
from math import inf, isfinite, log, sqrt
from random import Random

from .models import Candidate, ObjectiveSpec, ProjectConfig


def _scores(candidate: Candidate, objectives: Sequence[ObjectiveSpec]) -> tuple:
    """Canonical sort order, with smaller values always better."""
    return tuple(
        candidate.metrics[obj.name] * (1 if obj.direction == "minimize" else -1)
        for obj in objectives
    )


def _ranked(candidates, objectives):
    axes = sorted(objectives, key=lambda obj: not obj.primary)
    rows = [
        (_scores(c, axes), c)
        for c in candidates
        if c.valid and c.stage_reached == "full"
        and all(isfinite(c.metrics.get(obj.name, inf)) for obj in axes)
    ]
    return sorted(rows, key=lambda row: (row[0], row[1].generation, row[1].id))


def compute_pareto_front(
    candidates: Iterable[Candidate], objectives: Sequence[ObjectiveSpec]
) -> list[Candidate]:
    """Return all nondominated candidates, including ties, within each island."""
    frontier = defaultdict(set)
    result = []
    # In lexicographic order a later vector cannot dominate an earlier one.
    for scores, candidate in _ranked(candidates, objectives):
        seen = frontier[candidate.island]
        if scores not in seen and any(
            all(x <= y for x, y in zip(other, scores)) for other in seen
        ):
            continue
        seen.add(scores)
        result.append(candidate)
    return result


def cell_key(candidate: Candidate, config: ProjectConfig) -> tuple:
    """Bin edges belong to the higher cell, with open-ended exterior bins."""
    cell = []
    for axis in config.descriptors:
        value = candidate.descriptors.get(axis.name)
        if axis.kind == "binned":
            if type(value) not in (int, float) or not isfinite(value):
                raise ValueError(f"Expected a finite number for descriptor {axis.name}")
            value = bisect_right(axis.bins, value)
        elif not isinstance(value, (str, int, float, bool)):
            raise ValueError(f"Expected a scalar for descriptor {axis.name}")
        cell.append(value)
    return tuple(cell)


def build_grid(
    candidates: Iterable[Candidate], config: ProjectConfig
) -> dict[tuple, Candidate]:
    """Retain one champion per niche, breaking ties by objectives, age, then ID."""
    grid = {}
    island = None
    for _, candidate in _ranked(candidates, config.objectives):
        if island is not None and candidate.island != island:
            raise ValueError("Build a separate MAP-Elites grid for each island")
        island = candidate.island
        grid.setdefault(cell_key(candidate, config), candidate)
    return grid


def adjust_weight(
    weight: float, stagnation_count: int, improved: bool, config: ProjectConfig
) -> tuple[float, int]:
    """Advance the directed allocation once per completed generation."""
    if improved:
        stagnation_count = 0
        weight += 0.10
    else:
        stagnation_count += 1
        if stagnation_count >= config.stagnation_window:
            weight -= 0.15
    weight = max(config.min_directed_weight, min(config.max_directed_weight, round(weight, 12)))
    return weight, stagnation_count


def _meets_threshold(value: float, anchor: float | None, config: ProjectConfig) -> bool:
    """Compare reported decimal scores inclusively, including at a zero crossing."""
    if anchor is None:
        return True
    base = Decimal(str(anchor))
    gain = Decimal(str(value)) - base
    if config.primary.direction == "minimize":
        gain = -gain
    return gain > 0 and gain * 100 >= abs(base) * Decimal(str(config.min_improvement_pct))


def stagnation_status(config, anchor, count):
    return {
        "stagnation_anchor": anchor, "stagnation_count": count,
        "stagnation_window": config.stagnation_window,
        "min_improvement_pct": config.min_improvement_pct,
        "stagnation_triggered": count >= config.stagnation_window,
    }


def initial_anchor(candidates, config):
    """Seed or upgrade an island from its best previously completed full result."""
    primary = config.primary
    best = min if primary.direction == "minimize" else max
    return best((c.metrics[primary.name] for c in candidates
                 if c.valid and c.stage_reached == "full"), default=None)


def _explore(grid, config, counts, rng, k):
    # UCB1 uses the current elite's normalized primary quality as the niche
    # reward estimate. A new niche always gets a turn before a visited one.
    primary = config.primary
    costs = {key: _scores(c, [primary])[0] for key, c in grid.items()}
    best, worst = min(costs.values()), max(costs.values())
    total = max(1, sum(counts.values()))

    def priority(key):
        n = counts.get(key, 0)
        quality = (worst - costs[key]) / (worst - best) if worst != best else 0
        return (quality + sqrt(2 * log(total) / n) if n else inf, rng.random())

    return [grid[key] for key in sorted(grid, key=priority, reverse=True)[:k]]


def _crossover(local, others, config, rng, k):
    """Anchor a maximally distant pair locally, then use farthest-first sampling."""
    pool = list(local.values())
    for island in sorted(others):
        pool.extend(build_grid(others[island], config).values())
    keys = {c.id: cell_key(c, config) for c in pool}

    def distance(a, b):
        score = 0.0
        for axis, x, y in zip(config.descriptors, keys[a.id], keys[b.id]):
            if axis.kind == "binned":
                score += abs(x - y) / len(axis.bins)
            elif x != y:
                score += 1
        return score, a.island != b.island

    pairs = ((a, b) for a in local.values() for b in pool if a.id != b.id)
    pair = max(pairs, key=lambda ab: (distance(*ab), rng.random()), default=None)
    if pair is None:
        return []
    chosen = list(pair[:k])
    while len(chosen) < min(k, len(pool)):
        remaining = (c for c in pool if c not in chosen)
        chosen.append(max(remaining, key=lambda c: (
            min(distance(c, parent) for parent in chosen), rng.random()
        )))
    return chosen


def sample(
    candidates: Iterable[Candidate], config: ProjectConfig, island: str, mode: str,
    k: int, seed: int | None = None, counts: Mapping[tuple, int] | None = None,
) -> list[Candidate]:
    """Select up to k parents, replayable from identical state and seed."""
    if mode not in {"exploit", "explore", "crossover"}:
        raise ValueError(f"Unknown sampling mode: {mode}")
    if k < 1:
        raise ValueError("k must be positive")
    rng = Random(seed)
    local = []
    others = defaultdict(list)
    for candidate in candidates:
        if candidate.island == island:
            local.append(candidate)
        elif mode == "crossover" and island != "island-genesis":
            others[candidate.island].append(candidate)

    if mode == "exploit":
        front = compute_pareto_front(local, config.objectives)
        primary = config.primary
        return sorted(front, key=lambda c: (_scores(c, [primary]), rng.random()))[:k]
    grid = build_grid(local, config)
    if not grid:
        return []
    if mode == "explore":
        return _explore(grid, config, counts or {}, rng, k)
    return _crossover(grid, others, config, rng, k)


class Evolution:
    """Persist sampling counts and close generations in dispatch order."""

    def __init__(self, archive, config: ProjectConfig):
        self.archive = archive
        self.config = config

    def draw(self, island, mode, k, seed=None):
        with self.archive.transaction() as db:
            counts = {tuple(json.loads(cell)): draws for cell, draws in db.execute(
                "SELECT cell, draws FROM sample_counts WHERE island=?", (island,)
            )}
            scope = None if mode == "crossover" and island != "island-genesis" else island
            chosen = sample(self.archive.candidates(scope, db), self.config, island, mode, k, seed, counts)
            if mode == "explore":
                for parent in chosen:
                    db.execute(
                        "INSERT INTO sample_counts VALUES(?,?,1) ON CONFLICT(island,cell) "
                        "DO UPDATE SET draws=draws+1",
                        (island, json.dumps(cell_key(parent, self.config))),
                    )
            self.archive.emit(db, "parents_sampled", island=island,
                              payload={"mode": mode, "seed": seed, "ids": [c.id for c in chosen]})
            return chosen

    def dispatch(self, db, island, agents):
        """Reserve one slot per coding agent for an explicit multi-task batch."""
        if not island or not isinstance(agents, list) or not agents or not all(
            isinstance(a, str) and a for a in agents
        ) or len(set(agents)) != len(agents):
            raise ValueError("A batch needs an island and a list of distinct agent IDs")
        self.archive.ensure_island(db, island)
        generation = db.execute("SELECT generation+1 FROM islands WHERE island=?", (island,)).fetchone()[0]
        db.execute("UPDATE islands SET generation=? WHERE island=?", (generation, island))
        db.execute("INSERT INTO generations(island,generation,expected) VALUES(?,?,?)",
                   (island, generation, len(agents)))
        db.executemany("INSERT INTO dispatches(island,generation,agent_id) VALUES(?,?,?)",
                       [(island, generation, agent) for agent in agents])
        for agent in agents:
            self.archive.bind_worktree(db, island, agent)
        return generation

    def assign(self, db, island, agent_id, candidate_id):
        row = db.execute(
            "SELECT generation FROM dispatches WHERE island=? AND agent_id=? AND candidate_id IS NULL "
            "AND withdrawn=0 ORDER BY generation LIMIT 1", (island, agent_id)
        ).fetchone()
        generation = row[0] if row else self.dispatch(db, island, [agent_id])
        db.execute("UPDATE dispatches SET candidate_id=? WHERE island=? AND generation=? AND agent_id=?",
                   (candidate_id, island, generation, agent_id))
        return generation

    def withdraw(self, db, island, generation, agent_id, status="withdrawn"):
        """Release one unused reservation in the caller's task_withdrawn transaction."""
        if type(generation) is not int or generation < 1:
            raise ValueError("Withdrawal requires a positive integer generation")
        changed = db.execute(
            "UPDATE dispatches SET withdrawn=1 WHERE island=? AND generation=? AND agent_id=? "
            "AND candidate_id IS NULL AND withdrawn=0",
            (island, generation, agent_id),
        )
        if changed.rowcount != 1:
            raise ValueError("No unsubmitted slot for this island, generation and agent")
        db.execute(
            """UPDATE worktrees SET status=? WHERE status='active' AND task_id=(
               SELECT task_id FROM dispatches WHERE island=? AND generation=? AND agent_id=?)""",
            (status, island, generation, agent_id),
        )
        self._close_ready(db, island)

    def finish(self, db, candidate):
        """Called inside the broker's terminal transaction, including cache hits."""
        if candidate.generation == 0 and candidate.valid and candidate.stage_reached == "full":
            # Warm starts establish a baseline without consuming a generation.
            score = candidate.metrics[self.config.primary.name]
            better = "min" if self.config.primary.direction == "minimize" else "max"
            db.execute(
                f"UPDATE islands SET stagnation_anchor={better}(COALESCE(stagnation_anchor,?),?) "
                "WHERE island=? AND generation=0", (score, score, candidate.island),
            )
        self._close_ready(db, candidate.island)

    def _close_ready(self, db, island):
        """A withdrawal or a terminal job may unblock more than one generation."""
        for generation, expected in db.execute(
            "SELECT generation,expected FROM generations WHERE island=? AND closed=0 ORDER BY generation",
            (island,),
        ).fetchall():
            ready, has_full = db.execute(
                "SELECT COUNT(DISTINCT d.agent_id), MAX(j.target_stage='full') "
                "FROM dispatches d LEFT JOIN jobs j ON d.candidate_id=j.candidate_id "
                "WHERE d.island=? AND d.generation=? "
                "AND (d.withdrawn=1 OR j.status IN ('done','failed','cached'))",
                (island, generation),
            ).fetchone()
            if ready < expected:
                break
            db.execute("UPDATE generations SET closed=1 WHERE island=? AND generation=?", (island, generation))
            if not has_full:  # A fully withdrawn batch or only smoke/proxy requests.
                continue
            rows = [c for c in self.archive.candidates(island, db) if c.generation <= generation]
            previous = {_scores(c, self.config.objectives) for c in rows
                        if c.generation < generation and c.valid and c.stage_reached == "full"}
            front = compute_pareto_front(rows, self.config.objectives)
            gains = [c for c in front if _scores(c, self.config.objectives) not in previous]
            old, stalls, anchor = db.execute(
                "SELECT directed_weight,stagnation_count,stagnation_anchor FROM islands WHERE island=?",
                (island,),
            ).fetchone()
            if anchor is None:
                anchor = initial_anchor((c for c in rows if c.generation < generation), self.config)
            # The front is primary-first. Only a completed generation can
            # advance the anchor. All Pareto gains still get their own events.
            improved = False
            if gains:
                best = front[0].metrics[self.config.primary.name]
                improved = (self.config.min_improvement_pct == 0
                            or _meets_threshold(best, anchor, self.config))
                if improved:
                    anchor = best
            weight, count = adjust_weight(old, stalls, improved, self.config)
            db.execute("UPDATE islands SET directed_weight=?,stagnation_count=?,stagnation_anchor=? "
                       "WHERE island=?", (weight, count, anchor, island))
            for winner in gains:
                self.archive.emit(db, "pareto_improved", candidate=winner, payload={"generation": generation})
            info = {"generation": generation, "directed_weight": weight,
                    **stagnation_status(self.config, anchor, count)}
            if weight != old:
                self.archive.emit(db, "weight_adjusted", island=island, payload={**info, "previous": old})
            self.archive.emit(db, "generation_finished", island=island, payload=info)
