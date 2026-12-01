using System;
using System.Globalization;
using System.Text;

namespace LevelProof.UnityPort
{
    public static class SnapshotJsonWriter
    {
        public static string Write(StateSnapshot state)
        {
            var json = new StringBuilder();
            json.Append("{\"step\":").Append(Number(state.step)).Append(",\"action\":");
            AppendString(json, state.action);
            json.Append(",\"pos\":[").Append(Number(state.pos[0])).Append(',').Append(Number(state.pos[1]));
            json.Append("],\"energy\":").Append(Number(state.energy));
            json.Append(",\"goal_reached\":").Append(state.goal_reached ? "true" : "false");
            json.Append(",\"blocked_reason\":");
            AppendString(json, state.blocked_reason);
            AppendArray(json, "keys", state.keys);
            AppendArray(json, "pickups", state.pickups);
            AppendArray(json, "opened_doors", state.opened_doors);
            return json.Append('}').ToString();
        }

        private static string Number(int value) { return value.ToString(CultureInfo.InvariantCulture); }

        private static void AppendArray(StringBuilder json, string name, string[] values)
        {
            json.Append(",\"").Append(name).Append("\":[");
            for (int index = 0; index < values.Length; index++)
            {
                if (index > 0)
                    json.Append(',');
                AppendString(json, values[index]);
            }
            json.Append(']');
        }

        private static void AppendString(StringBuilder json, string value)
        {
            if (value == null) { json.Append("null"); return; }
            json.Append('"');
            foreach (char character in value)
            {
                if (character == '"' || character == '\\')
                    json.Append('\\').Append(character);
                else if (character < ' ')
                    json.Append("\\u").Append(((int)character).ToString("x4", CultureInfo.InvariantCulture));
                else
                    json.Append(character);
            }
            json.Append('"');
        }
    }
}
