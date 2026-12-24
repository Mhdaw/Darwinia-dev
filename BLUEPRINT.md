# Darwinia Architecture Blueprint

**Darwinia** is a harness-agnostic, evolutionary algorithmic discovery framework designed to run on existing AI agent subscriptions (Claude Code, Google Antigravity, Gemini CLI, Codex CLI) without requiring external LLM API keys or static prompt loops.

It pairs a **smart, stateless Main Agent** (guided by a portable `SKILL.md` protocol) with a **deterministic local engine** (Python SDK + CLI) that enforces evolutionary diversity, Pareto multi-objective selection, isolated Git worktrees, queued uncontended verification, cross-island synchronization via **Mycelium**, full telemetry logging, and a live local **Dashboard**.

## 1. Core Architectural Invariants

1. **Dumb State, Smart Agent**: The Main Agent never tracks populations, lineages, hashes, or raw logs in chat. A local SQLite + content-addressed archive owns all state; the agent consumes ultra-dense summaries and dispatches typed subagents.
2. **Dual-Track Adaptive Evolution**: Search budget is dynamically split between a **Directed Track** (Main Agent hypothesis-driven exploration/exploitation) and a **Mathematical Track** (ego-free MAP-Elites / Pareto / UCB sampling). Both tracks write into one shared archive.
3. **Bilevel (Memetic) Evolution**: Agents evolve *macro-level* algorithmic structure, representations, and solver paradigms; fast classical optimizers (local search, SA, Optuna, compiled kernels) run *inside* candidates to tune parameters before scoring.
4. **Worktree Isolation & Ops Offloading**: Concurrent coding subagents work inside isolated Git worktrees/branches provisioned by `mid`-tier **Maintenance/Ops** subagents, while all worktrees share the single root `.darwinia/archive.db` and `.darwinia/broker.lock`. Zero file or Git index collisions.
5. **Immutable Cascade Verification**: `eval.py` is read-only and SHA-256 verified before every run. All evaluations pass through a centralized, lock-queued **Verification Broker** (`smoke` → `proxy` → `full`) to prevent hardware contention, OOMs, and noisy timings.
6. **Warm-Start Quarantine**: Existing projects separate **Domain Physics** (`verified_facts.md`, shared globally) from **Domain Solutions** (seeded into `island-legacy`, strictly hidden from clean-slate `island-genesis` with age/niche protection).
7. **Mycelium Mesh**: Teammates and different model families run independent Git-backed islands and periodically sync elites, lineages, and verified facts via conflict-free Mycelium bundles.
8. **Full Telemetry & Live Observability**: Every dispatch, worktree action, broker state transition, evaluation, and Pareto shift is logged to SQLite + JSONL and visualized in a zero-build live local web dashboard (`darwinia dashboard`).
9. **SDK-First, CLI-Wrapped**: Every operation lives in the `darwinia` Python SDK (`import darwinia`); the `darwinia` CLI is a thin Typer wrapper over the SDK.

## 2. Repository & Package Layout

```text
Darwinia-dev/
├── pyproject.toml
├── README.md
├── BLUEPRINT.md
├── AGENT_BUILD_BRIEF.md
├── skills/
│   └── darwinia/
│       └── SKILL.md                  # Verbatim harness-agnostic orchestrator skill
├── src/
│   └── darwinia/
│       ├── __init__.py               # Public SDK exports (Workspace, Archive, Broker, Mycelium)
│       ├── models.py                 # Pydantic v2 schemas & enums
│       ├── config.py                 # Project & island config loader (darwinia.yaml)
│       ├── archive.py                # SQLite DAG + content-addressed blob store + telemetry log
│       ├── selection.py              # Pareto front, MAP-Elites grid, adaptive Dual-Track sampler
│       ├── worktree.py               # Git worktree/branch lifecycle manager for parallel subagents
│       ├── broker.py                 # Queued Verification Broker + cascade subprocess runner
│       ├── guard.py                  # Stops an evaluator and its helpers when its broker ends
│       ├── mycelium.py               # Cross-island / cross-repo bundle export, merge, bridge
│       ├── archaeology.py            # Warm-start ingestion helper (Legacy/Genesis split)
│       ├── dashboard.py              # Lightweight live local web dashboard server (stdlib HTTP + SSE/JSON)
│       ├── dashboard_ui.html         # Self-contained HTML/CSS/JS live visualizer (no npm/build step)
│       ├── workspace.py              # High-level Python SDK facade (Workspace)
│       └── cli.py                    # Thin Typer CLI wrapper over Workspace SDK
├── examples/
│   └── toy_tsp/                      # Real, easy 30-city Euclidean TSP benchmark for E2E & harness verification
│       ├── problem.md
│       ├── eval.py
│       ├── darwinia.yaml
│       └── seed_legacy.py
└── tests/
    ├── test_archive.py
    ├── test_selection.py
    ├── test_worktree.py
    ├── test_broker.py
    ├── test_mycelium.py
    ├── test_dashboard.py
    └── test_e2e_toy_tsp.py
```

