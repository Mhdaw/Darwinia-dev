# Darwinia

Darwinia is a local Python SDK and CLI for evolving algorithms against a fixed evaluator. A coding harness supplies ideas and writes solvers. Darwinia snapshots each attempt, queues evaluations, tracks per-island Pareto fronts and MAP-Elites niches, and serves a live dashboard. The engine needs Python 3.11+ and uses Git for isolated checkouts. It has no LLM client, external service, or JavaScript build step.

## Try the 30-city benchmark

Start in this repository. The example runs in a temporary Git repository so the evaluator lock, archive and experiment branches stay separate from the SDK source.

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
pytest -v
darwinia --help

demo=$(mktemp -d)
cp examples/toy_tsp/{darwinia.yaml,eval.py,problem.md,seed_legacy.py} "$demo/"
cd "$demo"
git init -q
printf '__pycache__/\n' > .gitignore
git add .gitignore problem.md darwinia.yaml eval.py seed_legacy.py
git -c user.name=Darwinia -c user.email=demo@localhost commit -qm "Start TSP experiment"

darwinia init
git -c user.name=Darwinia -c user.email=demo@localhost commit -qm "Lock the evaluator" darwinia.yaml
darwinia archaeology seed seed_legacy.py --hypothesis "Start with the nearest unvisited city" --json
darwinia status --compact --json
darwinia dashboard
```

Initialization writes the evaluator digest into `darwinia.yaml`, so commit that file again. It also creates `verified_facts.md`, `memory.md`, `reinvestigate_queue.md` and `candidates/` in the project folder. Commit the notes that you want to keep or share. The archive lives in `.darwinia/`, which Git ignores automatically.

Open [the dashboard](http://127.0.0.1:8765) and select a point to see its hypothesis, metrics, parents and diagnostics. Stop with Ctrl+C. To keep it running while submitting, use another terminal with the same environment and demo directory. The server polls every two seconds and reads SQLite in read-only mode. It binds to loopback by default. Keep it local, as there is no authentication.

## Submit a clean-slate candidate

Run from the demo directory. The solver below orders cities by their angle around the centroid. Its purpose is to exercise an independent solver family.

```bash
darwinia worktree create --island island-genesis --task-id sweep --agent geometry
(
  cd .darwinia/worktrees/sweep
  cat > sweep.py <<'PY'
from math import atan2
from statistics import fmean

PARADIGM = "radial_sweep"

def solve(coords):
    x, y = map(fmean, zip(*coords))
    return sorted(range(len(coords)), key=lambda i: atan2(coords[i][1] - y, coords[i][0] - x))
PY
  git add sweep.py
  git -c user.name=Darwinia -c user.email=demo@localhost commit -qm "Test angular sweep"
  darwinia submit sweep.py --island island-genesis --track directed \
    --role paradigm_breaker --tier frontier --agent geometry \
    --hypothesis "Sorting by angle reduces long jumps" --delta "Use a polar ordering" \
    --stage full --json
)
darwinia status --compact --json
darwinia sample --island island-genesis --mode explore --seed 42 -k 1 --json
darwinia autopsy --island island-genesis --json
darwinia mycelium bridge island-legacy island-genesis --json
darwinia worktree prune sweep
```

Use a new task ID for each checkout. By default, pruning requires a clean submitted worktree without submodules or nested repositories, and refuses while its agent still owes a full submission. Even an ignored Python cache or an unreadable folder blocks removal. After checking for unsaved work, use `darwinia worktree prune <task_id> --force` to discard a managed checkout, including an unsubmitted research task and commits that exist only in its submodules or nested repositories. Even with `--force`, a checkout stays if you locked it with Git, switched it to another branch, turned it into a repository of its own or mounted a volume in it. Pruning preserves archived candidates and keeps the branch unless you also request `--delete-branch`, which requires a merged branch. Pruning alone does not release a reservation.

A sampled path points at read-only archived code. Copy it into the next task's checkout before editing, for example with `install -m 644 <path> solver.py`. For a directory, use `cp -R <path>/. . && chmod -R u+w .` instead. Repeat `--parent ID` for crossover. The first eight characters of an ID are enough. `darwinia mycelium bridge` suggests crossover pairs and prints the ten with the most gains unless you pass `--limit`.

A candidate must contain everything it needs. Submit a directory if a solver has several files. Snapshots leave out `.git`, `__pycache__` and `.DS_Store`.

Pass `--no-wait` to queue a submission and drain pending jobs with `darwinia broker run`. The dashboard then shows the results. Each job runs with the Python interpreter that submitted it, whoever drains the queue. If a worker is stopped, its job goes back to the end of the queue and fails after the third interruption. If an evaluation can outlast the time limit of a shell command, run the submission in the background and write its output to a file. `darwinia broker status` reports queued, running, interrupted, cached, completed and failed counts.

## Python SDK

The SDK and CLI use the same project files. From the demo root, after the first example, run the following in Python.

```python
from darwinia import Workspace

