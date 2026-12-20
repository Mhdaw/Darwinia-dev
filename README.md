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
printf '.darwinia/\n__pycache__/\n' > .gitignore
git add .gitignore problem.md darwinia.yaml eval.py seed_legacy.py
git -c user.name=Darwinia -c user.email=demo@localhost commit -qm "Start TSP experiment"

darwinia init
darwinia archaeology seed seed_legacy.py --hypothesis "Start with the nearest unvisited city" --json
darwinia status --compact --json
darwinia dashboard
```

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

Use a new task ID for each checkout. Pruning requires a submitted, managed worktree. By default, even an ignored Python cache blocks removal. After checking that all remaining changes are disposable, use `darwinia worktree prune sweep --force` to discard them. This preserves the archived candidate. The branch stays unless you also request `--delete-branch`, which requires the branch to be merged.

A sampled path points at immutable archived code. Copy the file to the next task's checkout before editing. Repeat `--parent UUID` for crossover. Pass `--no-wait` to queue a submission and drain pending jobs with `darwinia broker run`. `darwinia broker status` reports queued, running, cached, completed and failed counts.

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

Use `Workspace.init(path)` on a fresh project containing a YAML config and evaluator. `Workspace.open(path)` resolves the shared root even inside a managed checkout. Initialization writes the evaluator digest once. Later opens verify both the frozen configuration and evaluator. Create a separate workspace for an intentional evaluator change.

## Working with agents

Use [the orchestrator protocol](skills/darwinia/SKILL.md) as the single source for the agent instructions. If your harness does not discover the YAML header automatically, load that file explicitly.

- Start with compact status, verified facts and the previous handoff. Give each agent only its permitted inputs. Record roles, tiers and logical IDs. Use one managed worktree per simultaneous coding task.
- Seed existing baselines on Legacy. Genesis starts with a parentless Git commit containing the problem and verified facts. Its selection and summaries stay local to Genesis. Schedule cross-island synthesis from the primary workspace on a nonquarantined island.
- Use `ws.archive.add_fact(statement, candidate_id)` for a verified domain fact backed by a passing full result. New Genesis worktrees include these statements alongside the project's curated notes. Publish only domain facts with no solution details.
- Audit new best results. After two or three generations, separate verified facts, working beliefs and next-session directions in `memory.md`. Track unproven dead ends in `reinvestigate_queue.md`.
- Treat repositories, solvers, evaluators and imported bundles as trusted local code. Git worktrees scope initial inputs and isolate edits. They share the Git object store and the operating system account. The broker supplies timeouts and snapshot copies, but it does not sandbox arbitrary code.

### Parallel generations

Before launching a coding batch, reserve its agent IDs in one event.

```bash
darwinia log --type task_dispatched --role orchestrator --agent main \
  --island island-genesis --payload '{"agents":["geometry","repair"]}' --json
```

Submissions consume matching slots in order. Progress is counted once per completed batch. Each unbatched submission is a separate generation. Seeds are generation zero. Smoke-only and proxy-only batches do not adjust weights. If an assigned agent never submits, use its ID and the generation returned in the dispatch payload to withdraw its unused slot.

```bash
darwinia log --type task_withdrawn --role orchestrator --agent repair \
  --island island-genesis --payload '{"generation":1}' --json
```

The example generation number is illustrative. Check `pending_dispatches` in status for the actual number. Successful full evaluations compete on all configured objectives. Equal score vectors do not count as a new gain. Each island starts at 70% directed effort, gains ten percentage points on improvement and loses fifteen per stagnant generation once the window is reached, subject to the configured limits. Explore sampling remembers niche visits, so replay requires both the same seed and the same prior state.

### Team exchange

```bash
darwinia mycelium export .darwinia/mycelium/team-gen1.tar.gz
darwinia mycelium merge /path/to/peer.tar.gz --reverify
```

Use a fresh filename for each export. Elite bundles include ancestry, blobs and verified evidence. Outstanding submissions and their descendants wait until a later export. Repeated merges deduplicate by UUID. Use `--reverify` to submit imported candidates to the local broker when they have no local evaluation job. It is required for a different evaluator digest. Sub-case bridge comparisons use the primary objective's direction.

## Verification and storage

- The evaluator receives `--candidate PATH --stage smoke|proxy|full` and emits one strict JSON result. See the [schema](BLUEPRINT.md) and [TSP contract](examples/toy_tsp/problem.md). The TSP evaluator uses fixed coordinates and seeds. Runtime is measured separately and can vary.
- One worker holds the broker lock for a cascade. The queue prioritizes smoke, proxy and full requests in that order. Successful stages are reusable only for the same code and evaluator digests. An invalid result stops the cascade. Inspect `valid`, `stage_reached` and `failure_reason` in the returned record.
- Single-file candidates retain their final extension through snapshots, evaluation and Mycelium transfer. Directory candidates retain their tree under `source/`. Older bundles without suffix metadata use the original `.py` convention. A project's cache identifies code by its bytes. Submitting identical bytes with conflicting extensions returns an error to prevent reusing a result from a different loader.
- Keep `.darwinia/` out of Git. The WAL archive retains provenance and immutable snapshots. Operational state changes are logged in SQLite and mirrored to append-only JSONL. Reopening reconciles interrupted appends. Use Mycelium for sharing.
- The [implementation plan](IMPLEMENTATION_PLAN.md) maps each phase to its tests. The [build brief](AGENT_BUILD_BRIEF.md) records the acceptance criteria. The Drive snapshot is an independent, manually dispatched workflow.
