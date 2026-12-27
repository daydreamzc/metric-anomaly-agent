"""MCP initialization, tool discovery and calls from the FastAPI process."""

import os
import sys
from contextlib import asynccontextmanager
from datetime import timedelta

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from .model import function_tool


class EvidenceUnavailable(RuntimeError):
    pass


@asynccontextmanager
async def connect(scenario):
    # Forward runtime paths without forwarding model credentials.
    env = {key: os.environ[key] for key in ("PYTHONPATH", "PYTHONIOENCODING", "METRIC_PIPELINE_ROOT") if key in os.environ}
    params = StdioServerParameters(
        command=sys.executable,
        args=["-B", "-m", "metric_agent.mcp_server", "--scenario", scenario],
        env=env,
    )
    async with stdio_client(params) as (reader, writer):
        async with ClientSession(reader, writer, read_timeout_seconds=timedelta(seconds=8)) as session:
            await session.initialize()
            definitions = (await session.list_tools()).tools
            available = {tool.name for tool in definitions}
            schemas = [function_tool(tool.name, tool.description or tool.name,
                                     {**tool.inputSchema, "additionalProperties": False}) for tool in definitions]

            async def call(tool, arguments):
                if tool not in available:
                    raise EvidenceUnavailable("MCP 服务未公布所需工具")
                try:
                    result = await session.call_tool(tool, arguments)
                except Exception as error:
                    raise EvidenceUnavailable("MCP 证据查询失败") from error
                answer = result.structuredContent
                if result.isError or not isinstance(answer, dict) or answer.get("status") not in ("ok", "missing"):
                    raise EvidenceUnavailable("MCP 证据返回格式异常")
                return answer

            yield call, schemas