ws = Workspace.open()
print(ws.status(compact=True))
parents = ws.sample("island-legacy", "exploit", k=1, seed=7)
result = ws.submit(
    parents[0]["path"], island="island-legacy", role="mutator",
    agent_id="replay", tier="human", parent_ids=[parents[0]["id"]],
    hypothesis="Confirm that an unchanged solver reuses its evaluation",
)
print(result["status"], result["metrics"])
```

Use `Workspace.init(path)` on a fresh project containing a YAML config and evaluator. `Workspace.open(path)` resolves the shared root even inside a managed checkout. Initialization writes the evaluator digest once. Later opens verify both the frozen configuration and evaluator. An intentional change of either needs a new workspace. Copy the project without `.darwinia/`, delete the `eval_sha256` line from the copied `darwinia.yaml` and run `darwinia init` there.

## Working with agents

Use [the orchestrator protocol](skills/darwinia/SKILL.md) as the single source for the agent instructions. If your harness does not discover the YAML header automatically, load that file explicitly.

- Start with compact status, verified facts and the previous handoff. Give each agent only its permitted inputs. Record roles, tiers and logical IDs. Use one managed worktree per simultaneous coding task.
- Seed existing baselines on Legacy. Genesis starts with a parentless Git commit containing the problem and verified facts. Its selection and summaries stay local to Genesis. Schedule cross-island synthesis from the primary workspace on a nonquarantined island. Genesis refuses external parents. It also refuses to submit code that is already archived on another island, while an import only warns about such code.
- Use `darwinia fact "<statement>" --evidence <candidate_id>` for a verified domain fact backed by a passing full result. New Genesis worktrees include these statements alongside the project's curated notes. Team bundles carry only facts recorded this way. Publish only domain facts with no solution details.
- Audit new best results. After two or three generations, separate verified facts, working beliefs and next-session directions in `memory.md`. Track unproven dead ends in `reinvestigate_queue.md`.
- Treat repositories, solvers, evaluators and imported bundles as trusted local code. Git worktrees scope initial inputs and isolate edits. They share the Git object store and the operating system account. The broker supplies timeouts and snapshot copies, but it does not sandbox arbitrary code.

### Parallel generations

Before launching a coding batch, reserve its agent IDs in one event.

```bash
darwinia log --type task_dispatched --role orchestrator --agent main \
  --island island-genesis --payload '{"agents":["geometry","repair"]}' --json
```

Use the reserved logical ID as `--agent` on both `worktree create` and `submit`. If you omit the checkout's agent, its task ID is used for matching. Reservations and checkouts pair in order within an island. A `--stage full` submission fills the reservation of its checkout, or else another free one of the same agent. A checkout that has already delivered does not take a reservation that another checkout holds, so a late correction never displaces newer work. The batch stays open until every reservation is filled or withdrawn and its full submissions have finished. Until then, an agent can check its work with `--stage smoke` or `--stage proxy` and submit corrected versions, all in the same generation. An agent with reservations in two open batches needs a checkout for each. Progress is counted once per completed batch. Each unbatched submission is a separate generation. Seeds are generation zero. Smoke-only and proxy-only batches do not adjust weights. If an assigned agent never makes a full submission, use its ID and the generation returned in the dispatch payload to withdraw its unused slot.

```bash
darwinia log --type task_withdrawn --role orchestrator --agent repair \
  --island island-genesis --payload '{"generation":1}' --json
