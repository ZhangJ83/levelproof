from __future__ import annotations
from enum import Enum
from typing import Any, Literal, Optional
from pydantic import BaseModel, Field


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


class Predicate(BaseModel):
    type: Literal[
        "solvable",
        "locked_fields",
        "must_pass_zone",
        "only_pass_zone",
        "require_distinct_routes",
        "max_edit_cost",
    ]
    paths: list[str] = Field(default_factory=list)   # locked_fields
    zone: Optional[str] = None                       # must_pass_zone / only_pass_zone
    zone_a: Optional[str] = None                     # require_distinct_routes
    zone_b: Optional[str] = None                     # require_distinct_routes
    budget: Optional[int] = None                     # max_edit_cost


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
    operations: list[PatchOp] = Field(default_factory=list)


class SearchResult(BaseModel):
    status: SearchStatus
    expanded_nodes: int
    max_nodes: int
    actions: list[str] = Field(default_factory=list)
    coords: list[tuple[int, int]] = Field(default_factory=list)
    diagnostic: str = ""
    blocked_at: Optional[tuple[int, int]] = None


class PredicateReport(BaseModel):
    predicate: Predicate
    passed: bool
    status: SearchStatus
    diagnostic: str
    witness_actions: list[str] = Field(default_factory=list)
    witness_coords: list[tuple[int, int]] = Field(default_factory=list)
    secondary_actions: list[str] = Field(default_factory=list)
    secondary_coords: list[tuple[int, int]] = Field(default_factory=list)
    escape_actions: list[str] = Field(default_factory=list)
    escape_coords: list[tuple[int, int]] = Field(default_factory=list)


class ReproBundle(BaseModel):
    bundle_version: str = "1.0"
    level_id: str
    random_seed: int
    initial_state: dict[str, Any]
    search_budget: dict[str, int]
    overall_passed: bool
    overall_status: str = "FAIL_DEADLOCK"
    predicate_results: list[PredicateReport]
