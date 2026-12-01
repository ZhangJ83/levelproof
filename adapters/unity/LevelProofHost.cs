#if UNITY_2019_4_OR_NEWER
using System;
using System.Collections.Generic;
using UnityEngine;

namespace LevelProof.UnityPort
{
    public sealed class LevelProofHost : MonoBehaviour
    {
        public TextAsset catalogAsset;
        public Camera stageCamera;
        public string startupCase;
        public bool acceptKeyboard = true;
        private CaseCatalog catalog;
        private HostedCase selected;
        private GridSimulation simulation;
        private StateSnapshot state;
        private Transform board;
        private Transform player;
        private MaterialPropertyBlock tint;
        private readonly Dictionary<string, GameObject> collectibles = new Dictionary<string, GameObject>();
        private readonly Dictionary<string, GameObject> doors = new Dictionary<string, GameObject>();

        public string CaseId => selected?.case_id;
        public string LevelSha256 => selected?.level_sha256;
        public string GodotPckSha256 => selected?.godot_pck_sha256;
        public int CurrentX => state.pos[0];
        public int CurrentY => state.pos[1];
        public int CurrentEnergy => state.energy;
        public int CurrentStep => state.step;
        public bool GoalReached => state.goal_reached;
        public string BlockedReason => state.blocked_reason;
        public string StateJson => SnapshotJson();
        public string[] Keys => (string[])state.keys.Clone();
        public string[] Pickups => (string[])state.pickups.Clone();
        public string[] OpenedDoors => (string[])state.opened_doors.Clone();

        private void Start()
        {
            EnsureCatalog();
            string caseId = string.IsNullOrEmpty(startupCase) ? catalog.cases[0].case_id : startupCase;
            string[] args = Environment.GetCommandLineArgs();
            int index = Array.IndexOf(args, "--levelproof-case");
            if (index >= 0)
            {
                if (index + 1 == args.Length)
                    throw new ArgumentException("Missing case ID after --levelproof-case");
                caseId = args[index + 1];
            }
            LoadCase(caseId);
        }

        private void EnsureCatalog()
        {
            if (catalog != null)
                return;
            if (catalogAsset == null)
                throw new InvalidOperationException("Assign the LevelProof case catalog.");
            catalog = JsonUtility.FromJson<CaseCatalog>(catalogAsset.text);
            if (catalog?.cases == null || catalog.cases.Length == 0)
                throw new InvalidOperationException("The LevelProof catalog contains no cases.");
        }

        public void LoadCase(string caseId)
        {
            EnsureCatalog();
            var next = Array.Find(catalog.cases, item => item.case_id == caseId);
            if (next == null)
                throw new ArgumentException("Unknown LevelProof case.", nameof(caseId));
            var nextSimulation = new GridSimulation(next.Grid());
            if (board != null)
            {
                board.gameObject.SetActive(false);
                Destroy(board.gameObject);
            }
            selected = next;
            simulation = nextSimulation;
            DrawBoard();
            ResetLevel();
        }

        public void ResetLevel()
        {
            state = simulation.Reset();
            RefreshObjects();
        }

        public void Move(string direction)
        {
            state = simulation.Move(state.step + 1, direction);
            RefreshObjects();
        }

        public string SnapshotJson()
        {
            // Unity builds always emit explicit nulls for state fields via the portable serializer.
            return SnapshotJsonWriter.Write(state);
        }

        private void OnGUI()
        {
            if (state == null)
                return;
            var current = Event.current;
            if (acceptKeyboard && current.type == EventType.KeyDown)
            {
                string direction = null;
                switch (current.keyCode)
                {
                    case KeyCode.W: case KeyCode.UpArrow: direction = "N"; break;
                    case KeyCode.S: case KeyCode.DownArrow: direction = "S"; break;
                    case KeyCode.A: case KeyCode.LeftArrow: direction = "W"; break;
                    case KeyCode.D: case KeyCode.RightArrow: direction = "E"; break;
                    case KeyCode.R: ResetLevel(); current.Use(); break;
                }
                if (direction != null) { Move(direction); current.Use(); }
            }
            GUI.Label(new Rect(16, 12, 500, 24), CaseId + "   Energy " + CurrentEnergy + "   Input " + CurrentStep);
            GUI.Label(new Rect(16, 37, 540, 24), GoalReached ? "Goal reached" : BlockedReason ?? "WASD / arrows, R to reset");
        }