### Runtime Project Layout (`.darwinia/` inside the project repository)

```text
<target_project>/
├── darwinia.yaml                     # Immutable project & objective config
├── problem.md                        # Pure mathematical/algorithmic spec (shared)
├── verified_facts.md                 # Proven domain physics & constraints (shared)
├── eval.py                           # Immutable cascade evaluator (SHA-256 locked)
├── memory.md                         # Main Agent 2-tier memory (Facts vs Working Beliefs)
├── reinvestigate_queue.md            # Unverified dead ends from Archaeology pass
├── candidates/                       # Default candidate staging folder (single-worktree mode)
└── .darwinia/
    ├── archive.db                    # SQLite state (candidates, jobs, islands, events, facts)
    ├── broker.lock                   # Cross-process filelock for Verification Broker
    ├── telemetry.jsonl               # Append-only structured event stream for forensic replay
    ├── blobs/<sha256>/               # Immutable snapshots of submitted candidate code
    ├── worktrees/<task_id>/          # Isolated Git worktrees per parallel subagent task
    └── mycelium/                     # Exported/imported cross-island sync bundles
```

## 3. Dependency Budget (`pyproject.toml`)

Keep dependencies minimal, pure-Python, and universally installable inside a local `.venv` (zero Node/npm required even for the live dashboard):

| Package | Purpose | Group |
| :--- | :--- | :--- |
| `pydantic>=2.7,<3.0` | Strict schemas, JSON/YAML serialization, validation | Core |
| `typer>=0.18,<1.0` | Ergonomic CLI wrapping the SDK | Core |
| `pyyaml>=6.0.1,<7.0` | `darwinia.yaml` and report-card parsing | Core |
| `filelock>=3.13,<4.0` | Cross-process queue locking for Verification Broker | Core |
| `pytest>=8.0` | Unit & end-to-end verification suite | Dev |

* Python requirement: `requires-python = ">=3.11"`.
* Console entry point: `darwinia = "darwinia.cli:app"`.

## 4. Core Data Models (`src/darwinia/models.py`)

All models use Pydantic v2 (`ConfigDict(extra="forbid")`).

### `ObjectiveSpec`

| Field | Type | Description |
| :--- | :--- | :--- |
| `name` | `str` | Objective key (e.g., `"tour_length"`, `"score"`, `"runtime_ms"`) |
| `direction` | `Literal["maximize", "minimize"]` | Optimization direction |
| `primary` | `bool` | Exactly one objective marked `primary=True` |

### `DescriptorSpec`

| Field | Type | Description |
| :--- | :--- | :--- |
| `name` | `str` | Behavioral axis name (e.g., `"paradigm"`, `"runtime_bucket"`) |
| `kind` | `Literal["categorical", "binned"]` | Categorical tag or numeric bin |
| `bins` | `list[float] \| None` | Bin edges when `kind == "binned"` |

### `ProjectConfig` (`darwinia.yaml`)

| Field | Type | Default | Description |
| :--- | :--- | :--- | :--- |
| `project_name` | `str` | required | Project name |
| `eval_script` | `str` | `"eval.py"` | Path to immutable cascade evaluator |
| `eval_sha256` | `str` | auto-locked | SHA-256 of `eval.py` locked at `init`. Delete the line to lock another version in a new workspace. |
| `objectives` | `list[ObjectiveSpec]` | required | Multi-objective Pareto dimensions |
| `descriptors` | `list[DescriptorSpec]` | `[]` | MAP-Elites behavioral niche axes |
| `stage_timeouts_s` | `dict[str, int]` | `{"smoke": 10, "proxy": 60, "full": 600}` | Per-stage hard timeouts |
| `stagnation_window` | `int` | `5` | Full generations without a qualifying gain before shifting weight |
| `min_improvement_pct` | `float` | `0.0` | Minimum cumulative primary gain in percent. Use `0.5` for real runs. Zero preserves Pareto-based resets. |
| `min_directed_weight` | `float` | `0.25` | Floor for Agent-Orchestrated track weight |
| `max_directed_weight` | `float` | `0.80` | Ceiling for Agent-Orchestrated track weight |
| `max_broker_workers` | `int` | `1` | Must be `1`. Evaluations never overlap, which keeps timings comparable |

