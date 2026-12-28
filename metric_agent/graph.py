"""LangGraph flow from question to evidence, bounded investigation and session recap."""

import asyncio
import json
import re
from dataclasses import dataclass
from datetime import date
from typing import TypedDict

from langgraph.graph import END, START, StateGraph
from langgraph.runtime import Runtime

from . import evidence, rules
from .context import assemble
from . import investigation, review
from .model import ModelUnavailable

FOLLOWUP = re.compile("这两张|这张|这份|刚才|上一轮|上述|当时|哪个版本")


class State(TypedDict, total=False):
    retrieval: str
    retrieval_trace: list[dict]
    team: bool
    review_calls: int
    review_rounds: int
    review_status: str
    reviewed_digest: str | None
    review_history: list[dict]
    investigation_id: str
    question: str
    mode: str
    scenario: str
    day: str
    report_ids: list[str]
    candidates: list[str]
    pending: list[str]
    recent: list[dict]
    documents: list[dict]
    memories: list[dict]
    facts: dict
    conflicts: list[str]
    tools: list[dict]
    calls: int
    model_error: str | None
    result: dict | None
    intent: str
    scope: dict | None
    plan: list[str]
    hypotheses: list[dict]
    decisions: list[dict]
    action: dict
    queued_actions: list[dict]
    visible_evidence: list[str]
    retry_pending: bool
    recovery_used: bool
    planner_stop_reason: str | None
    last_observation: dict | None
    evidence_status: dict[str, str]
    investigation_question: str
    clarification_context: str


@dataclass
class Services:
    call: object
    model: object
    knowledge: object
    schemas: list[dict]


def catalog_match(question, catalog):
    matches = []
    for report_id, report in catalog.items():
        names = [report_id, *report["aliases"]]
        if any(name.casefold() in question.casefold() for name in names):
            matches.append(report_id)
    overlapping = any(
        alias in question and sum(alias in row["aliases"] for row in catalog.values()) > 1
        for row in catalog.values() for alias in row["aliases"]
    )
    if len(matches) == 2 and not overlapping:
        return matches, []
    return [], matches


async def prepare(state: State, runtime: Runtime[Services]):
    question = state["question"]
    clarification = state.get("clarification_context", "") if state["mode"] == "agent" else ""
    combined = f"{question}\n上轮待澄清请求：{clarification[:2000]}" if clarification else question
    day = evidence.DAY
    invalid = False
    match = re.search(r"(?<!\d)(\d{4})[-年](\d{1,2})[-月](\d{1,2})(?:日)?(?!\d)", combined)
    if match:
        try:
            day = date(*map(int, match.groups())).isoformat()
        except ValueError:
            invalid = True
    previous = state.get("report_ids", [])
    catalog = evidence.reports()
    ids, candidates = catalog_match(combined, catalog)
    follows = not ids and not candidates and FOLLOWUP.search(question) and state.get("recent")
    if follows:
        ids = previous
        day = day if match else state.get("day", day)
    key = runtime.context.knowledge
    retrieved = await asyncio.to_thread(key.search_details, combined, 3, state.get("retrieval", "bm25"))
    shared = {"documents": retrieved["records"], "retrieval_trace": [retrieved["metadata"]],
              "review_calls": 0, "review_rounds": 0, "review_status": "not_requested",
              "reviewed_digest": None, "review_history": []}
    if state["mode"] == "agent":
        return {**shared, "day": day, "report_ids": ids, "candidates": candidates, "pending": [],
                "investigation_question": combined[:3000], "clarification_context": "", "facts": {}, "tools": [],
                "calls": 0, "conflicts": [], "model_error": None, "scope": None, "plan": [], "hypotheses": [],
                "decisions": [], "evidence_status": {}, "last_observation": None, "action": {},
                "queued_actions": [], "visible_evidence": [], "retry_pending": False,
                "recovery_used": False, "planner_stop_reason": None,
                "memories": key.recall(combined, state["scenario"], day, ids),
                "result": rules.finding("clarification", "请提供有效的指标日期。") if invalid else None}
    if "查手册" in question or "知识问答" in question:
        intent = "knowledge"
    elif day == evidence.HISTORICAL_DAY:
        intent = "source"
    elif any(word in question for word in ("实际导入", "本地导入", "SQLite", "历史批次")):
        intent = "batch"
    elif any(word in question for word in ("筛选口径日报", "nyc-311-filter-demo")):
        intent = "filter"
    elif day in ("2024-01-15", "2024-01-16") or "导入延迟" in question:
        intent = "ingestion"
    else:
        intent = state.get("intent", "cross") if follows and not match else "cross"
    if intent != "cross":
        ids = []
    query = question + {"source": " 数据源拆分", "batch": " 本地导入", "ingestion": " 历史口径和批次",
                        "cross": " 历史口径", "filter": " 历史口径和批次", "knowledge": ""}[intent]
    retrieved = await asyncio.to_thread(key.search_details, query, 3, state.get("retrieval", "bm25"))
    return {**shared, "day": day, "intent": intent, "report_ids": ids, "candidates": candidates,
            "facts": {}, "tools": [], "calls": 0, "conflicts": [], "pending": [], "clarification_context": "",
            "scope": None, "plan": [], "hypotheses": [], "decisions": [], "evidence_status": {},
            "model_error": None, "documents": retrieved["records"], "retrieval_trace": [retrieved["metadata"]],
            "memories": key.recall(question, state["scenario"], day, ids),
            "result": rules.finding("clarification", "请提供有效的指标日期。") if invalid else None}


