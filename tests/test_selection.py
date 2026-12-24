from itertools import permutations
from uuid import UUID

import pytest

from darwinia.models import Candidate, ProjectConfig
from darwinia.selection import (
    _meets_threshold,
    adjust_weight,
    build_grid,
    cell_key,
    compute_pareto_front,
    sample,
)

genesis_island = "island-genesis"
legacy_island = "island-legacy"


@pytest.fixture
def config():
    return ProjectConfig(
        project_name="selection",
        eval_sha256="b" * 64,
        objectives=[
            {"name": "time", "direction": "minimize", "primary": False},
            {"name": "accuracy", "direction": "maximize", "primary": True},
        ],
        descriptors=[
            {"name": "family", "kind": "categorical"},
            {"name": "cost", "kind": "binned", "bins": [1, 2]},
        ],
        stagnation_window=2,
    )


def candidate(i, accuracy, time, *, island=genesis_island, family="A", cost=0, **overrides):
    data = dict(
        id=str(UUID(int=i, version=4)), code_sha256=f"{i:064x}",
        island=island, generation=i, track="directed", role="mutator",
        tier="mid", agent_id="test", worktree_branch=None, parent_ids=[],
        hypothesis="Try a different representation", mechanism_delta="New encoding",
        stage_reached="full", valid=True, metrics={"time": time, "accuracy": accuracy},
        descriptors={"family": family, "cost": cost}, diagnostics={}, failure_reason=None,
        created_at="2026-01-01T00:00:00Z",
    )
    return Candidate(**(data | overrides))


def test_front_respects_directions_ties_and_stage(config):
    fast = candidate(1, 80, 2)
    accurate = candidate(2, 90, 4)
    tie = candidate(3, 90, 4)
    dominated = candidate(4, 80, 5)
    partial = candidate(5, 100, 1, stage_reached="proxy")
    invalid = candidate(6, 100, 1, valid=False, failure_reason="timeout")
    for order in permutations([fast, accurate, tie, dominated]):
        rows = [partial, *order, invalid]
        assert compute_pareto_front(rows, config.objectives) == [accurate, tie, fast]
        assert sample(rows, config, genesis_island, "exploit", 1, seed=5) == [accurate]


def test_niche_boundaries_and_stable_elites(config):
    rows = [
        candidate(1, 75, 4), candidate(2, 99, 5, cost=1),
        candidate(3, 99, 3, cost=1.5), candidate(4, 70, 5, cost=2),
        candidate(5, 80, 3, family="B"), candidate(6, 100, 2, stage_reached="smoke"),
    ]
    assert build_grid(reversed(rows), config) == {
        ("A", 0): rows[0], ("A", 1): rows[2], ("A", 2): rows[3], ("B", 0): rows[4]
    }
    assert cell_key(candidate(7, 95, 4, cost=9), config) == ("A", 2)
    assert list(build_grid(rows, config.model_copy(update={"descriptors": []}))) == [()]


def test_legacy_age_and_quality_do_not_evict_genesis(config):
    young = candidate(1, 70, 4)
    other = candidate(2, 60, 5, family="B")
    old = candidate(99, 100, 1, island=legacy_island)
    rows = [old, young, other]
    assert compute_pareto_front(rows, config.objectives) == [old, young]
    with pytest.raises(ValueError, match="separate"):
        build_grid(rows, config)
    for mode in ("exploit", "explore", "crossover"):
        parents = sample(rows, config, genesis_island, mode, 2, seed=77)
        assert parents and young in parents and old not in parents
        assert parents == sample(reversed(rows), config, genesis_island, mode, 2, seed=77)
        assert sample([old], config, genesis_island, mode, 2, seed=77) == []


def test_ucb_prioritizes_unseen_then_under_sampled_niches(config):
    rows = [
        candidate(1, 90, 2),
        candidate(2, 75, 3, family="B"),
        candidate(3, 60, 4, family="C"),
    ]
    counts = {("A", 0): 100, ("B", 0): 1}
    assert sample(rows, config, genesis_island, "explore", 3, seed=8, counts=counts) == [
        rows[2], rows[1], rows[0]
    ]
    assert counts == {("A", 0): 100, ("B", 0): 1}