### `EvalResult` (Strict JSON Contract Returned by `eval.py`)

`eval.py` is invoked as: `python eval.py --candidate <path> --stage <smoke|proxy|full>`

The working directory is the project root. The evaluator must remove its own folder from `sys.path` and change into the candidate's folder before loading it, so that a score depends only on the archived snapshot. The digest lock covers `eval.py` alone, not the files it reads.

It must print a single JSON object to stdout matching `EvalResult`:

```json
{
  "stage": "full",
  "valid": true,
  "metrics": {"tour_length": 4.182, "runtime_ms": 18.4},
  "descriptors": {"paradigm": "two_opt_sa", "runtime_bucket": 18.4},
  "diagnostics": {"bottleneck": "sa_cooling_loop", "sub_scores": {"seed_0": 4.11}},
  "failure_reason": null
}
```

### `Candidate`

| Field | Type | Description |
| :--- | :--- | :--- |
| `id` | `str` | UUIDv4 (globally unique across Mycelium syncs) |
| `code_sha256` | `str` | Content hash of candidate file/directory |
| `island` | `str` | Island name (e.g., `"island-legacy"`, `"island-genesis"`, `"island-codex"`) |
| `generation` | `int` | Monotonic generation counter within island |
| `track` | `Literal["directed", "mathematical", "seed", "crossover"]` | Provenance track |
| `role` | `str` | Subagent role (`"paradigm_breaker"`, `"mutator"`, `"crossover"`, `"seed"`, etc.) |
| `tier` | `Literal["frontier", "mid", "human"]` | Abstract capability tier that produced this candidate |
| `agent_id` | `str` | Logical subagent/harness identifier for per-agent dashboard tracking |
| `worktree_branch` | `str \| None` | Git branch name if developed in an isolated worktree |
| `parent_ids` | `list[str]` | Zero (genesis/seed), one (mutation), or two+ (crossover) parent UUIDs |
| `hypothesis` | `str` | Dense 1–2 sentence hypothesis |
| `mechanism_delta` | `str` | Dense summary of structural change vs. parent |
| `stage_reached` | `Literal["none", "smoke", "proxy", "full"]` | Highest completed verification stage |
| `valid` | `bool` | Passed validity at highest reached stage |
| `metrics` | `dict[str, float]` | Objective values |
| `descriptors` | `dict[str, Any]` | Behavioral descriptors for MAP-Elites |
| `diagnostics` | `dict[str, Any]` | Structured profiler/sub-case diagnostics |
| `failure_reason` | `str \| None` | Structured failure string if invalid |
| `created_at` | `str` | ISO-8601 UTC timestamp |

### `TelemetryEvent`

| Field | Type | Description |
| :--- | :--- | :--- |
| `event_id` | `str` | UUIDv4 |
| `ts` | `str` | ISO-8601 UTC timestamp |
| `event_type` | `str` | e.g., `task_dispatched`, `worktree_created`, `job_queued`, `stage_finished`, `pareto_improved`, `weight_adjusted`, `autopsy_logged`, `mycelium_merged` |
| `island` | `str \| None` | Associated island |
| `agent_id` | `str \| None` | Associated subagent/harness ID |
| `role` | `str \| None` | Associated role (`orchestrator`, `maintenance`, `mutator`, etc.) |
| `tier` | `str \| None` | `frontier` or `mid` |
| `candidate_id` | `str \| None` | Associated candidate UUID |
| `payload` | `dict[str, Any]` | Compact structured telemetry payload |

## 5. SQLite Archive, Telemetry & Selection Engine

### SQLite Schema (`archive.db`, WAL mode)