def context_for(state):
    return assemble(state["question"], state["day"], state["report_ids"], state["facts"],
                    state["documents"], state["memories"], state.get("recent", []))


async def select_reports(state: State, runtime: Runtime[Services]):
    if state["result"] or state["intent"] != "cross" or state["report_ids"]:
        return {}
    catalog = evidence.reports()
    options = state["candidates"]
    if state["mode"] in ("rules", "linked_rules") or len(options) > 2:
        return {"result": rules.finding("clarification", "请提供两张明确的报表名称或 ID。"),
                "pending": options or list(catalog)}
    prompt = "根据用户描述从目录选两张表。只有两个对象都明确时才返回两个不同的原始 ID。有歧义时返回空数组。"
    directory = {key: {field: row[field] for field in ("title", "aliases", "description")} for key, row in catalog.items()}
    try:
        value = await runtime.context.model.choose(prompt, json.dumps(directory, ensure_ascii=False) + "\n" + context_for(state),
                                                   "select_reports", {"report_ids": {"type": "array", "items": {"type": "string"}}})
        ids = value.get("report_ids")
        if isinstance(ids, list) and len(ids) == 2 and all(isinstance(item, str) and item in catalog for item in ids) and ids[0] != ids[1]:
            return {"calls": 1, "report_ids": ids}
        error = None
    except ModelUnavailable as exc:
        error = str(exc)
    return {"calls": 1, "model_error": error, "pending": options or list(catalog),
            "result": rules.finding("clarification", "请提供两张明确的报表名称或 ID。")}


async def read(state, services, report, kind, identifier=""):
    if kind == "batch":
        tool = "lookup_nyc311_import_batch"
        args = {"day": state["day"], "run_id": identifier}
    else:
        tool = "read_metric_evidence"
        args = {"day": state["day"], "report_id": report, "kind": kind, "identifier": identifier}
    answer = await services.call(tool, args)
    key = rules.record_key(report, kind, identifier)
    return key, answer["record"], {"transport": "MCP", "tool": tool, "evidence_id": key, "status": answer["status"]}