def test_crossover_anchors_in_target_and_maximizes_distance(config):
    anchor = candidate(1, 90, 4, island="island-lab")
    nearby = candidate(2, 95, 3, island="island-lab", cost=1)
    distant = candidate(3, 85, 2, island=legacy_island, family="B", cost=2)
    rows = [nearby, distant, anchor]
    assert sample(rows, config, "island-lab", "crossover", 2, seed=19) == [anchor, distant]
    assert sample(rows, config, "island-lab", "crossover", 4, seed=19) == [
        anchor, distant, nearby
    ]


def test_directed_weight_recovery_and_bounds(config):
    weight, stagnant = 0.70, 0
    history = []
    for gain in [False, False, False, False, False, True, True]:
        weight, stagnant = adjust_weight(weight, stagnant, gain, config)
        history.append((weight, stagnant))
    assert history == [
        (0.70, 1), (0.55, 2), (0.40, 3), (0.25, 4), (0.25, 5), (0.35, 0), (0.45, 0)
    ]
    assert adjust_weight(0.75, 0, True, config) == (0.80, 0)


@pytest.mark.parametrize("anchor,value,expected", [
    (1, 1.005, True), (1, 1.004999, False), (-10, -9.95, True),
    (-10, -9.98, False), (-10, -10.1, False), (0, 0, False),
    (0, -.01, False), (0, .01, True), (None, -10, True),
])
def test_threshold_inclusive_and_directional(config, anchor, value, expected):
    config.min_improvement_pct = .5
    assert _meets_threshold(value, anchor, config) is expected
    config.primary.direction = "minimize"
    assert _meets_threshold(-value, None if anchor is None else -anchor, config) is expected


@pytest.mark.parametrize("threshold", [-1, float("inf"), float("nan")])
def test_threshold_must_be_finite_and_nonnegative(config, threshold):
    with pytest.raises(ValueError, match="min_improvement_pct"):
        ProjectConfig(**{**config.model_dump(), "min_improvement_pct": threshold})


def test_sampling_rejects_bad_requests(config):
    with pytest.raises(ValueError, match="mode"):
        sample([], config, genesis_island, "random", 1, seed=3)
    with pytest.raises(ValueError, match="positive"):
        sample([], config, genesis_island, "exploit", 0, seed=3)


def test_persistent_session_and_batch_order(config, tmp_path):
    from darwinia.archive import Archive
    from darwinia.selection import Evolution

    archive = Archive(tmp_path)
    evolution = Evolution(archive, config)
    with archive.transaction() as db:
        evolution.dispatch(db, genesis_island, ["a", "b"])
        for i, agent in enumerate(("a", "b", "c"), 1):
            c = candidate(i, 100 - i, i, family=agent)
            generation = evolution.assign(db, genesis_island, agent, c.id)
            assert generation == (1 if i < 3 else 2)
            archive.add_candidate(db, c.model_copy(update={"generation": generation}))
            db.execute("INSERT INTO jobs(job_id,candidate_id,target_stage,status) VALUES(?,?,'full','queued')",
                       (agent, c.id))
    for i, agent in [(3, "c"), (2, "b"), (1, "a")]:
        with archive.transaction() as db:
            db.execute("UPDATE jobs SET status='done' WHERE job_id=?", (agent,))
            evolution.finish(db, archive.candidates(genesis_island, db)[i-1])
        if i > 1:
            assert not archive.events(event_type="generation_finished")
    assert len(archive.events(event_type="weight_adjusted")) == 1
    assert [e["payload"]["stagnation_count"] for e in archive.events(event_type="generation_finished")] == [0, 1]
    first = evolution.draw(genesis_island, "explore", 1, seed=18)
    second = Evolution(Archive(tmp_path), config).draw(genesis_island, "explore", 1, seed=18)
    assert first != second


@pytest.mark.parametrize("threshold,count", [(0.0, 0), (0.5, 1)])
def test_secondary_pareto_gain_is_archived_independently(config, tmp_path, threshold, count):
    from darwinia.archive import Archive
    from darwinia.selection import Evolution

    config.min_improvement_pct = threshold
    archive = Archive(tmp_path)
    evolution = Evolution(archive, config)
    with archive.transaction() as db:
        for c in (candidate(1, 80, 2), candidate(2, 80, 1)):
            evolution.assign(db, genesis_island, c.agent_id, c.id)
            archive.add_candidate(db, c)
            db.execute("INSERT INTO jobs(job_id,candidate_id,target_stage,status) VALUES(?,?,'full','done')",
                       (c.id, c.id))
            evolution.finish(db, c)
        assert tuple(db.execute("SELECT stagnation_anchor,stagnation_count FROM islands").fetchone()) == (80, count)
    assert len(archive.events(event_type="pareto_improved")) == 2


