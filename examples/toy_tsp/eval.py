"""Deterministic Euclidean TSP instances with measured solver time."""
import argparse
import contextlib
import importlib.util
import json
import math
import random
import sys
import time
from pathlib import Path
from statistics import fmean

CASES = {
    "smoke": (8, (11,)),
    "proxy": (20, (101, 102, 103)),
    "full": (30, tuple(range(1001, 1011))),
}


def load_solver(path):
    if path.is_dir():
        path = path / "solver.py"
    spec = importlib.util.spec_from_file_location("candidate", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    sys.path.insert(0, str(path.parent))
    spec.loader.exec_module(module)
    return module


def evaluate(path, stage):
    size, seeds = CASES[stage]
    scores, times = {}, []
    diagnostics = {"sub_scores": scores, "cities": size}
    result = dict(stage=stage, valid=False, metrics={}, descriptors={},
                  diagnostics=diagnostics, failure_reason=None)
    try:
        random.seed(0)
        module = load_solver(path)
        paradigm = getattr(module, "PARADIGM", "unspecified")
        if not isinstance(paradigm, str) or not paradigm.strip():
            raise ValueError("PARADIGM must be a nonempty string")
        for seed in seeds:
            rng = random.Random(seed)
            coords = [(rng.random(), rng.random()) for _ in range(size)]
            supplied = coords.copy()
            random.seed(seed)
            start = time.perf_counter_ns()
            tour = module.solve(supplied)
            times.append((time.perf_counter_ns() - start) / 1e6)
            if (not isinstance(tour, list) or len(tour) != size
                    or any(type(i) is not int for i in tour) or sorted(tour) != list(range(size))):
                raise ValueError(f"seed {seed}: solve must return a permutation of 0..{size-1}")
            scores[f"seed_{seed}"] = math.fsum(
                math.dist(coords[tour[i - 1]], coords[tour[i]]) for i in range(size)
            )
        runtime = fmean(times)
        result["metrics"] = {"tour_length": fmean(scores.values()), "runtime_ms": runtime}
        result["descriptors"] = {"paradigm": paradigm, "runtime_bucket": runtime}
        diagnostics["longest_tour"] = max(scores, key=scores.get)
        result["valid"] = True
    except Exception as exc:
        result["failure_reason"] = f"{type(exc).__name__}: {exc}"[:600]
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--candidate", required=True, type=Path)
    parser.add_argument("--stage", required=True, choices=CASES)
    args = parser.parse_args()
    with contextlib.redirect_stdout(sys.stderr):
        result = evaluate(args.candidate, args.stage)
    print(json.dumps(result, allow_nan=False))
