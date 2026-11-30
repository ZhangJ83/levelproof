"""Archive actual model intent compilation and deterministic repair results."""
import json
import os
from pathlib import Path

from openai import OpenAIError

from app import agent_request
from benchmark import INTENTS, run


def main():
    outputs = {"model": os.environ["LLM_MODEL"], "cases": {}}
    cases = {
        "lower_only": (INTENTS["lower_only"], "only_pass_zone"),
        "both": (INTENTS["both"], "require_distinct_routes"),
        "one_way": ("保留东侧单向门，打通西侧密道让玩家拿到红钥匙后必须经西侧密道返回开红门通关。", "only_pass_zone"),
    }
    evidence = Path("submission/levelproof-live-smoke.json")
    for mode, (intent, expected_pred) in cases.items():
        request = {"mode": mode, "cost": 2, "intent": intent}
        try:
            compiled = agent_request("/api/compile", request)
            result = agent_request("/api/repair", request | compiled)
            matches = any(p["type"] == expected_pred for p in compiled["predicates"])
            outputs["cases"][mode] = {"compiled": compiled, "result": result, "expected_predicate": matches}
        except (ValueError, RuntimeError, OpenAIError) as error:
            outputs["cases"][mode] = {"error": str(error)}
        print(mode, bool(outputs["cases"][mode].get("result", {}).get("agent_success")), flush=True)
        evidence.write_text(json.dumps(outputs, ensure_ascii=False, indent=2), encoding="utf8")

    outputs["benchmark"] = run(live=True)
    evidence.write_text(json.dumps(outputs, ensure_ascii=False, indent=2), encoding="utf8")
    return int(
        not all(
            case.get("expected_predicate") and case.get("result", {}).get("agent_success")
            for case in outputs["cases"].values()
        )
    )


if __name__ == "__main__":
    raise SystemExit(main())
