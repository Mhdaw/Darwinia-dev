"""Nearest-neighbor warm start with deterministic tie breaking."""
from math import dist

PARADIGM = "nearest_neighbor"


def solve(coords: list[tuple[float, float]]) -> list[int]:
    remaining = set(range(1, len(coords)))
    tour = [0]
    while remaining:
        i = tour[-1]
        j = min(remaining, key=lambda x: (dist(coords[i], coords[x]), x))
        remaining.remove(j)
        tour.append(j)
    return tour
