# Darwinia implementation plan

**First milestone.** Initialize a temporary project, archive the same candidate twice, and reopen it from another process. Both submissions must retain their own provenance, share one immutable snapshot, and have matching events in SQLite and JSONL. Every later phase depends on that evidence surviving across sessions.

All six phases are implemented. The original repository contained the license, a Drive snapshot workflow, and three design documents. This plan follows the [architecture blueprint](BLUEPRINT.md), the [build and verification brief](AGENT_BUILD_BRIEF.md), and the [orchestrator protocol](skills/darwinia/SKILL.md).

## Architecture and ownership

The main agent chooses hypotheses, assigns roles and tiers, audits promising results, and maintains the session handoff. Candidates run their own inner optimizers. The local Python SDK owns persistent state, selection, evaluation, and synchronization. The Typer CLI translates arguments into `Workspace` calls and formats the results. The dashboard reads the same state through read-only queries.

Build the archive first. Selection and verification can then be tested independently against it. Integrate both through `Workspace`, prove the complete lifecycle on the TSP example, and build the dashboard last.

## 1. Establish the package and durable archive

- [x] Create and activate a Python 3.11+ `.venv` before installing or running project code. Add `pyproject.toml`, the `src/darwinia/` layout, the `darwinia.cli:app` entry point, a README, and ignore local runtime files. Use the exact dependency bounds in blueprint §3 and install with `pip install -e ".[dev]"`.
- [x] Preserve the provided documents. Use the requested `BLUEPRINT.md` and `AGENT_BUILD_BRIEF.md` names for delivery, accounting for case-insensitive filesystems, and update the links above when naming changes land. Maintain a single orchestrator protocol in `skills/darwinia/SKILL.md`.
- [x] Implement strict Pydantic v2 models and YAML loading in `models.py` and `config.py`. Validate exactly one primary objective, descriptor bins, weights, timeouts, evaluator results, candidate lineage, and agent metadata. Lock the evaluator hash once at initialization. Reopening or repeating initialization must reject a changed evaluator.
- [x] Implement `archive.py` with SQLite WAL and the six specified tables for candidates, jobs, islands, worktrees, events, and verified facts. Snapshot files and directories under `.darwinia/blobs/<sha256>/` using stable relative paths and contents. Keep snapshots, submitted evidence, and events append-only. Record each change to operational state as an event.
- [x] Commit events with their state changes, then serialize JSONL appends. Reconcile missing event IDs after interruption without rewriting earlier lines.

**Exit test.** `tests/test_archive.py` proves the first milestone, rejects invalid configuration, detects evaluator changes, and recovers a missing JSONL append without duplicates. Editing the original candidate must leave its archived bytes unchanged.

## 2. Implement selection and generation accounting

- [x] In `selection.py`, implement mixed-direction Pareto dominance and categorical or binned MAP-Elites cells per island. Keep Genesis generations, niches, and elites independent of older Legacy results.
- [x] Implement seeded `exploit`, UCB1 `explore`, and maximum-descriptor-distance `crossover`. Persist niche sampling history. Define deterministic tie breaks and handle empty islands.
- [x] Start directed weight at 0.70. On a qualifying gain, reset stagnation and add 0.10. A positive `min_improvement_pct` measures cumulative primary improvement against the island's anchor. Once stagnation reaches the configured window, subtract 0.15 per stagnant generation. Clamp to the configured limits and emit `weight_adjusted` only on a change.

**Exit test.** `tests/test_selection.py` covers ties, mixed directions, bin boundaries, Genesis protection, replay from identical state and seed, and stagnation through recovery. Reordering parallel completions must leave the same frontier and weight.

## 3. Isolate worktrees and serialize verification

- [x] Implement `WorktreeManager.create/list/prune` in `worktree.py`. Use `darwinia/<island>/<task_id>` branches under `.darwinia/worktrees/<task_id>`. Resolve the candidate path in the submitting checkout and the shared archive, evaluator, and broker lock through `git rev-parse --git-common-dir`.
- [x] Record owners and lifecycle events. Prune managed worktrees through Git. Preserve branches by default and require `--force` for dirty or unsubmitted checkouts. Keep path, branch and merge checks for forced pruning. Limit `prune-stale --force` to terminal tasks.
- [x] In `broker.py`, enqueue jobs durably, prioritize smoke, proxy, then full requests, and keep FIFO order within each priority. Use the shared `FileLock` to claim work and serialize evaluator runs. Allow other clients to enqueue and inspect status while a run is active.
- [x] Verify the locked evaluator before cache lookup and each subprocess. Raise `EvaluatorTamperedError` on mismatch. Keep the evaluator hash and per-stage results in the archive so cache coverage survives restarts. Recheck the code and evaluator hash pair under the lock so concurrent duplicates reuse results while retaining distinct submission records.
- [x] Evaluate the snapshot through smoke → proxy → full up to the requested stage. Require one strict `EvalResult` on stdout. Stop on invalid output, failure, or timeout. Record diagnostics, job transitions, and one `stage_finished` event per attempted stage.

**Exit test.** `tests/test_worktree.py` and `tests/test_broker.py` exercise a temporary Git repository, two checkouts, four concurrent submitters, a duplicate, priority order, timeout, malformed output, early failure, tampering on a cache hit, and safe pruning. Assert that evaluator runs never overlap and a smoke result cannot satisfy a full request.

