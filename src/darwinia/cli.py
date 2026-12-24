"""Command-line adapter for Darwinia's Workspace SDK."""
import json
import signal
import sqlite3
import warnings
from contextlib import contextmanager
from pathlib import Path
from subprocess import SubprocessError
from threading import current_thread, main_thread
from typing import Annotated, Optional

import typer
from typer.core import TyperGroup
from yaml import YAMLError

from .workspace import Workspace


@contextmanager
def _clean_exit():
    """Clean up after a harness time limit or a closed terminal in the same way as after Ctrl+C."""
    def stop(number, _):
        raise SystemExit(128 + number)

    numbers = []
    if current_thread() is main_thread():
        candidates = [getattr(signal, name, None) for name in ("SIGTERM", "SIGHUP")]
        # An ignored signal, such as SIGHUP under nohup, stays ignored.
        numbers = [n for n in candidates if n and signal.getsignal(n) is signal.SIG_DFL]
    for number in numbers:
        signal.signal(number, stop)
    try:
        yield
    finally:
        for number in numbers:
            signal.signal(number, signal.SIG_DFL)


class _CommandGroup(TyperGroup):
    """Report SDK failures and command-line usage errors at one boundary."""

    def invoke(self, ctx):
        json_errors = "--json" in ctx.args
        try:
            with _clean_exit(), warnings.catch_warnings():
                warnings.showwarning = lambda message, *_: typer.echo(f"Warning: {message}", err=True)
                return super().invoke(ctx)
        except (typer.Abort, typer.Exit):
            raise
        except Exception as error:
            if hasattr(error, "format_message"):  # Preserve Typer's normal help on usage errors.
                if not json_errors:
                    raise
                message, code = error.format_message(), error.exit_code
            elif isinstance(error, (ValueError, KeyError, RuntimeError, OSError, ArithmeticError,
                                    sqlite3.Error, SubprocessError, YAMLError)):
                # The text of a KeyError is its quoted argument.
                message, code = str(error.args[0] if isinstance(error, KeyError) else error), 1
                if isinstance(error, FileNotFoundError) and error.errno and not error.filename:
                    message = "The current folder no longer exists. Its checkout may have been pruned."
            else:
                raise
            if json_errors:
                message = json.dumps({"error": type(error).__name__, "message": message})
            typer.echo(message, err=True)
            raise typer.Exit(code) from None


app = typer.Typer(
    cls=_CommandGroup, name="darwinia", no_args_is_help=True, add_completion=False,
    help="Run evolutionary experiments in a local Darwinia workspace.",
)
worktree = typer.Typer(no_args_is_help=True, help="Manage isolated Git checkouts.")
broker = typer.Typer(no_args_is_help=True, help="Inspect and drain the verification queue.")
mycelium = typer.Typer(no_args_is_help=True, help="Sync islands or find crossover pairs.")
archaeology = typer.Typer(no_args_is_help=True, help="Verify existing baselines.")
app.add_typer(worktree, name="worktree")
app.add_typer(broker, name="broker")
app.add_typer(mycelium, name="mycelium")
app.add_typer(archaeology, name="archaeology")

JsonFlag = Annotated[bool, typer.Option("--json", help="Emit machine-readable JSON.")]
Island = Annotated[str, typer.Option("--island")]
Agent = Annotated[str, typer.Option("--agent", help="Logical agent ID.")]


def _emit(data, as_json: bool) -> None:
    typer.echo(json.dumps(data, ensure_ascii=False, indent=None if as_json else 2))


@app.command()
def init(as_json: JsonFlag = False):
    """Initialize the current project and lock its evaluator."""
    _emit(Workspace.init().status(), as_json)


@app.command()
def status(compact: bool = False, island: Optional[str] = None, as_json: JsonFlag = False):
    """Summarize frontiers, niches, and adaptive weights."""
    _emit(Workspace.open().status(compact=compact, island=island), as_json)


@app.command()
def sample(
    island: Island,
    mode: Annotated[str, typer.Option(help="exploit, explore, or crossover")],
    k: Annotated[Optional[int], typer.Option("-k", "--k", min=1)] = None,
    seed: Optional[int] = None,
    as_json: JsonFlag = False,
):
    """Choose one parent by default, or two for crossover."""
    count = k if k is not None else (2 if mode == "crossover" else 1)
    _emit(Workspace.open().sample(island, mode, count, seed=seed), as_json)


@app.command()
def submit(
    path: Path,
    island: Island,
    role: Annotated[str, typer.Option()],
    tier: Annotated[str, typer.Option(help="frontier, mid, or human")],
    agent_id: Agent,
    hypothesis: Annotated[str, typer.Option()],
    track: str = "directed",
    parent: Annotated[Optional[list[str]], typer.Option("--parent", help="Repeat for each parent.")] = None,
    delta: str = "",
    stage: Annotated[str, typer.Option(help="smoke, proxy, or full")] = "full",
    wait: Annotated[bool, typer.Option("--wait/--no-wait")] = True,
    as_json: JsonFlag = False,
):
    """Archive a candidate and request verification up to the target stage."""
    result = Workspace.open().submit(
        path, island=island, role=role, tier=tier, agent_id=agent_id,
        hypothesis=hypothesis, track=track, parent_ids=parent,
        mechanism_delta=delta, stage=stage, wait=wait,
    )
    _emit(result, as_json)


@app.command()
def autopsy(
    island: Optional[str] = None,
    limit: Annotated[int, typer.Option(min=1)] = 10,
    as_json: JsonFlag = False,
):
    """Inspect recent failures and bottlenecks."""
    _emit(Workspace.open().autopsy(island=island, limit=limit), as_json)


