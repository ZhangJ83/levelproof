#if UNITY_2019_4_OR_NEWER || LEVELPROOF_PORTABLE_CONTROL
using System;

namespace LevelProof.UnityPort
{
    [Serializable] public sealed class CaseCatalog { public HostedCase[] cases; }

    [Serializable]
    public sealed class HostedCase
    {
        public string case_id;
        public string level_sha256;
        public string godot_pck_sha256;
        public int width, height, initial_energy, max_energy, max_steps, base_move_cost;
        public int[] start, goal;
        public HostedTile[] tiles;
        public HostedEntity[] entities;
        public HostedZoneCell[] zone_cells;

        public GridLevel Grid()
        {
            return new GridLevel {
                width = width, height = height, tiles = Array.ConvertAll(tiles, x => x.Grid()),
                entities = Array.ConvertAll(entities, x => x.Grid()), rules = new LevelRules {
                    start = start, goal = goal, initial_energy = initial_energy, max_energy = max_energy,
                    max_steps = max_steps, base_move_cost = base_move_cost
                }
            };
        }
    }

    [Serializable]
    public sealed class HostedTile
    {
        public int x, y, move_cost;
        public bool has_move_cost;
        public string type, allow_dir;
        public LevelTile Grid() { return new LevelTile {
            x = x, y = y, type = type, move_cost = has_move_cost ? (int?)move_cost : null, allow_dir = allow_dir
        }; }
    }

    [Serializable]
    public sealed class HostedEntity
    {
        public int x, y, amount;
        public string id, type, key_id;
        public LevelEntity Grid() { return new LevelEntity { x = x, y = y, amount = amount, id = id, type = type, key_id = key_id }; }
    }

    [Serializable]
    public sealed class HostedZoneCell { public string zone; public int x, y; }
}
#endif
