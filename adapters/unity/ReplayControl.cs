#if !UNITY_2019_4_OR_NEWER
using System;
using System.Collections.Generic;
using System.IO;
using System.Text;
using System.Web.Script.Serialization;
using LevelProof.UnityPort;

public sealed class RunTrace
{
    public string[] actions { get; set; }
}

public sealed class Fixture
{
    public string @case { get; set; }
    public string level_sha256 { get; set; }
    public GridLevel level { get; set; }
    public Dictionary<string, RunTrace> traces { get; set; }
}

public static class ReplayControl
{
    public static int Main(string[] args)
    {
        if (args.Length != 2)
        {
            Console.Error.WriteLine("Usage: ReplayControl.exe <unpacked fixtures> <observations.json>");
            return 2;
        }
        var json = new JavaScriptSerializer { MaxJsonLength = int.MaxValue };
        var observations = new Dictionary<string, object>();
        foreach (string path in Directory.GetFiles(Path.Combine(args[0], "cases"), "*.json"))
        {
            var input = json.Deserialize<Fixture>(File.ReadAllText(path));
            var grid = new GridSimulation(input.level);
            var traces = new Dictionary<string, StateSnapshot[]>();
            foreach (var trace in input.traces)
            {
                var steps = new List<StateSnapshot> { grid.Reset() };
                foreach (string move in trace.Value.actions)
                    steps.Add(grid.Move(steps.Count, move));
                traces.Add(trace.Key, steps.ToArray());
            }
            observations.Add(input.@case, new { level_sha256 = input.level_sha256, traces = traces });
        }
        File.WriteAllText(args[1], json.Serialize(observations), new UTF8Encoding(false));
        return 0;
    }
}

#endif
