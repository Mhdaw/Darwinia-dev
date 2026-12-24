"""Public records exchanged between the evaluator, archive and agent harness."""
from datetime import datetime, timezone
from typing import Annotated, Any, Literal, Self
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, model_validator

Stage = Literal["smoke", "proxy", "full"]
Tier = Literal["frontier", "mid", "human"]
Track = Literal["directed", "mathematical", "seed", "crossover"]
Digest = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]
Identifier = Annotated[str, Field(pattern=r"^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$")]
Name = Annotated[str, Field(min_length=1)]
IslandName = Annotated[str, Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_.-]*$")]


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


def new_id() -> str:
    return str(uuid4())


class Record(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False, strict=True)


class ObjectiveSpec(Record):
    name: Name
    direction: Literal["maximize", "minimize"]
    primary: bool = False


class DescriptorSpec(Record):
    name: Name
    kind: Literal["categorical", "binned"]
    bins: list[float] | None = None

    @model_validator(mode="after")
    def check_bins(self) -> Self:
        if self.kind == "binned":
            if not self.bins or sorted(set(self.bins)) != self.bins:
                raise ValueError("Binned descriptors need strictly increasing edges")
        elif self.bins is not None:
            raise ValueError("Categorical descriptors cannot have bins")
        return self


class ProjectConfig(Record):
    project_name: Name
    eval_script: Name = "eval.py"
    eval_sha256: Digest | None = None
    objectives: list[ObjectiveSpec]
    descriptors: list[DescriptorSpec] = Field(default_factory=list)
    stage_timeouts_s: dict[Stage, int] = Field(
        default_factory=lambda: {"smoke": 10, "proxy": 60, "full": 600}
    )
    stagnation_window: int = Field(default=5, ge=1)
    min_improvement_pct: float = Field(default=0.0, ge=0)
    min_directed_weight: float = Field(default=0.25, ge=0, le=1)
    max_directed_weight: float = Field(default=0.80, ge=0, le=1)
    max_broker_workers: int = Field(default=1, ge=1)

    @property
    def primary(self) -> ObjectiveSpec:
        return next(obj for obj in self.objectives if obj.primary)

    @property
    def initial_directed_weight(self) -> float:
        return max(self.min_directed_weight, min(self.max_directed_weight, 0.70))

    @model_validator(mode="after")
    def check_config(self) -> Self:
        if sum(o.primary for o in self.objectives) != 1:
            raise ValueError("Exactly one objective must be primary")
        for group in (self.objectives, self.descriptors):
            if len({item.name for item in group}) != len(group):
                raise ValueError("Duplicate objective or descriptor name")
        if self.min_directed_weight > self.max_directed_weight:
            raise ValueError("Inverted weight bounds")
        if set(self.stage_timeouts_s) != {"smoke", "proxy", "full"} or min(self.stage_timeouts_s.values()) <= 0:
            raise ValueError("All three timeouts must be positive")
        return self


class EvalResult(Record):
    stage: Stage
    valid: bool
    metrics: dict[str, float]
    descriptors: dict[str, Any]
    diagnostics: dict[str, Any]
    failure_reason: str | None


class Candidate(Record):
    id: Identifier = Field(default_factory=new_id)
    code_sha256: Digest
    island: IslandName
    generation: int = Field(default=0, ge=0, le=10**9)  # Beyond this, a bundle could exhaust SQLite integers.
    track: Track = "directed"
    role: Name = "mutator"
    tier: Tier = "human"
    agent_id: Name = "local"
    worktree_branch: str | None = None
    parent_ids: list[Identifier] = Field(default_factory=list)
    hypothesis: str = ""
    mechanism_delta: str = ""
    stage_reached: Literal["none", "smoke", "proxy", "full"] = "none"
    valid: bool = False
    metrics: dict[str, float] = Field(default_factory=dict)
    descriptors: dict[str, Any] = Field(default_factory=dict)
    diagnostics: dict[str, Any] = Field(default_factory=dict)
    failure_reason: str | None = None
    created_at: str = Field(default_factory=now)

    @model_validator(mode="after")
    def check_parents(self) -> Self:
        if self.id in self.parent_ids or len(set(self.parent_ids)) != len(self.parent_ids):
            raise ValueError("Parents must be distinct and cannot include the child")
        return self


class TelemetryEvent(Record):
    event_id: Identifier = Field(default_factory=new_id)
    ts: str = Field(default_factory=now)
    event_type: Name
    island: IslandName | None = None
    agent_id: str | None = None
    role: str | None = None
    tier: Tier | None = None
    candidate_id: Identifier | None = None
    payload: dict[str, Any] = Field(default_factory=dict)