* `candidates`: All fields of `Candidate` (JSON columns for `metrics`, `descriptors`, `diagnostics`, `parent_ids`; indexed on `island`, `code_sha256`, `valid`, `generation`, `agent_id`).
* `jobs`: Verification Broker queue (`job_id`, `candidate_id`, `target_stage`, `priority`, `status` in `queued|running|done|failed|cached`, `enqueued_at`, `started_at`, `finished_at`, `error`, `attempts`, and the submitter's interpreter in `python`).
* `islands` stores per-island metadata (`island`, `quarantined` bool, `generation`, `stagnation_count`, nullable `stagnation_anchor`, `directed_weight`, `created_at`).
* `worktrees` tracks isolated checkouts (`task_id`, `island`, `branch`, `path`, `agent_id`, `status` in `creating|active|submitted|withdrawn|failed|cancelled|archived|pruning|pruned`, `created_at`). Each reservation in `dispatches` may reference one checkout by `task_id`. Corrections and submissions without a reservation are stored there under their own candidate ID instead of the agent's.
* `events`: Full structured `TelemetryEvent` log (also mirrored append-only to `.darwinia/telemetry.jsonl`).
* `verified_facts`: Provenance-linked facts (`fact_id`, `statement`, `evidence_candidate_id`, `source_island`, `created_at`).

### Pareto & MAP-Elites Selection (`src/darwinia/selection.py`)

1. **Per-Island Pareto Front**: Non-dominated sorting over `ProjectConfig.objectives` computed independently per island, enforcing **age/niche protection** for `island-genesis`.
2. **MAP-Elites Grid**: Discretizes `descriptors` into niche cells and retains the best valid candidate per cell.
3. **Adaptive Dual-Track Weighting**:
   * `directed_weight` starts at `0.70`, or at the nearest configured limit.
   * Seeds and imported results set `stagnation_anchor`. Only results of the island's own generations count as gains.
   * A qualifying gain resets `stagnation_count`, updates `stagnation_anchor` to the best primary score and raises `directed_weight` by 0.10 up to its cap. With a positive threshold, the directional primary gain must be positive and at least `abs(stagnation_anchor) * min_improvement_pct / 100`. The archive records all Pareto improvements independently.
   * On stagnation (`stagnation_count >= stagnation_window`): `directed_weight = max(min_directed_weight, directed_weight - 0.15)`.
   * Every weight adjustment emits a `weight_adjusted` telemetry event.
4. **Sampling Modes (`sample(island, mode, k, seed=None)`)**: `exploit`, `explore` (UCB1 over under-sampled MAP-Elites niches), and `crossover` (maximal descriptor distance across islands or niches).

## 6. Isolated Git Worktrees (`src/darwinia/worktree.py`)

Prevents parallel subagent file/index collisions while sharing one central archive:

* `create(island, task_id, base_ref="HEAD", agent_id=None)`: Creates branch `darwinia/<island>/<task_id>` and worktree `.darwinia/worktrees/<task_id>` via `git worktree add`. Records entry in `worktrees` table + emits `worktree_created`.
* `list(active_only=True)`: Lists active worktrees, owners, and branches.
* `prune(task_id, delete_branch=False, force=False)` removes a clean submitted checkout through Git once its agent owes no full submission. Force permits dirty and unsubmitted managed worktrees, submodules and nested repositories. Both paths preserve archived blobs, validate checkout ownership and wait for a creation of the same task.
* `prune_stale(force=True)` removes terminal checkouts, skips busy ones, those with quick checks only and those of agents with an open batch, and returns counts and any per-task errors.
* **Root Resolution**: Any `darwinia` CLI/SDK command invoked *inside* a worktree automatically resolves back to the primary repository's `.darwinia/archive.db` and `.darwinia/broker.lock` (via `git rev-parse --git-common-dir`). `init` therefore runs in the primary checkout only.

## 7. Queued Verification Broker (`src/darwinia/broker.py`)

1. **Tamper Check**: Verifies `eval.py` SHA-256 against `darwinia.yaml:eval_sha256` before every run.
2. **Deduplication**: Short-circuits with `status="cached"` when `(code_sha256, eval_sha256)` already completed `>= target_stage`.
3. **Priority Queue**: Ordered by `(priority ASC, enqueued_at ASC)` (`smoke=0`, `proxy=1`, `full=2`).
4. **Cascade Execution**: Runs `smoke` → `proxy` → `full` sequentially with per-stage hard timeouts and early-kill on `valid=False`. Logs `stage_finished` telemetry events for every stage.
5. **Locking**: `filelock.FileLock(".darwinia/broker.lock")` serializes worker execution across concurrent subagents and worktrees.
6. **Interruption**: An evaluator and its helper processes end with their broker. The next worker moves an interrupted job of any stage to the end of the queue, and the job fails after three interrupted attempts.
7. **Interpreter**: A job runs with the Python interpreter of the process that submitted it.

## 8. Mycelium Sync Layer (`src/darwinia/mycelium.py`)

* **`export(out_path, islands=None, elites_only=True)`**: Packages candidates, immutable code blobs, lineage edges, and `verified_facts` into a portable `.tar.gz` bundle.
* **`merge(bundle_path, target_island=None, reverify=False)`**: Idempotently imports foreign UUIDs, preserves source island provenance, and logs `mycelium_merged`.
* **`bridge_candidates(island_a, island_b)`**: Surfaces crossover pairs where `island_b` outperforms `island_a` on any Pareto objective or diagnostic sub-case, with the archived path of each candidate and the pairs with the most gains first.

## 9. Live Local Dashboard (`src/darwinia/dashboard.py` + `dashboard_ui.html`)

Implemented as the **final phase** (zero extra dependencies — Python stdlib `http.server.ThreadingHTTPServer` serving a single self-contained HTML/CSS/JS app):

* **Command**: `darwinia dashboard [--host 127.0.0.1] [--port 8765]`
* **JSON API Endpoints** (read-only over SQLite WAL so it never blocks the Broker):
  * `GET /api/overview`: Global & per-island stats, adaptive `directed_weight` vs `math_weight`, stagnation counters, broker queue depth, active worktrees, and the agents, roles and event types to filter by.
  * `GET /api/latest`: Newest event ID and queue counts, for cheap polling between changes.
  * `GET /api/candidates`: Full filterable candidate table, Pareto flags, metrics, descriptors, parent links, and report-card metadata.
  * `GET /api/agents`: Per-agent / per-role / per-tier leaderboard (tasks run, valid rate, Pareto wins, avg runtime, active worktree, recent failures).
  * `GET /api/events?limit=200`: Live chronological telemetry stream (filterable by island, agent, role, event type).
  * `GET /api/map_elites`: Niche occupancy matrix and Mycelium bridge alerts (up to 50 per pair of islands, with the total in `bridge_count`).
* **Dashboard Views**:
  1. **Mission Control Header**: Active islands, Dual-Track weight bars, stagnation gauges, live Broker queue badge.
  2. **Pareto & Trajectory Plot**: Interactive SVG/Canvas scatter plot (Primary vs. Secondary/Runtime) + best-score-by-generation curve color-coded by island.
  3. **Per-Agent Inspector**: Breakdown of every subagent's work, hit rate, active worktree, hypotheses, and clickable Candidate/Autopsy details.
  4. **MAP-Elites & Telemetry Log**: Niche coverage table + live auto-refreshing (2s polling) forensic event feed.

## 10. Python SDK & CLI Surface

### Python SDK (`import darwinia`)

`Workspace` exposes `init`, `open`, `status`, `sample`, `submit`, `autopsy`, `log_event`, `worktree` (`create`, `list`, `prune`, `prune_stale`), `broker` (`status`, `run_worker`), `mycelium` (`export`, `merge`, `bridge`), `archaeology` (`seed_legacy`), and `dashboard` (`serve`).

### CLI (`darwinia ...`, all supporting `--json`)

| Command | Purpose |
| :--- | :--- |
| `darwinia init` | Initialize `.darwinia/`, lock `eval.py` SHA-256, create default islands |
| `darwinia status [--compact] [--island X] [--json]` | Dense frontier summary (Pareto, MAP-Elites, adaptive weights, stagnation) |
| `darwinia sample --island X --mode exploit\|explore\|crossover [-k N] [--json]` | Sample parent candidate(s) + file paths |
| `darwinia submit <file> --island X --role R --tier frontier\|mid --agent ID --hypothesis "..." [--parent ID ...] [--stage smoke\|proxy\|full] [--no-wait]` | Snapshot blob, enqueue in Broker, run cascade, update archive & telemetry |
| `darwinia worktree create\|list\|prune\|prune-stale` | Manage isolated Git worktrees per parallel subagent task |
| `darwinia broker status \| run` | Inspect queue depth or run worker loop |
| `darwinia autopsy [--island X] [--limit 10] [--json]` | Summarize recent failures & bottlenecks |
| `darwinia fact "<statement>" --evidence ID` | Record a domain fact backed by a passing full result |
| `darwinia log --type T --role R --agent ID --payload '{...}'` | Log custom orchestrator/investigator telemetry events |
| `darwinia mycelium export \| merge \| bridge` | Cross-island and cross-teammate synchronization (`bridge` prints 10 pairs unless given `--limit`) |
| `darwinia archaeology seed <file> --island island-legacy --hypothesis "..."` | Seed Gen-0 legacy baselines through immutable `eval.py` |
| `darwinia dashboard [--port 8765]` | Launch live local observability dashboard |
