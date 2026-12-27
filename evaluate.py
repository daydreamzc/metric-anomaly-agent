"""Run shared-input comparisons through the real /chat and MCP entry points."""

import argparse
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from fastapi.testclient import TestClient

from metric_agent.api import create_app

QUESTION = "2024-01-17 的运营总览和治理周报数字为什么对不上？"
DESCRIPTION = "2024-01-17 应急主管看掌握整座城市来件趋势的面板，社区会议看纳入范围内的明细，为什么数字对不上？"
CASES = {
    "standard": ("standard", QUESTION, "scope"),
    "known_runtime": ("worker_uses_old_version", QUESTION, "runtime_version"),
    "known_file": ("page_serves_previous_artifact", QUESTION, "previous_artifact"),
    "missing": ("artifact_link_missing", QUESTION, None),
    "cache": ("cache_indirection", QUESTION, "previous_artifact"),
    "description": ("standard", DESCRIPTION, "scope"),
}
MODES = ("rules", "hybrid", "linked_rules", "agent")


class ScriptedModel:
    """An explicit test double for the decision boundary, separate from live results."""

    async def choose(self, instruction, context, tool_name, properties):
        if tool_name == "select_reports":
            return {"report_ids": ["city-ops", "district-weekly"]}
        if tool_name == "answer_from_runbook":
            return {"answer": "查询缓存后，使用返回的文件 ID 查询交付来源。[KB-4]"}
        raise AssertionError(tool_name)

    async def plan(self, instruction, context, tools):
        lines = context.splitlines()
        header = json.loads(lines[0])
        details = header["investigation"]
        scope, day, question = details["scope"], header["day"], header["question"]
        facts = dict(json.loads(line.removeprefix("evidence ")) for line in lines if line.startswith("evidence "))
        available = {tool["function"]["name"]: tool["function"]["parameters"] for tool in tools}
        if "read_metric_evidence" in available:
            assert available["read_metric_evidence"]["properties"]["day"]["format"] == "date"
        if "lookup_nyc311_import_batch" in available:
            assert "run_id" in available["lookup_nyc311_import_batch"]["properties"]

        def action(name, **args):
            assert name in available
            return {"tool": name, "arguments": args, "transport": "scripted"}

        def read(report, kind, identifier=""):
            return action("read_metric_evidence", day=day, report_id=report, kind=kind, identifier=identifier)

        def stop(reason):
            return action("stop_investigation", reason=reason,
                          evidence_ids=[key for key, row in facts.items() if row is not None])

        if scope is None:
            if "哪张表" in question and "上轮待澄清请求" not in question:
                return action("ask_user", question="请提供需要比较的两张报表名称。")
            if "查手册" in question:
                intent = "knowledge"
            elif "本地导入" in question:
                intent = "batch"
            else:
                intent = {"2019-12-31": "source", "2024-01-15": "ingestion", "2024-01-16": "ingestion"}.get(day, "cross")
                if "筛选口径日报" in question:
                    intent = "filter"
            return action("set_investigation_scope", day=day, intent=intent,
                          report_ids=["city-ops", "district-weekly"] if intent == "cross" else [],
                          plan=["读取关联证据并重算"], hypotheses=["scope"] if intent == "cross" else [])
        intent = scope["intent"]
        if intent == "knowledge":
            return action("answer_from_runbook", answer="先查页面使用的缓存键。[KB-4]", evidence_ids=["KB-4"])
        if intent != "cross":
            original = next((key for key in facts if key.startswith(f"nyc311/{intent}")), None)
            if original is None:
                if intent == "batch":
                    run_id = next((word for word in question.split() if len(word) == 32 and word.isalnum()), "")
                    return action("lookup_nyc311_import_batch", day=day, run_id=run_id)
                return read("nyc311", intent)
            if not facts[original]:
                return stop("业务记录缺失，请提供有效日期或批次记录。")
            if "nyc311/replay" not in facts:
                return action("replay_metric", report_id="nyc311")
            result = facts["nyc311/replay"]
            if result["status"] != "confirmed":
                return stop(result["text"])
            return action("submit_finding", cause=result["cause"], evidence_ids=[original, "nyc311/replay"])
        if "页面优先" in question and "district-weekly/render" not in facts:
            return read("district-weekly", "render")
        for report in scope["report_ids"]:
            for kind in ("release", "report"):
                key = f"{report}/{kind}"
                if key not in facts:
                    return read(report, kind)
                if facts[key] is None:
                    return stop("报表或发布记录缺失。")
            if f"{report}/replay" not in facts:
                return action("replay_metric", report_id=report)
        report = "district-weekly"
        cause = "scope"
        if facts[f"{report}/replay"]["count"] != facts[f"{report}/report"]["reported_count"]:
            if details["hypotheses"][0]["cause"] == "scope":
                return action("update_hypotheses", hypotheses=["runtime_version", "previous_artifact"],
                              evidence_ids=[f"{report}/report", f"{report}/replay"])
            for kind in ("render", "execution"):
                if f"{report}/{kind}" not in facts:
                    return read(report, kind)
            page = facts[f"{report}/render"]
            cache = page.get("cache_key")
            artifact = page.get("served_artifact_id")
            if cache:
                key = f"{report}/cache/{cache}"
                if key not in facts:
                    return read(report, "cache", cache)
                artifact = facts[key]["artifact_id"]
            key = f"{report}/artifact/{artifact}"
            if key not in facts:
                return read(report, "artifact", artifact)
            if facts[key] is None:
                return stop(f"缺少交付文件 {artifact} 的来源。")
            cause = "runtime_version" if artifact == facts[f"{report}/execution"]["output_artifact_id"] else "previous_artifact"
        return action("submit_finding", cause=cause,
                      evidence_ids=[key for key, row in facts.items() if row is not None])