def test_withdrawal_unblocks_later_generations_in_order(config, tmp_path):
    from darwinia.archive import Archive
    from darwinia.selection import Evolution

    archive = Archive(tmp_path)
    evolution = Evolution(archive, config)
    with archive.transaction() as db:
        evolution.dispatch(db, genesis_island, ["ready", "absent"])
        for i, agent in enumerate(("ready", "later"), 1):
            c = candidate(i, 100 - i, i, agent_id=agent)
            assert evolution.assign(db, genesis_island, agent, c.id) == i
            archive.add_candidate(db, c)
            db.execute("INSERT INTO jobs(job_id,candidate_id,target_stage,status) VALUES(?,?,'full','done')",
                       (agent, c.id))
            evolution.finish(db, c)
        with pytest.raises(ValueError, match="unsubmitted"):
            evolution.withdraw(db, genesis_island, 1, "ready")
        assert db.execute("SELECT SUM(closed) FROM generations").fetchone()[0] == 0
        evolution.withdraw(db, genesis_island, 1, "absent")
        with pytest.raises(ValueError, match="unsubmitted"):
            evolution.withdraw(db, genesis_island, 1, "absent")
        assert db.execute("SELECT SUM(closed) FROM generations").fetchone()[0] == 2

    events = archive.events(event_type="generation_finished")
    assert [e["payload"]["generation"] for e in events] == [1, 2]
    assert [e["payload"]["stagnation_count"] for e in events] == [0, 1]


def test_withdrawn_batch_is_neutral_and_slots_cannot_be_reused(config, tmp_path):
    from darwinia.archive import Archive
    from darwinia.selection import Evolution

    archive = Archive(tmp_path)
    evolution = Evolution(archive, config)
    with archive.transaction() as db:
        evolution.dispatch(db, genesis_island, ["a", "b"])
        evolution.dispatch(db, legacy_island, ["a"])
        evolution.withdraw(db, genesis_island, 1, "a")
        c = candidate(2, 80, 5, agent_id="a")
        assert evolution.assign(db, genesis_island, "a", c.id) == 2
        archive.add_candidate(db, c)
        db.execute("INSERT INTO jobs(job_id,candidate_id,target_stage,status) VALUES('a',?,'full','queued')",
                   (c.id,))
        evolution.withdraw(db, genesis_island, 1, "b")
        with pytest.raises(ValueError, match="unsubmitted"):
            evolution.withdraw(db, genesis_island, 2, "a")
        assert [tuple(row) for row in db.execute(
            "SELECT island,generation,closed FROM generations ORDER BY island,generation"
        )] == [(genesis_island, 1, 1), (genesis_island, 2, 0), (legacy_island, 1, 0)]
        assert tuple(db.execute(
            "SELECT directed_weight,stagnation_count FROM islands WHERE island=?", (genesis_island,)
        ).fetchone()) == (0.70, 0)
    assert not archive.events(event_type="weight_adjusted")


def test_parents_never_repeat_the_same_code(config):
    same = {"code_sha256": "a" * 64}
    rows = [candidate(1, 90, 2, **same), candidate(2, 90, 2, family="B", **same), candidate(3, 80, 1, family="C")]
    for mode in ("exploit", "explore", "crossover"):
        parents = sample(rows, config, genesis_island, mode, 3, seed=1)
        assert sorted(c.code_sha256 for c in parents) == [f"{3:064x}", "a" * 64]
    assert sample(rows[:2], config, genesis_island, "crossover", 2, seed=1) == []


def test_equal_niches_share_their_sampling_history(config, tmp_path):
    from darwinia.archive import Archive
    from darwinia.selection import Evolution

    archive = Archive(tmp_path)
    evolution = Evolution(archive, config)
    with archive.transaction() as db:
        archive.add_candidate(db, candidate(1, 90, 2, family=1.0))
        archive.add_candidate(db, candidate(2, 90, 2, family="B"))
        # Earlier elites of the first niche reported the same value as a whole number.
        for cell, draws in (("[1,0]", 50), ("[1.0,0]", 1), ('["B",0]', 10)):
            db.execute("INSERT INTO sample_counts VALUES(?,?,?)", (genesis_island, cell, draws))
    assert [c.descriptors["family"] for c in evolution.draw(genesis_island, "explore", 1, seed=1)] == ["B"]
