from __future__ import annotations
from enum import Enum
from typing import Any, Literal, Optional
from pydantic import BaseModel, ConfigDict, Field, model_serializer, model_validator

PREDICATE_SCHEMA_VERSION = '2.0'
VERIFIER_ENGINE_VERSION = 'grid-engine-0.2.0'


class SearchStatus(str, Enum):
    SAT = "SAT"
    UNSAT = "UNSAT"
    UNKNOWN = "UNKNOWN"


class Tile(BaseModel):
    x: int
    y: int
    type: Literal["floor", "wall", "bridge", "one_way", "swamp"] = "floor"
    move_cost: Optional[int] = None
    allow_dir: Optional[Literal["N", "S", "E", "W"]] = None


class Entity(BaseModel):
    id: str
    type: Literal["energy_pack", "key", "door"]
    x: int
    y: int
    amount: Optional[int] = None   # energy_pack
    key_id: Optional[str] = None   # key / door

    chance_percent: int | None = Field(default=None, strict=True, ge=0, le=100)

    @model_validator(mode="after")
    def validate_chance(self):
        if self.chance_percent is not None and self.type != "energy_pack":
            raise ValueError("Only energy packs can declare a seeded spawn chance.")
        return self

    @model_serializer(mode="wrap")
    def serialize(self, handler):
        fields = handler(self)
        if self.chance_percent is None:
            fields.pop("chance_percent", None)
        return fields


class Rules(BaseModel):
    start: tuple[int, int]
    goal: tuple[int, int]
    initial_energy: int
    max_energy: int = 12
    max_steps: int = 25
    base_move_cost: int = 1


class Level(BaseModel):
    level_id: str
    name: str
    width: int
    height: int
    random_seed: int = 42
    rules: Rules
    tiles: list[Tile] = Field(default_factory=list)
    entities: list[Entity] = Field(default_factory=list)
    zones: dict[str, list[tuple[int, int]]] = Field(default_factory=dict)


class ConstraintLock(BaseModel):
    type: Literal["immutable_tile_behavior", "no_compensate_adjacent"]
    x: int
    y: int
    radius: int = Field(default=1, ge=0)


class Predicate(BaseModel):
    schema_version: Literal["1.0", "2.0"] = PREDICATE_SCHEMA_VERSION
    type: Literal[
        "solvable", "locked_fields", "max_edit_cost", "must_pass_zone",
        "exists_pass_zone", "all_win_pass_zone", "only_pass_zone",
        "ordered_pass", "joint_pass_zones", "require_distinct_routes", "route_budget_guard",
    ]
    quantifier: Literal["exists", "all_winning"] = "all_winning"
    paths: list[str] = Field(default_factory=list)
    constraint_locks: list[ConstraintLock] = Field(default_factory=list)
    zone: str | None = None
    zones: list[str] = Field(default_factory=list)
    sequence: list[str] = Field(default_factory=list)
    isolation_mode: Literal["zone_exclusive", "edge_disjoint", "supply_independent"] = "zone_exclusive"
    zone_a: str | None = None
    zone_b: str | None = None
    budget: int | None = Field(default=None, ge=0)
    min_steps: int | None = Field(default=None, ge=0)
    max_steps: int | None = Field(default=None, ge=0)
    max_remaining_energy: int | None = Field(default=None, ge=0)

    @model_validator(mode="before")
    @classmethod
    def legacy_version(cls, data):
        if isinstance(data, dict) and data.get("type") == "must_pass_zone":
            if data.get("schema_version", "1.0") != "1.0":
                raise ValueError("must_pass_zone is a legacy 1.0 predicate")
            return {**data, "schema_version": "1.0", "quantifier": "exists"}
        return data

    @model_validator(mode="after")
    def validate_parameters(self):
        if self.type in {"exists_pass_zone", "must_pass_zone", "all_win_pass_zone", "only_pass_zone"} and not self.zone:
            raise ValueError("A zone is required")
        if self.type == "ordered_pass" and (not self.sequence or not all(self.sequence)):
            raise ValueError("An ordered sequence is required")
        if self.type == "joint_pass_zones" and (len(set(self.zones)) < 2 or not all(self.zones)):
            raise ValueError("At least two distinct zones are required")
        if self.type == "require_distinct_routes" and (not self.zone_a or not self.zone_b or self.zone_a == self.zone_b):
            raise ValueError("Two distinct route zones are required")
        if self.type == "max_edit_cost" and self.budget is None:
            raise ValueError("An edit budget is required")
        if self.type == "route_budget_guard":
            if all(value is None for value in (self.min_steps, self.max_steps, self.max_remaining_energy)):
                raise ValueError("At least one route bound is required")
            if self.min_steps is not None and self.max_steps is not None and self.min_steps > self.max_steps:
                raise ValueError("min_steps must be at most max_steps")
        return self

    def referenced_zones(self) -> list[str]:
        if self.type == "ordered_pass":
            return self.sequence
        if self.type == "joint_pass_zones":
            return self.zones
        if self.type == "require_distinct_routes":
            return [self.zone_a, self.zone_b]
        return [self.zone] if self.zone else []


class ConfirmedRepairPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    level: Level
    predicates: list[Predicate] = Field(min_length=1, max_length=12)
    intent: str = Field(min_length=1, max_length=500)
    max_nodes: int = Field(strict=True, ge=0, le=150_000)


class PatchOp(BaseModel):
    op: Literal[
        "set_tile",
        "set_tile_cost",
        "add_entity",
        "remove_entity",
        "move_entity",
        "set_rule",
    ]
    x: Optional[int] = None
    y: Optional[int] = None
    tile_type: Optional[Literal["floor", "wall", "bridge", "one_way", "swamp"]] = None
    move_cost: Optional[int] = None
    allow_dir: Optional[Literal["N", "S", "E", "W"]] = None
    entity: Optional[Entity] = None
    entity_id: Optional[str] = None
    to_x: Optional[int] = None
    to_y: Optional[int] = None
    field: Optional[Literal["initial_energy", "max_steps"]] = None
    value: Optional[int] = None

    @property
    def edit_cost(self) -> int:
        return 2 if self.op == "set_rule" else 1


class PatchProposal(BaseModel):
    rationale: str
    base_level_sha256: str | None = Field(default=None, pattern=r'^[0-9a-f]{64}$')
    operations: list[PatchOp] = Field(default_factory=list)


class FailureEvent(BaseModel):
    step: int
    from_coord: tuple[int, int]
    attempted_action: str
    to_coord: tuple[int, int]
    reason: str


class SearchResult(BaseModel):
    status: SearchStatus
    expanded_nodes: int
    max_nodes: int
    actions: list[str] = Field(default_factory=list)
    coords: list[tuple[int, int]] = Field(default_factory=list)
    diagnostic: str = ""
    terminal_failure_event: FailureEvent | None = None
    blocked_at: Optional[tuple[int, int]] = None


class PredicateReport(BaseModel):
    predicate: Predicate
    passed: bool
    status: SearchStatus
    diagnostic: str
    evidence_kind: Literal["WIN_WITNESS", "BYPASS_COUNTEREXAMPLE", "DEADLOCK_BLOCKED", "UNKNOWN_EXHAUSTED", "CONSTRAINT_CHECK"] = "CONSTRAINT_CHECK"
    terminal_failure_event: FailureEvent | None = None
    witness_actions: list[str] = Field(default_factory=list)
    witness_coords: list[tuple[int, int]] = Field(default_factory=list)
    secondary_actions: list[str] = Field(default_factory=list)
    secondary_coords: list[tuple[int, int]] = Field(default_factory=list)
    escape_actions: list[str] = Field(default_factory=list)
    escape_coords: list[tuple[int, int]] = Field(default_factory=list)


class ReproBundle(BaseModel):
    model_config = ConfigDict(protected_namespaces=('model_validate', 'model_dump'))

    bundle_version: str = "1.0"
    verifier_engine_version: str | None = None
    predicate_schema_version: str | None = None
    build_id: str = "abstract-only"
    model_identity: dict[str, Any] | None = None
    base_level_sha256: str | None = None
    patched_level_sha256: str | None = None
    patch_applied: PatchProposal | None = None
    blast_radius_summary: dict[str, Any] | None = None
    warnings: list[str] = Field(default_factory=list)
    level_id: str
    random_seed: int
    initial_state: dict[str, Any]
    search_budget: dict[str, int]
    overall_passed: bool
    overall_status: str = "FAIL_DEADLOCK"
    predicate_results: list[PredicateReport]
