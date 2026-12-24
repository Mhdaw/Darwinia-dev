# Euclidean traveling salesperson

Implement the following function in a Python file, or in a directory with a solver.py entry point.

~~~python
def solve(coords: list[tuple[float, float]]) -> list[int]:
    ...
~~~

Each coordinate lies in the unit square. Return all integer indices from zero through N−1 exactly once. The evaluator adds the edge from the last city back to the first. A tour may start anywhere. Set a module-level string named PARADIGM to label your approach in the diversity grid.

A candidate must bring everything it needs. The evaluator runs it in a temporary copy of its own folder and does not import modules from the project. Submit a directory if a solver has more than one file.

Minimize mean closed-tour length and mean solver runtime in milliseconds. Length is primary. Timing excludes imports, input generation, and validation. The evaluator seeds Python's random module before every call. Use deterministic stopping rules for reproducible tours.

| Stage | Cities | Instances | Coordinate seeds |
| --- | ---: | ---: | --- |
| Smoke | 8 | 1 | 11 |
| Proxy | 20 | 3 | 101–103 |
| Full | 30 | 10 | 1001–1010 |

Every instance uses its own Python random.Random seeded with the listed integer. Draw x and y in order with random() for each city. The per-instance lengths appear in diagnostics.sub_scores. Only full evaluations enter the ranked frontier.
