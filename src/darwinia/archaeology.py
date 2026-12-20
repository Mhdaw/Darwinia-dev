"""Warm starts use the same immutable evaluator as every later submission."""


class Archaeology:
    def __init__(self, workspace):
        self.workspace = workspace

    def seed_legacy(self, path, island="island-legacy", hypothesis="Legacy baseline"):
        if island == "island-genesis":
            raise ValueError("Genesis cannot receive Legacy seeds")
        return self.workspace.submit(
            path, island=island, track="seed", role="seed", tier="human",
            agent_id="archaeology", hypothesis=hypothesis, stage="full",
        )
