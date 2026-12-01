#if UNITY_EDITOR
using System;
using System.Linq;
using UnityEditor;
using UnityEditor.SceneManagement;
using UnityEngine;

namespace LevelProof.UnityPort
{
    public static class LevelProofSceneInstaller
    {
        private const string GeneratedFolder = "Assets/LevelProofGenerated";
        private static readonly string[] Tags =
        {
            "LevelProofHost", "LevelProofCell", "LevelProofEntity", "LevelProofZone", "LevelProofGoal", "LevelProofPlayer"
        };

        [MenuItem("Tools/LevelProof/Create Comparison Host")]
        public static void CreateHost()
        {
            var matches = AssetDatabase.FindAssets("LevelProofCases t:TextAsset")
                .Select(AssetDatabase.GUIDToAssetPath)
                .Where(path => path.EndsWith("/LevelProofCases.json", StringComparison.Ordinal))
                .ToArray();
            if (matches.Length != 1)
                throw new InvalidOperationException("Import exactly one LevelProofCases.json with the adapter.");
            var catalogAsset = AssetDatabase.LoadAssetAtPath<TextAsset>(matches[0]);
            var data = JsonUtility.FromJson<CaseCatalog>(catalogAsset.text);
            if (data?.cases == null || data.cases.Length == 0)
                throw new InvalidOperationException("The LevelProof catalog is empty.");
            if (!EditorSceneManager.SaveCurrentModifiedScenesIfUserWantsTo())
                return;
            AddTags();
            if (!AssetDatabase.IsValidFolder(GeneratedFolder))
                AssetDatabase.CreateFolder("Assets", "LevelProofGenerated");
            string path = AssetDatabase.GenerateUniqueAssetPath(GeneratedFolder + "/LevelProofComparison.unity");
            var scene = EditorSceneManager.NewScene(NewSceneSetup.EmptyScene, NewSceneMode.Single);
            var host = new GameObject("LevelProofHost");
            host.tag = "LevelProofHost";
            var bridge = host.AddComponent<LevelProofHost>();
            bridge.catalogAsset = catalogAsset;
            bridge.startupCase = data.cases[0].case_id;

            var camera = new GameObject("LevelProofCamera").AddComponent<Camera>();
            camera.tag = "MainCamera";
            camera.orthographic = true;
            camera.clearFlags = CameraClearFlags.SolidColor;
            camera.backgroundColor = new Color(.1f, .13f, .18f);
            camera.transform.rotation = Quaternion.Euler(90, 0, 0);
            bridge.stageCamera = camera;

            var light = new GameObject("LevelProofSun").AddComponent<Light>();
            light.type = LightType.Directional;
            light.intensity = 1.25f;
            light.transform.rotation = Quaternion.Euler(55, -30, 0);
            if (!EditorSceneManager.SaveScene(scene, path))
                throw new InvalidOperationException("Unity could not save the LevelProof comparison scene.");
            EditorBuildSettings.scenes = EditorBuildSettings.scenes
                .Concat(new[] { new EditorBuildSettingsScene(path, true) }).ToArray();
            Selection.activeGameObject = host;
            Debug.Log($"LevelProof host created at {path}. Catalog contains {data.cases.Length} cases.");
        }

        private static void AddTags()
        {
            var assets = AssetDatabase.LoadAllAssetsAtPath("ProjectSettings/TagManager.asset");
            var manager = new SerializedObject(assets[0]);
            var tags = manager.FindProperty("tags");
            foreach (string name in Tags)
            {
                bool exists = Enumerable.Range(0, tags.arraySize)
                    .Any(index => tags.GetArrayElementAtIndex(index).stringValue == name);
                if (exists)
                    continue;
                int slot = tags.arraySize;
                tags.InsertArrayElementAtIndex(slot);
                tags.GetArrayElementAtIndex(slot).stringValue = name;
            }
            manager.ApplyModifiedProperties();
            AssetDatabase.SaveAssets();
        }
    }
}
#endif
