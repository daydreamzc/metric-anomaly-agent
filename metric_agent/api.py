"""FastAPI HTTP entry point and per-session LangGraph checkpoint management."""

import asyncio
import os
from contextlib import asynccontextmanager
from pathlib import Path
from time import perf_counter
from typing import Literal
from uuid import uuid4

from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from mcp.shared.exceptions import McpError
from pydantic import BaseModel, Field

from .evidence import SCENARIOS
from .graph import Services, build
from .mcp_client import EvidenceUnavailable, connect
from .model import Gateway
from .retrieval import Knowledge
from .vector_client import RetrievalError
from .task_runtime import TaskRuntime, register_tasks, validate_resume

ROOT = Path(__file__).resolve().parent.parent
WEB = Path(__file__).with_name("web")


class Chat(BaseModel):
    session_id: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,100}$")
    question: str = Field(min_length=1, max_length=2000)
    mode: Literal["rules", "linked_rules", "hybrid", "agent"] = "agent"
    scenario: str = "standard"
    retrieval: Literal["bm25", "vector", "hybrid"] = "bm25"
    team: bool = False


class MemoryRequest(BaseModel):
    session_id: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,100}$")
    investigation_id: str
    scenario: str = "standard"


def config_for(session, scenario):
    if scenario not in SCENARIOS:
        raise HTTPException(422, "该演示场景不存在")
    return {"configurable": {"thread_id": f"{scenario}:{session}"}, "recursion_limit": 150}


def model_availability(attempts, model_error):
    # A recovered earlier timeout does not explain a later malformed output.
    final = attempts[-1] if attempts else {}
    error = final if final.get("error") else None
    return {"status": "unavailable" if model_error and error else
            "output_invalid" if model_error else "ok", "last_error": error}


def create_app(data_dir=None, model=None):
    @asynccontextmanager
    async def lifespan(app):
        load_dotenv(os.getenv("METRIC_AGENT_ENV_FILE") or ROOT / ".env")
        data = Path(data_dir or os.getenv("METRIC_AGENT_DATA_DIR") or ROOT / ".data")
        data.mkdir(parents=True, exist_ok=True)
        async with AsyncSqliteSaver.from_conn_string(str(data / "sessions.sqlite3")) as saver:
            app.state.graph = build(saver)
            app.state.knowledge = Knowledge(data / "knowledge.sqlite3")
            app.state.model = model if model is not None else Gateway()
            app.state.lock = asyncio.Lock()
            async def task_executor(request,identifier,resume):
                return await execute(Chat(**request),identifier,resume)
            app.state.tasks = TaskRuntime(data, task_executor)
            app.state.tasks.start()
            try:
                yield
            finally:
                await app.state.tasks.close()
                if model is None:
                    await app.state.model.close()

    app = FastAPI(title="NYC 311 指标排查 Agent", lifespan=lifespan)
    app.mount("/static", StaticFiles(directory=WEB), name="static")

    @app.get("/")
    async def home():
        return FileResponse(WEB / "index.html")

    @app.get("/health")
    async def health():
        return {"ready": True, "scenarios": SCENARIOS, "transport": "MCP stdio"}

    async def execute(body: Chat, task_id=None, resume=False):
        config = config_for(body.session_id, body.scenario)
        conversation_config = config
        if task_id:
            config = {**config, "configurable": {"thread_id": "task:" + task_id}}
        question = body.question.strip()
        if not question:
            raise HTTPException(422, "请输入排查问题")
        if body.team and body.mode != "agent":
            raise HTTPException(422, "独立审查需要使用 Agent 调查模式")
        started = perf_counter()
        investigation_id = task_id or uuid4().hex
        try:
            async with app.state.lock, connect(body.scenario) as (call, schemas):
                request_start = len(getattr(app.state.model, "requests", []))
                services = Services(call, app.state.model, app.state.knowledge, schemas)
                saved = await app.state.graph.aget_state(config) if task_id else None
                if resume and saved and saved.values:
                    await validate_resume(saved.values, services)
                    state = await app.state.graph.ainvoke(None,config=config,context=services,durability="sync") if saved.next else saved.values
                else:
                    previous = (await app.state.graph.aget_state(conversation_config)).values if task_id else {}
                    state = await app.state.graph.ainvoke(
                    {**previous, "question": question, "scenario": body.scenario, "mode": body.mode,
                     "retrieval": body.retrieval, "team": body.team,
                     "investigation_id": investigation_id},
                    config=config, context=services, durability="sync")
                if task_id:
                    await app.state.graph.aupdate_state(conversation_config,state,as_node="finish")
        except* (EvidenceUnavailable, McpError, OSError):
            raise HTTPException(503, "暂时无法取得 MCP 证据，请稍后重试") from None
        except* RetrievalError:
            raise HTTPException(503, "向量检索不可用，请先启动本地检索服务并建立索引，或使用关键词/混合检索") from None
        citations = state["result"].get("citations", [
            key for key, value in state["facts"].items() if value is not None
        ])
        attempts=getattr(app.state.model,"requests",[])[request_start:]
        return {**state["result"], "investigation_id": investigation_id, "task_id": task_id, "citations": citations,
                "availability":model_availability(attempts, state.get('model_error')),
                "planner_stop_reason":state.get("planner_stop_reason"),
                "day": state["day"], "report_ids": state["report_ids"],
                "candidates": state.get("pending", []), "tool_trace": state["tools"],
                "evidence": state["facts"], "documents": state["documents"], "memories": state["memories"],
                "plan": state.get("plan", []), "hypotheses": state.get("hypotheses", []),
                "decisions": state.get("decisions", []),
                "evidence_status": state.get("evidence_status", {}),
                "retrieval_trace": state.get("retrieval_trace", []),
                "review": {"enabled": body.team, "status": state.get("review_status", "not_requested"),
                           "rounds": state.get("review_rounds", 0), "history": state.get("review_history", [])},
                "investigator_model_calls": state["calls"], "reviewer_model_calls": state.get("review_calls", 0),
                "model_calls": state["calls"] + state.get("review_calls", 0), "model_error": state.get("model_error"),
                "model_requests": getattr(app.state.model, "requests", [])[request_start:],
                "elapsed_ms": round((perf_counter() - started) * 1000)}

    @app.post("/chat")
    async def chat(body: Chat):
        return await execute(body)

    register_tasks(app, Chat)

    @app.post("/memory")
    async def remember(body: MemoryRequest):
        config = config_for(body.session_id, body.scenario)
        async with app.state.lock:
            state = (await app.state.graph.aget_state(config)).values
            result = state.get("result") or {}
            if state.get("investigation_id") != body.investigation_id or result.get("status") != "confirmed":
                raise HTTPException(409, "请保存当前会话中最新的一次已确认排查")
            key = app.state.knowledge.remember(body.scenario, state["day"], state["report_ids"], result["text"])
        return {"memory_id": key}

    return app


app = create_app()
