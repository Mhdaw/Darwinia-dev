"""Project copies and process helpers shared by several test modules."""
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

from darwinia import Workspace

# Git sets variables for its hooks that would lead these tests to the developer's own repository.
for variable in [name for name in os.environ if name.startswith("GIT_")]:
    del os.environ[variable]
# Personal settings, such as commit signing, and translated messages would change the results as well.
os.environ.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1", LANGUAGE="en")
# Test the command that belongs to this interpreter.
os.environ["PATH"] = os.pathsep.join([os.path.dirname(sys.executable), os.environ["PATH"]])

example_folder = Path(__file__).resolve().parents[1] / "examples" / "toy_tsp"
randomized_solver = """import random
PARADIGM = 'randomized'
def solve(coords):
    order = list(range(len(coords)))
    random.Random(42).shuffle(order)
    return order
"""
invalid_solver = """def solve(coords):
    return [0] * len(coords)
"""
two_opt_solver = """from math import dist
PARADIGM = 'two_opt'
def solve(coords):
    n = len(coords)
    tour = list(range(n))
    d = [[dist(a,b) for b in coords] for a in coords]
    while True:
        best = 1e-12
        move = None
        for i in range(n - 2):
            a, b = tour[i], tour[i+1]
            for j in range(i + 2, n):
                c, e = tour[j], tour[(j+1) % n]
                gain = d[a][b] + d[c][e] - d[a][c] - d[b][e]
                if gain > best:
                    best, move = gain, (i+1, j+1)
        if move is None:
            return tour
        i, j = move
        tour[i:j] = reversed(tour[i:j])
"""


def git(root, *args):
    subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True)


def cli(root, *args):
    result = subprocess.run(["darwinia", *args, "--json"], cwd=root,
                            text=True, capture_output=True, timeout=30)
    assert result.returncode == 0, (args, result.stderr)
    return json.loads(result.stdout)


def wait_until(condition, timeout=10):
    """Wait for something that another process or thread brings about."""
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, "The expected state was not reached"
        time.sleep(0.02)


def process_ended(pid):
    try:
        os.kill(pid, 0)
        # In a container without an init process, an ended orphan stays visible as a zombie.
        return Path(f"/proc/{pid}/stat").read_text().rpartition(")")[2].split()[0] == "Z"
    except ProcessLookupError:
        return True
    except FileNotFoundError:
        return False


def make_project(root):
    root.mkdir()
    for name in ("eval.py", "darwinia.yaml", "problem.md", "seed_legacy.py"):
        shutil.copyfile(example_folder / name, root / name)
    git(root, "init", "-q")
    git(root, "config", "user.name", "Local Tester")
    git(root, "config", "user.email", "tester@localhost")
    git(root, "add", ".")
    git(root, "commit", "-qm", "TSP fixtures")
    return root


@pytest.fixture
def tsp_workspace(tmp_path):
    root = make_project(tmp_path / "tsp")
    ws = Workspace.init(root)
    ws.archaeology.seed_legacy("seed_legacy.py")
    for agent, solver in [("mistake", invalid_solver), ("explorer", randomized_solver), ("repair", two_opt_solver)]:
        path = root / f"{agent}.py"
        path.write_text(solver)
        ws.submit(path, role="mutator", tier="mid", agent_id=agent, hypothesis="Shorten tours")
    return ws
