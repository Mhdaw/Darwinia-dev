"""Command-line behaviour that a coding harness relies on, using real processes."""
import json
import os
import signal
import subprocess
import time
from pathlib import Path

import pytest

from conftest import cli, make_project, process_ended, wait_until
from darwinia import Workspace

evaluator = """
import json, os, subprocess, sys, time
from pathlib import Path
if Path("hold").exists():
    solver = subprocess.Popen(["sleep", "60"])
    Path("started").write_text(json.dumps([os.getppid(), os.getpid(), solver.pid]))
while Path("hold").exists():
    time.sleep(0.02)
print(json.dumps(dict(stage=sys.argv[4], valid=True, metrics={"cost": 1}, descriptors={},
                      diagnostics={}, failure_reason=None)))
"""


@pytest.fixture
def project(tmp_path):
    root = tmp_path / "project"
    root.mkdir()
    (root / "eval.py").write_text(evaluator)
    (root / "darwinia.yaml").write_text(
        "project_name: signals\nobjectives: [{name: cost, direction: minimize, primary: true}]\n")
    (root / "solver.py").write_text("answer = 42")
    Workspace.init(root)
    yield root
    (root / "hold").unlink(missing_ok=True)  # Otherwise a failed test could leave its evaluator running.


@pytest.mark.parametrize("all_of_them", [False, True])
@pytest.mark.parametrize("number,code", [(signal.SIGTERM, 143), (signal.SIGKILL, -9)])
def test_stopped_command_takes_its_evaluator_along(project, tmp_path, number, code, all_of_them):
    (project / "hold").touch()
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    submission = subprocess.Popen(
        ["darwinia", "submit", "solver.py", "--island", "lab", "--role", "mutator", "--tier", "mid",
         "--agent", "a", "--hypothesis", "Wait"],
        cwd=project, env={**os.environ, "TMPDIR": str(scratch)}, stderr=subprocess.PIPE, text=True)
    started = project / "started"
    wait_until(lambda: started.exists() and started.read_text().endswith("]"))
    guard, process, solver = json.loads(started.read_text())
    if all_of_them:  # As pkill -f darwinia does, which misses solvers with another name.
        os.kill(guard, signal.SIGTERM)
        os.kill(process, signal.SIGTERM)
    submission.send_signal(number)
    error = submission.communicate(timeout=10)[1]
    assert submission.returncode == code and "Traceback" not in error
    wait_until(lambda: process_ended(process) and process_ended(solver) and process_ended(guard))
    if number == signal.SIGTERM:
        assert list(scratch.iterdir()) == []

    status = cli(project, "broker", "status")
    assert (status["interrupted"], status["running"], status["queued"]) == (1, 0, 0)
    (project / "hold").unlink()
    assert cli(project, "broker", "run")["done"] == 1
    assert len(Workspace.open(project).archive.events(event_type="job_requeued")) == 1


def test_submission_without_standard_streams(project):
    command = ("darwinia submit solver.py --island lab --role mutator --tier mid --agent a --hypothesis Quiet "
               "--stage smoke <&- >&- 2>&-")
    assert subprocess.run(command, shell=True, cwd=project, timeout=30).returncode == 0
    assert cli(project, "broker", "status")["done"] == 1


def test_command_can_be_stopped_while_the_database_is_locked(project):
    archive = Workspace.open(project).archive
    with archive.transaction():
        waiting = subprocess.Popen(
            ["darwinia", "log", "--type", "note", "--role", "ops", "--agent", "a"],
            cwd=project, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        with pytest.raises(subprocess.TimeoutExpired):
            waiting.wait(timeout=2)  # It would wait for half a minute.
        waiting.send_signal(signal.SIGTERM)
        started = time.monotonic()
        output, error = waiting.communicate(timeout=20)
    assert waiting.returncode in (143, -signal.SIGTERM) and output == error == ""
    assert time.monotonic() - started < 5
    assert archive.events(event_type="note") == []


def test_interrupted_checkout_can_be_created_again(tmp_path):
    root = make_project(tmp_path / "project")
    Workspace.init(root)
    hooks = tmp_path / "hooks"
    hooks.mkdir()
    started = tmp_path / "started"
    hook = hooks / "post-checkout"
    hook.write_text(f"#!/bin/sh\ntouch '{started}'\nsleep 3\n")
    hook.chmod(0o755)
    subprocess.run(["git", "-C", str(root), "config", "core.hooksPath", str(hooks)], check=True)
    command = ["worktree", "create", "--island", "lab", "--task-id", "task"]
    creation = subprocess.Popen(["darwinia", *command], cwd=root, stderr=subprocess.PIPE, text=True)
    wait_until(started.exists)
    creation.terminate()
    error = creation.communicate(timeout=10)[1]
    assert creation.returncode == 143 and "Traceback" not in error
    hook.write_text("#!/bin/sh\n")
    record = cli(root, *command)
    assert record["status"] == "active" and (Path(record["path"]) / "problem.md").is_file()


def test_command_in_a_folder_that_was_removed(tmp_path):
    folder = tmp_path / "pruned"
    folder.mkdir()
    result = subprocess.run('rmdir "$PWD" && darwinia status --json', shell=True, cwd=folder,
                            capture_output=True, text=True, timeout=30)
    assert result.returncode == 1 and "no longer exists" in json.loads(result.stderr)["message"]


def test_warnings_and_errors_never_mix_with_json_output(tmp_path):
    root = make_project(tmp_path / "project")
    ws = Workspace.init(root)
    ws.log_event("task_dispatched", "ops", "lead", {"agents": ["a"]}, "lab")
    for task in ("one", "two"):
        ws.worktree.create("lab", task, agent_id="a")

    def run(*args):
        return subprocess.run(["darwinia", *args], cwd=root, capture_output=True, text=True, timeout=30)

    result = run("log", "--type", "task_withdrawn", "--role", "ops", "--agent", "a", "--island", "lab",
                 "--payload", '{"generation": 1}', "--json")
    assert result.returncode == 0 and json.loads(result.stdout)["event_type"] == "task_withdrawn"
    assert result.stderr.startswith("Warning: ") and "one, two" in result.stderr
    assert "UserWarning" not in result.stderr

    result = run("fact", "Tours are closed", "--evidence", "00000000", "--json")
    assert result.returncode == 1 and result.stdout == ""
    assert json.loads(result.stderr) == {"error": "KeyError", "message": "Unknown candidate ID: 00000000"}
    result = run("fact", "Tours are closed", "--evidence", "00000000")
    assert result.stderr == "Unknown candidate ID: 00000000\n"
