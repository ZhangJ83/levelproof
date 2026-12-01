#if UNITY_2019_4_OR_NEWER
using UnityEngine;

namespace LevelProof.UnityPort
{
    public sealed class LevelProofObjectMetadata : MonoBehaviour
    {
        public string caseId;
        public string objectId;
        public string kind;
        public string zone;
        public string keyId;
        public string allowedDirection;
        public int gridX;
        public int gridY;
        public int moveCost;
    }
}
#endif