@app.command()
def fact(
    statement: str,
    evidence: Annotated[str, typer.Option(help="ID of a candidate with a passing full result.")],
    as_json: JsonFlag = False,
):
    """Record a verified domain fact for new Genesis checkouts and team bundles."""
    _emit({"fact_id": Workspace.open().archive.add_fact(statement, evidence)}, as_json)


@app.command()
def log(
    event_type: Annotated[str, typer.Option("--type")],
    role: Annotated[str, typer.Option()],
    agent_id: Agent,
    payload: Annotated[str, typer.Option(help="JSON object.")] = "{}",
    island: Optional[str] = None,
    tier: Optional[str] = None,
    as_json: JsonFlag = False,
):
    """Record an agent dispatch, investigation, or other event."""
    body = json.loads(payload)
    if not isinstance(body, dict):
        raise ValueError("--payload must be a JSON object")
    result = Workspace.open().log_event(
        event_type=event_type, role=role, agent_id=agent_id, payload=body,
        island=island, tier=tier,
    )
    _emit(result, as_json)


@worktree.command("create")
def create_worktree(
    island: Island,
    task_id: Annotated[str, typer.Option()],
    base_ref: str = "HEAD",
    agent_id: Annotated[Optional[str], typer.Option("--agent")] = None,
    as_json: JsonFlag = False,
):
    """Prepare a task branch and a dedicated checkout."""
    _emit(Workspace.open().worktree.create(island, task_id, base_ref=base_ref, agent_id=agent_id), as_json)


@worktree.command("list")
def list_worktrees(
    show_all: Annotated[bool, typer.Option("--all", help="Include inactive checkouts.")] = False,
    as_json: JsonFlag = False,
):
    """Show managed worktrees, branches, and owners."""
    _emit(Workspace.open().worktree.list(active_only=not show_all), as_json)


@worktree.command("prune")
def prune_worktree(
    task_id: str,
    delete_branch: bool = False,
    force: Annotated[bool, typer.Option("--force", help="Allow unsubmitted work and discard local files.")] = False,
    as_json: JsonFlag = False,
):
    """Remove a managed worktree and retain its branch by default."""
    _emit(Workspace.open().worktree.prune(task_id, delete_branch=delete_branch, force=force), as_json)


@worktree.command("prune-stale")
def prune_stale_worktrees(
    force: Annotated[bool, typer.Option("--force", help="Discard all terminal checkouts.")] = False,
    as_json: JsonFlag = False,
):
    """Remove withdrawn, failed, cancelled and archived worktrees."""
    summary = Workspace.open().worktree.prune_stale(force=force)
    _emit(summary, as_json)
    if summary["failed"]:
        raise typer.Exit(1)


@broker.command("status")
def broker_status(as_json: JsonFlag = False):
    """Show queued, active, and completed jobs."""
    _emit(Workspace.open().broker.status(), as_json)


@broker.command("run")
def run_worker(as_json: JsonFlag = False):
    """Run queued jobs until the queue is empty."""
    _emit(Workspace.open().broker.run_worker(), as_json)


@mycelium.command("export")
def export_bundle(
    out_path: Path,
    islands: Annotated[Optional[list[str]], typer.Option("--island", help="Repeat to select islands.")] = None,
    show_all: Annotated[bool, typer.Option("--all", help="Include non-elites.")] = False,
    as_json: JsonFlag = False,
):
    """Write a portable bundle with lineage and verified facts."""
    _emit(Workspace.open().mycelium.export(out_path, islands=islands, elites_only=not show_all), as_json)


@mycelium.command("merge")
def merge_bundle(
    bundle_path: Path, target_island: Optional[str] = None,
    reverify: bool = False, as_json: JsonFlag = False,
):
    """Import a bundle, optionally verifying its entries locally."""
    result = Workspace.open().mycelium.merge(bundle_path, target_island=target_island, reverify=reverify)
    _emit(result, as_json)


@mycelium.command("bridge")
def bridge(
    island_a: str, island_b: str,
    limit: Annotated[int, typer.Option(min=1)] = 10,
    as_json: JsonFlag = False,
):
    """Find crossover opportunities where island B improves on island A."""
    pairs = Workspace.open().mycelium.bridge(island_a, island_b)
    if len(pairs) > limit:
        typer.echo(f"Showing the {limit} pairs with the most gains out of {len(pairs)}. "
                   "Use --limit to see more.", err=True)
    _emit(pairs[:limit], as_json)


@archaeology.command("seed")
def seed_legacy(
    path: Path, island: Island = "island-legacy",
    hypothesis: str = "Legacy baseline", as_json: JsonFlag = False,
):
    """Evaluate an existing solver at generation zero."""
    _emit(Workspace.open().archaeology.seed_legacy(path, island=island, hypothesis=hypothesis), as_json)


@app.command()
def dashboard(
    host: str = "127.0.0.1",
    port: Annotated[int, typer.Option(min=0, max=65535)] = 8765,
    as_json: JsonFlag = False,
):
    """Serve the live dashboard until interrupted. Port 0 picks a free port."""
    with Workspace.open(readonly=True).dashboard.serve(host=host, port=port) as server:
        port = server.server_port
        if as_json:
            _emit({"host": host, "port": port}, True)
        else:
            typer.echo(f"Darwinia dashboard at http://{host}:{port}/  (Ctrl+C to stop)")
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