## 4. Integrate the SDK, CLI, and cross-island workflows

- [x] Implement `archaeology.py` to evaluate generation-zero Legacy seeds through the broker and initialize quarantined Genesis. Share verified facts with evidence references. Keep unverified leads in `reinvestigate_queue.md`.
- [x] Implement Mycelium exports of elites, ancestry, blobs, and facts to `.tar.gz`. Validate contents before import, merge by UUID, preserve origin across island remapping, support local reverification, and report bridges on objective or diagnostic sub-case gains.
- [x] Expose `Workspace.init/open/status/sample/submit/autopsy/log_event`, worktree, broker, archaeology, and Mycelium services through `workspace.py` and the public package. Add dashboard serving in phase 6.
- [x] Cover every command in blueprint §10 with `--json`. Exercise the protocol's literal submission flags, including `--track`, `--delta`, zero or repeated `--parent` arguments, and `--no-wait` followed by `broker run`. Keep compact status and autopsy useful without raw logs.

**Exit test.** `tests/test_mycelium.py` and SDK/CLI integration tests merge a bundle twice into a second workspace without duplicating candidates or facts, preserve parent links, identify a bridge, and verify equivalent JSON and SDK results. Test Genesis access after import as well as before it.

## 5. Prove the lifecycle on the 30-city TSP

- [x] Build `examples/toy_tsp/` with `problem.md`, `darwinia.yaml`, `eval.py`, and a nearest-neighbor `seed_legacy.py`. Require `solve(coords)` to return a permutation. Minimize closed-tour length first and runtime in milliseconds second. Emit `paradigm`, `runtime_bucket`, and per-instance sub-scores. Only `paradigm` indexes the example grid.
- [x] Use explicit seeds for one 8-city smoke instance targeting under 50 ms, three 20-city proxy instances, and ten 30-city full instances. Measure solver runtime separately from process startup.
- [x] In a temporary Git copy, initialize, seed Legacy, and create two isolated worktrees. Submit an invalid permutation, a seeded randomized heuristic, and a 2-opt or annealing solver to Genesis. Exercise `status --compact --json`, autopsy, export, merge, and bridge detection. Commit test candidates on their temporary branches so Git can prune the clean worktrees without forcing removal.

**Exit test.** `tests/test_e2e_toy_tsp.py` proves that the invalid candidate stops at smoke, the improved solver beats the Legacy baseline on full tour length, and the reported front agrees with the measured objectives. Check the event sequence in both stores and reopen the archive after pruning. Use controlled timing for exact tie and dominance fixtures so machine load cannot decide test outcomes.

## 6. Deliver the live local dashboard

- [x] Serve the packaged `dashboard_ui.html` from `DashboardServer` in `dashboard.py` using stdlib `ThreadingHTTPServer`, defaulting to `127.0.0.1:8765`. Use short read-only WAL queries and two-second polling. Keep all assets local. Package code and tests make no external requests.
- [x] Implement `/`, `/api/overview`, `/api/candidates`, `/api/agents`, `/api/events?limit=200`, and `/api/map_elites`. Show island weights and stagnation, queue and worktrees, interactive Pareto and generation plots, agent/role/tier statistics, candidate and autopsy details, niches, bridges, and filterable events.

**Exit test.** `tests/test_dashboard.py` starts the server on loopback port 0 against the populated TSP archive, checks HTTP 200 and response schemas for every route, observes new events while the broker writes, and shuts down cleanly. Manually check the chart, filters, and detail drawer during the dry run.

## Implementation choices

| Decision | Implemented behavior | Why it matters |
| --- | --- | --- |
| Generation boundary | Group dispatched tasks by island and generation using the dispatch log. Keep an agent's further submissions in its open batch. Update weights once when all declared tasks finish. Treat an unbatched submission as a single-task generation. | A batch of five concurrent tasks must not consume five generations of stagnation. |
| Ranking eligibility | Use valid full results under the current evaluator for the primary front and grid. Retain partial results for diagnostics. A duplicate score vector alone gives no Pareto gain. | Smoke, proxy, and full use different instances. |
| Genesis visibility | Use a clean base or restricted checkout that excludes Legacy solutions. Filter Genesis status, samples, autopsies, and parent ancestry. Keep Legacy–Genesis bridge details with the orchestrator and route mixed descendants to a nonquarantined island. | A normal checkout of the example would expose the Legacy solver even if sampling were filtered. |
| Skill loading | Validate the YAML header and dispatch instructions in the canonical skill. | A single copy keeps the instructions and metadata in sync. |

## Release verification

1. In the activated environment, run `pytest -v` (including `tests/test_skill.py`) and `darwinia --help`. Record test counts, duration, and any blueprint deviations.
2. Run one live local generation in a fresh TSP copy. Check worktree creation, submission, compact JSON status, the dashboard, and cleanup. The secondary-harness check is optional. For normal sessions, document the protocol's two to three generations, scoped briefs, elite audit, and handoff separating verified facts from working beliefs.
3. Review the eventual commit for package metadata, source, documentation, tests, the example, and the canonical skill. Exclude local runtime state. The [Drive snapshot workflow](.github/workflows/drive-snapshot.yml) currently uses only `workflow_dispatch`. A push alone will not create or confirm a backup. Track snapshot dispatch and verification separately from the code release.