async def base_evidence(state: State, runtime: Runtime[Services]):
    if state["result"]:
        return {}
    service = runtime.context
    intent = state["intent"]
    if intent == "knowledge":
        documents = state["documents"]
        if not documents:
            return {"result": rules.finding("insufficient_evidence", "手册中未找到相关资料。")}
        text = "\n".join(f"[{doc['id']}] {doc['text']}" for doc in documents)
        if state["mode"] == "rules":
            return {"result": rules.finding("reference", text)}
        try:
            answer = await service.model.choose(
                "仅依据 runbooks 中的片段回答用户。使用方括号引用所用片段的 ID。资料不足时说明缺什么。",
                context_for(state), "answer_from_runbook", {"answer": {"type": "string"}},
            )
            generated = answer.get("answer")
            references = set(re.findall(r"\[(KB-\d+)\]", generated)) if isinstance(generated, str) else set()
            if references and references <= {doc["id"] for doc in documents}:
                return {"calls": 1, "result": rules.finding("reference", generated[:2500])}
            raise ModelUnavailable("模型回复缺少有效的手册引用")
        except ModelUnavailable as error:
            return {"calls": 1, "model_error": str(error), "result": rules.finding("reference", text)}
    tasks = [(report, kind, "") for report in state["report_ids"] for kind in ("report", "release")]
    if intent != "cross":
        run_id = re.search(r"\b[a-f0-9]{32}\b", state["question"]) if intent == "batch" else None
        tasks = [("nyc311", intent, run_id[0] if run_id else "")]
    facts, events = {}, []
    for report, kind, identifier in tasks:
        key, record, event = await read(state, service, report, kind, identifier)
        facts[key] = record
        events.append(event)
    if intent != "cross":
        return {"facts": facts, "tools": events, "result": rules.classify_single(intent, next(iter(facts.values())))}
    values = rules.replays({**state, "facts": facts})
    conflicts = [report for report, row in values.items() if row and
                 row["count"] != facts[rules.record_key(report, "report")]["reported_count"]]
    facts.update({rules.record_key(report, "replay"): value for report, value in values.items()})
    if conflicts:
        for report in conflicts:
            for kind in ("execution", "render"):
                key, record, event = await read(state, service, report, kind)
                facts[key] = record
                events.append(event)
        retrieved = await asyncio.to_thread(service.knowledge.search_details,
                                           state["question"] + " 执行交付 重算冲突 页面缓存 cache_key artifact",
                                           3, state.get("retrieval", "bm25"))
        return {"facts": facts, "tools": events, "conflicts": conflicts, "documents": retrieved["records"],
                "retrieval_trace": [*state.get("retrieval_trace", []), retrieved["metadata"]]}
    return {"facts": facts, "tools": events}


async def investigate(state: State, runtime: Runtime[Services]):
    service = runtime.context
    action = rules.fixed_next(state)
    if action is None:
        return {"result": rules.classify_cross(state)}
    key, row, event = await read(state, service, *action)
    facts = {**state["facts"], key: row}
    result = rules.classify_cross({**state, "facts": facts})
    if result["status"] != "confirmed":
        result = None
    return {"facts": facts, "tools": [*state["tools"], event], "result": result}


def finish(state: State):
    result = state["result"] or rules.classify_cross(state)
    if result["status"] == "confirmed" or state["report_ids"]:
        summary = {"day": state["day"], "reports": state["report_ids"], "result": result["text"][:350]}
        recent = [*state.get("recent", []), summary][-3:]
    else:
        recent = state.get("recent", [])
    return {"result": result, "recent": recent,
            "pending": state.get("pending", []) if result["status"] == "clarification" else []}


def build(checkpointer):
    builder = StateGraph(State, context_schema=Services)
    for node in (prepare, select_reports, base_evidence, investigate, investigation.planner,
                 investigation.tool_executor, investigation.observation, investigation.validation, review.reviewer, finish):
        builder.add_node(node.__name__, node)
    builder.add_edge(START, "prepare")
    builder.add_conditional_edges("prepare", lambda state: "planner" if state["mode"] == "agent" and not state["result"]
                                  else "finish" if state["result"] else "select_reports",
                                  ["planner", "finish", "select_reports"])
    builder.add_edge("select_reports", "base_evidence")
    builder.add_conditional_edges("base_evidence", lambda state: "investigate" if state["conflicts"] else "finish",
                                  ["investigate", "finish"])
    builder.add_conditional_edges("investigate", lambda state: "finish" if state["result"] else "investigate",
                                  ["investigate", "finish"])
    def next_step(state):
        target = investigation.next_node(state)
        if target == "validation" and state.get("team") and state["action"]["tool"] == "submit_finding":
            return "reviewer"
        return target

    builder.add_conditional_edges("planner", next_step, ["planner", "finish", "tool_executor", "validation", "reviewer"])
    builder.add_edge("tool_executor", "observation")
    builder.add_conditional_edges("observation", next_step, ["planner", "tool_executor", "validation", "reviewer"])
    builder.add_conditional_edges("reviewer", lambda state: "finish" if state.get("result") else
                                  "validation" if state.get("review_status") == "approved" else "planner",
                                  ["finish", "validation", "planner"])
    builder.add_conditional_edges("validation", lambda state: "finish" if state["result"] else "planner",
                                  ["finish", "planner"])
    builder.add_edge("finish", END)
    return builder.compile(checkpointer=checkpointer)
