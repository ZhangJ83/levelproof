using System;
using System.Collections.Generic;

namespace LevelProof.UnityPort
{
    public sealed class LevelRules
    {
        public int[] start;
        public int[] goal;
        public int initial_energy;
        public int max_energy;
        public int max_steps;
        public int base_move_cost;
    }

    public sealed class LevelTile
    {
        public int x;
        public int y;
        public string type;
        public int? move_cost;
        public string allow_dir;
    }

    public sealed class LevelEntity
    {
        public int x;
        public int y;
        public string id;
        public string type;
        public int? amount;
        public string key_id;
    }

    public sealed class GridLevel
    {
        public int width;
        public int height;
        public LevelRules rules;
        public LevelTile[] tiles;
        public LevelEntity[] entities;
    }

    public sealed class StateSnapshot
    {
        public int step;
        public string action;
        public int[] pos;
        public int energy;
        public bool goal_reached;
        public string blocked_reason;
        public string[] keys;
        public string[] pickups;
        public string[] opened_doors;
    }

    // Coordinates stay in registered Godot grid space. A Unity view should map them when drawing.
    public sealed class GridSimulation
    {
        private readonly GridLevel level;
        private readonly Dictionary<int, LevelTile> tiles = new Dictionary<int, LevelTile>();
        private readonly Dictionary<int, LevelEntity> entities = new Dictionary<int, LevelEntity>();
        private readonly SortedSet<string> keys = new SortedSet<string>(StringComparer.Ordinal);
        private readonly SortedSet<string> pickups = new SortedSet<string>(StringComparer.Ordinal);
        private readonly SortedSet<string> openedDoors = new SortedSet<string>(StringComparer.Ordinal);
        private int x;
        private int y;
        private int energy;
        private int moves;
        private bool GoalReached { get { return x == level.rules.goal[0] && y == level.rules.goal[1]; } }

        public GridSimulation(GridLevel level)
        {
            this.level = level;
            foreach (var tile in level.tiles)
                tiles.Add(Cell(tile.x, tile.y), tile);
            foreach (var entity in level.entities)
                entities.Add(Cell(entity.x, entity.y), entity);
            Reset();
        }

        public StateSnapshot Reset()
        {
            x = level.rules.start[0];
            y = level.rules.start[1];
            energy = Math.Min(level.rules.initial_energy, level.rules.max_energy);
            moves = 0;
            keys.Clear();
            pickups.Clear();
            openedDoors.Clear();
            Collect();
            return Snapshot(0, null, null);
        }

        public StateSnapshot Move(int step, string action)
        {
            int nextX = x;
            int nextY = y;
            switch (action)
            {
                case "N": nextY--; break;
                case "S": nextY++; break;
                case "E": nextX++; break;
                case "W": nextX--; break;
                default: throw new ArgumentException("Expected a cardinal direction.", "action");
            }

            string blocked = BlockedReason(nextX, nextY, action);
            if (blocked == null)
            {
                energy -= MoveCost(nextX, nextY);
                x = nextX;
                y = nextY;
                moves++;
                Collect();
            }
            return Snapshot(step, action, blocked);
        }

        private int Cell(int gridX, int gridY)
        {
            return gridY * level.width + gridX;
        }

        private int MoveCost(int gridX, int gridY)
        {
            LevelTile tile;
            return tiles.TryGetValue(Cell(gridX, gridY), out tile) && tile.move_cost >= 0
                ? tile.move_cost.Value : level.rules.base_move_cost;
        }

        private string BlockedReason(int nextX, int nextY, string action)
        {
            if (GoalReached)
                return "goal_reached";
            if (moves >= level.rules.max_steps)
                return "step_limit";
            if (nextX < 0 || nextY < 0 || nextX >= level.width || nextY >= level.height)
                return "out_of_bounds";

            int cell = Cell(nextX, nextY);
            LevelTile tile;
            if (tiles.TryGetValue(cell, out tile))
            {
                if (tile.type == "wall")
                    return "wall";
                if (tile.type == "one_way" && tile.allow_dir != action)
                    return "one_way_blocked(allow=" + tile.allow_dir + ")";
            }
            LevelEntity entity;
            if (entities.TryGetValue(cell, out entity) && entity.type == "door" && !keys.Contains(entity.key_id))
                return "locked_door(need_key=" + entity.key_id + ")";

            int cost = MoveCost(nextX, nextY);
            if (energy < cost)
                return string.Format(System.Globalization.CultureInfo.InvariantCulture,
                    "insufficient_energy(have={0},need={1},at=({2},{3}))", energy, cost, nextX, nextY);
            return null;
        }

        private void Collect()
        {
            LevelEntity entity;
            if (!entities.TryGetValue(Cell(x, y), out entity))
                return;
            if (entity.type == "key")
                keys.Add(entity.key_id);
            else if (entity.type == "energy_pack" && pickups.Add(entity.id))
                energy = Math.Min(level.rules.max_energy, energy + (entity.amount ?? 0));
            else if (entity.type == "door")
                openedDoors.Add(entity.id);
        }

        private StateSnapshot Snapshot(int step, string action, string blocked)
        {
            return new StateSnapshot {
                step = step, action = action, pos = new[] { x, y }, energy = energy,
                goal_reached = GoalReached, blocked_reason = blocked,
                keys = new List<string>(keys).ToArray(), pickups = new List<string>(pickups).ToArray(),
                opened_doors = new List<string>(openedDoors).ToArray()
            };
        }
    }
}
