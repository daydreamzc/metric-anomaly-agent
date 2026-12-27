"""Compare single-investigator and investigator/reviewer paths through HTTP and real MCP.

Default model decisions are scripted fixtures. --live uses the configured external LLM.
"""
import argparse
import json
from pathlib import Path
from uuid import uuid4

from fastapi.testclient import TestClient

from evaluate import CASES, ScriptedModel
from metric_agent.api import create_app


class ReviewFixture(ScriptedModel):
    async def plan(self, instruction, context, tools):
        if not instruction.startswith("METRIC_REVIEWER"):
            return await super().plan(instruction, context, tools)
        audit = json.loads(context)["verification"]
        if audit is None:
            name, args = "verify_claim", {}
        elif audit["status"] == "verified":
            name, args = "approve", {"verification_id": audit["verification_id"]}
        else:
            name, args = "request_recheck", {"reason": audit["detail"]}
        return {"tool": name, "arguments": args, "transport": "scripted"}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", help="Send investigation data to the configured model provider")
    parser.add_argument("--case", choices=CASES, action="append")
    parser.add_argument("--retrieval", choices=("bm25", "vector", "hybrid"), default="hybrid")
    parser.add_argument("--data-dir", type=Path, default=Path(__file__).resolve().parent / ".data")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if args.output.exists():
        parser.error("Choose a new output file")
    rows = []
    with TestClient(create_app(args.data_dir, model=None if args.live else ReviewFixture())) as client:
        for case in args.case or ["standard", "known_runtime", "known_file", "missing", "cache"]:
            scenario, question, cause = CASES[case]
            for team in (False, True):
                response = client.post("/chat", json={"session_id": uuid4().hex, "scenario": scenario,
                                                      "question": question, "mode": "agent", "team": team,
                                                      "retrieval": args.retrieval})
                response.raise_for_status()
                result = response.json()
                passed = result["status"] == ("confirmed" if cause else "insufficient_evidence") and result["cause"] == cause
                if team and cause:
                    passed = passed and result["review"]["status"] == "approved"
                rows.append({"case": case, "team": team, "passed": passed, **result})
                print(case, "team" if team else "single", passed, result["model_calls"], result["elapsed_ms"], flush=True)
    output = {"evaluation": "live_llm" if args.live else "scripted_decisions_real_mcp",
              "notes": "Default run validates routing and evidence gates, not natural model competence. Retrieval metadata states any fallback.",
              "summary": {"passed": sum(row["passed"] for row in rows), "total": len(rows)}, "runs": rows}
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with args.output.open("x", encoding="utf-8") as file:
        json.dump(output, file, ensure_ascii=False, indent=2)
    if not all(row["passed"] for row in rows):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