        private void DrawBoard()
        {
            tint = tint ?? new MaterialPropertyBlock();
            board = new GameObject("LevelProofBoard").transform;
            board.SetParent(transform, false);
            collectibles.Clear();
            doors.Clear();
            var tiles = new Dictionary<Vector2Int, HostedTile>();
            foreach (var tile in selected.tiles)
                tiles.Add(new Vector2Int(tile.x, tile.y), tile);
            for (int y = 0; y < selected.height; y++)
            for (int x = 0; x < selected.width; x++)
            {
                tiles.TryGetValue(new Vector2Int(x, y), out var tile);
                string kind = tile?.type ?? "floor";
                Color color = kind == "wall" ? new Color(.26f, .3f, .38f) :
                    kind == "one_way" ? new Color(.52f, .36f, .21f) :
                    kind == "bridge" ? new Color(.25f, .43f, .45f) : new Color(.2f, .24f, .28f);
                var cell = Marker($"LP_Cell_{x}_{y}", "LevelProofCell", kind, x, y, color, .95f, 0);
                cell.moveCost = tile != null && tile.has_move_cost ? tile.move_cost : selected.base_move_cost;
                cell.allowedDirection = tile?.allow_dir;
            }

            foreach (var area in selected.zone_cells)
            {
                var zone = Marker($"LP_Zone_{area.zone}_{area.x}_{area.y}", "LevelProofZone", "zone",
                    area.x, area.y, new Color(.17f, .47f, .47f), .78f, .12f);
                zone.zone = area.zone;
            }

            foreach (var entity in selected.entities)
            {
                var item = Marker("LP_Entity_" + entity.id, "LevelProofEntity", entity.type, entity.x, entity.y,
                    entity.type == "energy_pack" ? new Color(.25f, .79f, .48f) : new Color(.98f, .65f, .27f), .46f, .22f);
                item.objectId = entity.id;
                item.keyId = entity.key_id;
                if (entity.type == "door")
                    doors.Add(entity.id, item.gameObject);
                else
                    collectibles.Add(entity.type == "key" ? "key:" + entity.key_id : "pack:" + entity.id, item.gameObject);
            }
            Marker("LP_Goal", "LevelProofGoal", "goal", selected.goal[0], selected.goal[1], Color.cyan, .64f, .16f);
            player = Marker("LP_Player", "LevelProofPlayer", "player", selected.start[0], selected.start[1],
                Color.white, .5f, .42f).transform;
            if (stageCamera != null)
            {
                stageCamera.orthographicSize = Mathf.Max(selected.height * .5f, selected.width * .5f / stageCamera.aspect) + 1;
                stageCamera.transform.position = new Vector3((selected.width - 1) * .5f, 16, -(selected.height - 1) * .5f);
            }
        }

        private LevelProofObjectMetadata Marker(string label, string group, string kind, int x, int y, Color color,
                                                float size, float lift)
        {
            var item = GameObject.CreatePrimitive(PrimitiveType.Cube);
            item.name = label;
            item.tag = group;
            item.transform.SetParent(board, false);
            item.transform.localPosition = new Vector3(x, lift, -y);
            item.transform.localScale = new Vector3(size, .09f, size);
            tint.Clear();
            tint.SetColor("_Color", color);
            tint.SetColor("_BaseColor", color);
            item.GetComponent<Renderer>().SetPropertyBlock(tint);
            var metadata = item.AddComponent<LevelProofObjectMetadata>();
            metadata.caseId = CaseId;
            metadata.kind = kind;
            metadata.objectId = label;
            metadata.gridX = x;
            metadata.gridY = y;
            return metadata;
        }

        private void RefreshObjects()
        {
            player.localPosition = new Vector3(CurrentX, .42f, -CurrentY);
            var metadata = player.GetComponent<LevelProofObjectMetadata>();
            metadata.gridX = CurrentX;
            metadata.gridY = CurrentY;
            foreach (var entry in collectibles)
            {
                bool key = entry.Key.StartsWith("key:", StringComparison.Ordinal);
                entry.Value.SetActive(Array.IndexOf(key ? state.keys : state.pickups, entry.Key.Substring(key ? 4 : 5)) < 0);
            }
            foreach (var door in doors)
                door.Value.SetActive(Array.IndexOf(state.opened_doors, door.Key) < 0);
        }
    }
}
#endif
