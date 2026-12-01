from __future__ import annotations
from dataclasses import dataclass, replace
import random
from typing import Any, Optional
from core.schema import Entity, Level, Tile

DIRS: dict[str, tuple[int, int]] = {
    "N": (0, -1),
    "S": (0, 1),
    "W": (-1, 0),
    "E": (1, 0),
}


@dataclass(frozen=True)
class CanonicalState:
    x: int
    y: int
    energy: int
    pickup_mask: int
    key_mask: int
    zone_mask: int
    seq_stage: int = 0


class GridEngine:
    """确定性无头仿真引擎，同一 (level, random_seed, action_sequence) 100% 可复现。"""

    def __init__(self, level: Level, tracked_zones: list[str] | None = None, sequence: list[str] | None = None):
        self.sequence = sequence or []
        self.level = level
        self.rng = random.Random(level.random_seed)
        self.tile_map: dict[tuple[int, int], Tile] = {(t.x, t.y): t for t in level.tiles}

        self.pickups: list[Entity] = [e for e in level.entities if e.type == "energy_pack"]
        self.pickup_ids: list[str] = [e.id for e in self.pickups]
        # Sample each configured entity once. Search branches and route replay
        # share this seed assignment, regardless of their visitation order.
        self.seeded_pickup_outcomes = {
            item.id: self.rng.randrange(100) < item.chance_percent
            for item in sorted(self.pickups, key=lambda entity: entity.id)
            if item.chance_percent is not None
        }
        self.pickup_at: dict[tuple[int, int], tuple[int, Entity]] = {
            (e.x, e.y): (idx, e) for idx, e in enumerate(self.pickups)
            if self.seeded_pickup_outcomes.get(e.id, True)
        }

        self.keys: list[Entity] = [e for e in level.entities if e.type == "key"]
        key_ids = sorted({e.key_id for e in self.keys if e.key_id})
        self.key_ids: list[str] = key_ids
        self.key_bit: dict[str, int] = {kid: i for i, kid in enumerate(key_ids)}
        self.key_at: dict[tuple[int, int], int] = {
            (e.x, e.y): self.key_bit[e.key_id] for e in self.keys if e.key_id
        }

        self.door_at: dict[tuple[int, int], str] = {
            (e.x, e.y): e.key_id for e in level.entities if e.type == "door" and e.key_id
        }

        self.tracked_zones = tracked_zones or []
        self.zone_bit: dict[str, int] = {z: i for i, z in enumerate(self.tracked_zones)}
        self.cell_zone_mask: dict[tuple[int, int], int] = {}
        for z_name, idx in self.zone_bit.items():
            for coord in level.zones.get(z_name, []):
                self.cell_zone_mask[coord] = self.cell_zone_mask.get(coord, 0) | (1 << idx)

        # 全量区域反查表（用于 forbidden_zones 检查）
        self.cell_all_zones: dict[tuple[int, int], set[str]] = {}
        for z_name, coords in level.zones.items():
            for coord in coords:
                self.cell_all_zones.setdefault(coord, set()).add(z_name)

    def _advance_sequence(self, state: CanonicalState) -> CanonicalState:
        stage = state.seq_stage
        if stage < len(self.sequence) and self.sequence[stage] in self.cell_all_zones.get((state.x, state.y), ()):
            return replace(state, seq_stage=stage + 1)
        return state

    def initial_state(self) -> CanonicalState:
        sx, sy = self.level.rules.start
        z_mask = self.cell_zone_mask.get((sx, sy), 0)
        p_mask = 0
        k_mask = 0
        energy = min(self.level.rules.initial_energy, self.level.rules.max_energy)
        if (sx, sy) in self.pickup_at:
            idx, ent = self.pickup_at[(sx, sy)]
            p_mask |= 1 << idx
            energy = min(self.level.rules.max_energy, energy + (ent.amount or 0))
        if (sx, sy) in self.key_at:
            k_mask |= 1 << self.key_at[(sx, sy)]
        return self._advance_sequence(CanonicalState(sx, sy, energy, p_mask, k_mask, z_mask))

    def decode_state(self, state: CanonicalState) -> dict[str, Any]:
        """Convert canonical bitmasks into human-readable state fields."""
        keys = [kid for i, kid in enumerate(self.key_ids) if state.key_mask & (1 << i)]
        pickups = [pid for i, pid in enumerate(self.pickup_ids) if state.pickup_mask & (1 << i)]
        return {
            "x": state.x,
            "y": state.y,
            "energy": state.energy,
            "keys": keys,
            "pickups": pickups,
            "pickup_mask": state.pickup_mask,
            "key_mask": state.key_mask,
        }

    def step(
        self,
        state: CanonicalState,
        action: str,
        forbidden_zones: set[str] | None = None,
    ) -> tuple[Optional[CanonicalState], Optional[str]]:
        dx, dy = DIRS[action]
        nx, ny = state.x + dx, state.y + dy
        if not (0 <= nx < self.level.width and 0 <= ny < self.level.height):
            return None, "out_of_bounds"

        if forbidden_zones and (self.cell_all_zones.get((nx, ny), set()) & forbidden_zones):
            return None, "forbidden_zone"

        tile = self.tile_map.get((nx, ny))
        if tile:
            if tile.type == "wall":
                return None, "wall"
            if tile.type == "one_way" and tile.allow_dir and action != tile.allow_dir:
                return None, f"one_way_blocked(allow={tile.allow_dir})"

        if (nx, ny) in self.door_at:
            req_key = self.door_at[(nx, ny)]
            bit = self.key_bit.get(req_key)
            if bit is None or not (state.key_mask & (1 << bit)):
                return None, f"locked_door(need_key={req_key})"

        cost = (
            tile.move_cost
            if (tile and tile.move_cost is not None)
            else self.level.rules.base_move_cost
        )
        if state.energy < cost:
            return None, f"insufficient_energy(have={state.energy},need={cost},at=({nx},{ny}))"

        new_energy = state.energy - cost
        new_pmask = state.pickup_mask
        new_kmask = state.key_mask
        new_zmask = state.zone_mask | self.cell_zone_mask.get((nx, ny), 0)

        if (nx, ny) in self.pickup_at:
            idx, ent = self.pickup_at[(nx, ny)]
            if not (new_pmask & (1 << idx)):
                new_pmask |= 1 << idx
                new_energy = min(self.level.rules.max_energy, new_energy + (ent.amount or 0))

        if (nx, ny) in self.key_at:
            new_kmask |= 1 << self.key_at[(nx, ny)]

        next_state = CanonicalState(nx, ny, new_energy, new_pmask, new_kmask, new_zmask, state.seq_stage)
        return self._advance_sequence(next_state), None

    def replay(self, actions: list[str]) -> list[dict[str, Any]]:
        """用于前端回放与 Track C 复现校验。"""
        state = self.initial_state()
        trace: list[dict[str, Any]] = [{"step": 0, **self.decode_state(state), "error": None}]
        for i, act in enumerate(actions, 1):
            nxt, err = self.step(state, act)
            if nxt is None:
                trace.append({"step": i, "action": act, **self.decode_state(state), "error": err})
                break
            state = nxt
            trace.append({"step": i, "action": act, **self.decode_state(state), "error": None})
        return trace