```

Check `pending_dispatches` in status for the actual generation number. The withdrawal also marks the agent's checkout for cleanup if only one can be meant. With several open checkouts or another open reservation, it marks none and prints a warning. Name the abandoned checkout with `"task_id"` in the payload, or prune it by its task ID. Once all disposable files have been reviewed, `darwinia worktree prune-stale --force` removes withdrawn, failed and cancelled checkouts, and those with a full submission and no queued or running jobs. It keeps checkouts with quick checks only, and all checkouts of an agent whose batch is still open, unless they were withdrawn. It returns JSON with `scanned`, `pruned`, `skipped`, `failed` and per-task `errors`. A failure leaves the other tasks eligible for cleanup and causes a nonzero exit.

### Stagnation and structural changes

For real runs, set these values in `darwinia.yaml` before `darwinia init`.

```yaml
min_improvement_pct: 0.5
stagnation_window: 5
```

Each island starts with its best valid full seed or first full winner as its `stagnation_anchor`. With a positive threshold, the best primary score must improve by at least that percentage of the anchor's absolute value, in the configured direction. From zero, any strictly better score qualifies. At an anchor of 100, a maximizer resets at 100.5 and a minimizer at 99.5. Smaller gains accumulate against the same anchor and still compete for Pareto and niche placement. Later seeds and imported results move the anchor but never count as progress. The default `0.0` retains resets on any new Pareto gain. Equal score vectors never count.

Each completed full batch without a qualifying gain increments `stagnation_count` once. When `stagnation_triggered` becomes true in `darwinia status --compact --json` or the dashboard, change the architecture or representation before the next batch. Each island starts at 70% directed effort, gains ten percentage points on a reset and loses fifteen per stagnant generation once the window is reached, subject to the configured limits. Explore sampling remembers niche visits, so replay requires both the same seed and the same prior state.

### Team exchange

```bash
darwinia mycelium export .darwinia/mycelium/team-gen1.tar.gz
darwinia mycelium merge /path/to/peer.tar.gz --reverify
```

Use a fresh filename for each export. Elite bundles include ancestry, blobs and verified evidence. Outstanding submissions and their descendants wait until a later export. Repeated merges deduplicate by UUID. Use `--reverify` to submit imported candidates to the local broker when they have no local evaluation job. Repeat the command if it was interrupted. If one evaluation takes longer than your shell allows, first finish the queue with `darwinia broker run` where no time limit applies. It is required for a different evaluator digest. Sub-case bridge comparisons use the primary objective's direction.

## Verification and storage

- The evaluator receives `--candidate PATH --stage smoke|proxy|full` and emits one strict JSON result. See the [schema](BLUEPRINT.md) and [TSP contract](examples/toy_tsp/problem.md). The TSP evaluator uses fixed coordinates and seeds. Runtime is measured separately and can vary.
- The broker starts the evaluator in the project root. A custom evaluator must keep candidates away from the project's files, as [the example](examples/toy_tsp/eval.py) does. It removes its own folder from `sys.path` and changes into the candidate's folder before loading it. Otherwise a score can depend on files outside the snapshot. The lock covers only the bytes of the evaluator script, so keep the script self-contained or let it check the digests of the files it reads.
- One worker holds the broker lock for a cascade. The queue prioritizes smoke, proxy and full requests in that order. Successful stages are reusable only for the same code and evaluator digests. An invalid result stops the cascade. Inspect `valid`, `stage_reached` and `failure_reason` in the returned record.
- Single-file candidates retain their final extension through snapshots, evaluation and Mycelium transfer. Directory candidates retain their tree under `source/`. Older bundles without suffix metadata use the original `.py` convention. A project's cache identifies code by its bytes. Submitting identical bytes with conflicting extensions returns an error to prevent reusing a result from a different loader.
- Keep `.darwinia/` out of Git. The WAL archive retains provenance and immutable snapshots. Operational state changes are logged in SQLite and mirrored to append-only JSONL. Reopening reconciles interrupted appends. An unreadable mirror is set aside and written again from SQLite. Use Mycelium for sharing.
- The [implementation plan](IMPLEMENTATION_PLAN.md) maps each phase to its tests. The [build brief](AGENT_BUILD_BRIEF.md) records the acceptance criteria. The Drive snapshot is an independent, manually dispatched workflow.