def compare(args):
    cases = args.case or (["cache", "description"] if args.live else list(CASES))
    with TemporaryDirectory(prefix="metric-compare-") as directory, TestClient(
        create_app(directory, model=None if args.live else ScriptedModel())
    ) as client:
        output = []
        for index, case in enumerate(cases):
            scenario, question, cause = CASES[case]
            modes = MODES if index % 2 == 0 else MODES[::-1]
            for mode in modes:
                response = client.post("/chat", json={"session_id": uuid4().hex, "scenario": scenario,
                                                      "question": question, "mode": mode})
                response.raise_for_status()
                row = response.json()
                expected = "insufficient_evidence" if cause is None else "confirmed"
                passed = row["status"] == expected and row["cause"] == cause and row["gap"] == 9157
                if case == "cache" and passed:
                    record_ids = {event["evidence_id"] for event in row["tool_trace"]}
                    passed = {"district-weekly/cache/GOV-REGION-V1", "district-weekly/artifact/FILE-197"} <= record_ids
                if case == "missing" and passed:
                    passed = any(event["evidence_id"] == "district-weekly/artifact/FILE-261" and event["status"] == "missing"
                                 for event in row["tool_trace"])
                if mode == "agent" and passed:
                    first_action = next((step["tool"] for step in row["decisions"] if step["status"] != "retry"), None)
                    passed = (first_action == "set_investigation_scope"
                              and any(event["transport"] == "Python" for event in row["tool_trace"]))
                result = {"case": case, "mode": mode, "passed": passed, **row}
                output.append(result)
                print(case, mode, passed, row["model_calls"], row["elapsed_ms"], row["model_error"] or "", flush=True)
    return {"evaluation": "live" if args.live else "scripted_model",
            "summary": {mode: {"passed": sum(row["passed"] for row in output if row["mode"] == mode),
                               "total": len(cases)} for mode in MODES}, "runs": output}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true")
    parser.add_argument("--case", choices=CASES, action="append")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if args.output.exists():
        parser.error("请选择新的输出文件")
    result = compare(args)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with args.output.open("x", encoding="utf-8") as file:
        json.dump(result, file, ensure_ascii=False, indent=2)


if __name__ == "__main__":
    main()
