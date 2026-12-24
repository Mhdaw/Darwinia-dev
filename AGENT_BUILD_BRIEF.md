# Darwinia Coding-Agent Build & Verification Brief

## Objective

Implement the **Darwinia** Python SDK + CLI engine inside `Darwinia-dev` strictly according to `BLUEPRINT.md`, place `SKILL.md` verbatim into `skills/darwinia/SKILL.md`, build the real-but-easy **30-city Euclidean TSP** example benchmark (`examples/toy_tsp/`), and implement the **Live Local Telemetry Dashboard** as the final phase. Verify everything end-to-end with `pytest` and a live harness dry run.

## Hard Guardrails

1. **Virtual Environment Mandatory**: Create and activate a local `.venv` (`python3 -m venv .venv && source .venv/bin/activate`) before installing or running anything. Install editable (`pip install -e ".[dev]"`).
2. **SDK-First Architecture**: All business logic lives in `src/darwinia/` (`Workspace`, `Archive`, `Broker`, `Mycelium`, `WorktreeManager`, `DashboardServer`, `selection`, `archaeology`). `src/darwinia/cli.py` MUST remain a thin Typer wrapper calling `Workspace` methods.
3. **Verbatim Skill Placement**: Copy the provided `SKILL.md` verbatim to `skills/darwinia/SKILL.md`. Do **not** paraphrase, shorten, or rewrite it.
4. **Zero Network Calls & Zero Deletion**: No external API/HTTP calls anywhere in the package or tests. Never delete user files or archive blobs; the archive and `telemetry.jsonl` are strictly append-only.
5. **Deterministic Tests**: All selection, sampling, and `toy_tsp` tests must use explicit RNG seeds and pass deterministically.
6. **Clean Dependencies**: Only `pydantic>=2.7,<3.0`, `typer>=0.18,<1.0`, `pyyaml>=6.0.1,<7.0`, `filelock>=3.13,<4.0` in core dependencies, and `pytest>=8.0` in `[project.optional-dependencies].dev`. The live dashboard MUST use Python stdlib `http.server` + a self-contained HTML/CSS/JS file (zero Node/npm).

## Phased Build Plan

### Phase 1: Package Scaffold, Schemas, Archive & Telemetry Log

1. Create `pyproject.toml` (`requires-python = ">=3.11"`, `src` layout, console script `darwinia = "darwinia.cli:app"`).
2. Implement `src/darwinia/models.py` with all Pydantic v2 schemas from `BLUEPRINT.md` (including `TelemetryEvent`, `tier`, `agent_id`, `worktree_branch`).
3. Implement `src/darwinia/config.py` for loading/saving `darwinia.yaml` and computing/verifying `eval.py` SHA-256.
4. Implement `src/darwinia/archive.py`:
   * SQLite schema (`candidates`, `jobs`, `islands`, `worktrees`, `events`, `verified_facts`) in WAL mode (`PRAGMA journal_mode=WAL`).
   * Content-addressed immutable blob store under `.darwinia/blobs/<sha256>/`.
   * Dual-write telemetry logger writing every `TelemetryEvent` to SQLite `events` AND appending one JSON line to `.darwinia/telemetry.jsonl`.
5. Write `tests/test_archive.py` verifying blob immutability, SHA-256 deduplication, SQLite CRUD, and telemetry logging.

### Phase 2: Pareto Front, MAP-Elites & Adaptive Dual-Track Selection

1. Implement `src/darwinia/selection.py`:
   * Per-island non-dominated Pareto front (`compute_pareto_front`) honoring `maximize`/`minimize`.
   * MAP-Elites grid builder for `categorical` and `binned` `DescriptorSpec`.
   * Adaptive `directed_weight` update rule (emitting `weight_adjusted` telemetry events on change).
   * Deterministic `sample(island, mode, k, seed=None)` supporting `exploit`, `explore` (UCB1 over niches), and `crossover`.
2. Write `tests/test_selection.py` verifying mixed-direction Pareto dominance, `island-genesis` age/niche protection vs. `island-legacy`, and adaptive weight shifting/recovery.

### Phase 3: Isolated Git Worktrees & Queued Verification Broker

1. Implement `src/darwinia/worktree.py`:
   * `create`, `list`, `prune` wrapping `git worktree` under `.darwinia/worktrees/<task_id>` on branch `darwinia/<island>/<task_id>`.
   * Shared-root discovery via `git rev-parse --git-common-dir` so `darwinia submit` invoked from inside any worktree automatically writes to the primary repo's `.darwinia/archive.db` and acquires the primary `.darwinia/broker.lock`.
2. Implement `src/darwinia/broker.py`:
   * `eval.py` SHA-256 tamper check before every run (`EvaluatorTamperedError` on mismatch).
   * Content-hash cache hit on `(code_sha256, eval_sha256)`.
   * File-locked (`filelock.FileLock(".darwinia/broker.lock")`) priority queue (`smoke=0`, `proxy=1`, `full=2`).
   * Cascade subprocess runner (`smoke` → `proxy` → `full`) with per-stage hard timeouts, early-kill on failure, and `stage_finished` telemetry events.
