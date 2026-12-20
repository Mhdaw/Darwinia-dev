"""Local project copies shared by the end-to-end and dashboard tests."""
import json
import shutil
import subprocess
from pathlib import Path

import pytest

from darwinia import Workspace

EXAMPLE = Path(__file__).resolve().parents[1] / "examples" / "toy_tsp"
RANDOMIZED = """import random
PARADIGM = 'randomized'
def solve(coords):
    order = list(range(len(coords)))
    random.Random(42).shuffle(order)
    return order
"""
INVALID = """def solve(coords):
    return [0] * len(coords)
"""
TWO_OPT = """from math import dist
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


def make_project(root):
    root.mkdir()
    for name in ("eval.py", "darwinia.yaml", "problem.md", "seed_legacy.py"):
        shutil.copyfile(EXAMPLE / name, root / name)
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
    for agent, solver in [("mistake", INVALID), ("explorer", RANDOMIZED), ("repair", TWO_OPT)]:
        path = root / f"{agent}.py"
        path.write_text(solver)
        ws.submit(path, role="mutator", tier="mid", agent_id=agent, hypothesis="Shorten tours")
    return ws