3. Write `tests/test_worktree.py` (using a temp Git repo) and `tests/test_broker.py` (cascade early-kill, cache hit, tamper check, 4-thread concurrent submissions).

### Phase 4: Mycelium Sync, Archaeology & Workspace SDK + CLI

1. Implement `src/darwinia/mycelium.py` (`export`, idempotent `merge`, `bridge_candidates`) and `src/darwinia/archaeology.py` (`seed_legacy` + quarantined `island-genesis` init).
2. Implement `src/darwinia/workspace.py` (`Workspace` SDK facade) and `src/darwinia/__init__.py`.
3. Implement `src/darwinia/cli.py` (thin Typer CLI with `--json` output on every command, including `worktree`, `log`, `mycelium`, `archaeology`, and `dashboard`).
4. Write `tests/test_mycelium.py` verifying cross-workspace export/merge idempotency and bridge detection.

### Phase 5: Real-but-Easy Dummy Example Task (`examples/toy_tsp/`) & E2E Test

1. Create `examples/toy_tsp/`:
   * `problem.md`: Solve a fixed-seed 30-city 2D Euclidean Traveling Salesperson Problem minimizing `tour_length` (primary) and `runtime_ms` (secondary). Every candidate must expose `solve(coords: list[tuple[float, float]]) -> list[int]` returning a valid permutation of `0..N-1`.
   * `eval.py`: Fast deterministic cascade evaluator (`smoke`: 8-city instance <0.05s checking permutation validity; `proxy`: 3 fixed 20-city instances; `full`: 10 fixed 30-city instances) printing strict `EvalResult` JSON with `metrics: {tour_length, runtime_ms}`, `descriptors: {paradigm, runtime_bucket}`, and per-instance `diagnostics.sub_scores`.
   * `darwinia.yaml`: 2 objectives (`tour_length` minimize primary, `runtime_ms` minimize) and 1 categorical descriptor (`paradigm`).
   * `seed_legacy.py`: Simple Nearest-Neighbor greedy solver (valid, fast, visibly suboptimal—simulates a warm-start legacy baseline stuck in a greedy local optimum).
2. Write `tests/test_e2e_toy_tsp.py` running the full lifecycle in a temporary Git-initialized copy of `examples/toy_tsp/`:
   * `darwinia init` → `archaeology seed` (`seed_legacy.py` on `island-legacy`) → create 2 isolated worktrees → submit 3 candidates on `island-genesis` (1 invalid smoke-failing permutation, 1 fast randomized heuristic, 1 slower 2-opt/SA solver that beats `seed_legacy.py` on `tour_length`) → verify Pareto front, `autopsy`, `status --compact --json`, `mycelium export/merge`, `bridge`, worktree `prune`, and telemetry event completeness.

### Phase 6 (Final Feature): Live Local Telemetry Dashboard

1. Implement `src/darwinia/dashboard.py` + `src/darwinia/dashboard_ui.html`:
   * Stdlib `ThreadingHTTPServer` reading SQLite in read-only WAL mode so it never blocks active Broker jobs.
   * Endpoints: `GET /` (serves `dashboard_ui.html`), `GET /api/overview`, `GET /api/candidates`, `GET /api/agents`, `GET /api/events?limit=200`, `GET /api/map_elites`.
   * Self-contained, clean dark-mode HTML/CSS/JS UI with 2-second auto-refresh showing:
     * Island overview, adaptive Dual-Track weight bars, stagnation counters, live Broker queue badge, and active worktrees.
     * Interactive SVG/Canvas Pareto scatter plot (`tour_length`/primary vs `runtime_ms`) + best-score-by-generation trajectory color-coded by island.
     * Per-agent / per-role / per-tier performance breakdown (tasks run, valid %, Pareto wins, active worktree, hypotheses, clickable candidate/autopsy drawer).
     * MAP-Elites niche grid, Mycelium bridge alerts, and live filterable telemetry event feed.
2. Write `tests/test_dashboard.py` spinning up the server on an ephemeral port (`port=0`), querying every `/api/*` endpoint + `/` against a populated `toy_tsp` archive, verifying HTTP 200 and schema completeness, and shutting down cleanly.

## Acceptance & Cross-Harness Verification Checklist

Run inside the activated `.venv`:

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
pytest -v
darwinia --help
```

**Optional Cross-Harness Dry Run (Codex / Claude Code Verification)**: After `pytest -v` passes, spin up a temporary copy of `examples/toy_tsp/`, load `skills/darwinia/SKILL.md` into a secondary Codex or Claude Code session, and run 1 real generation (including `worktree create`, `submit`, `status --compact --json`, and opening `darwinia dashboard`) to verify the harness ergonomics end-to-end.

Commit all code, tests, `examples/toy_tsp/`, `BLUEPRINT.md`, `AGENT_BUILD_BRIEF.md`, and verbatim `skills/darwinia/SKILL.md` to `Darwinia-dev`, push, dispatch the Drive snapshot workflow, and report only:

1. `pytest -v` pass/fail summary (count + duration).
2. Any deviations from `BLUEPRINT.md` (expected: none).
3. Confirmation that `skills/darwinia/SKILL.md` matches the verbatim source and `examples/toy_tsp/` + `darwinia dashboard` verified cleanly.