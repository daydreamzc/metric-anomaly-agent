"""One OpenAI-compatible call per decision, using the same settings as the learning projects."""

import json
import os
import re
from time import perf_counter
from urllib.parse import urlsplit

from openai import APIConnectionError, AsyncOpenAI, OpenAIError, RateLimitError
import httpx
from .model_policy import Policy, ServiceFailure

MAX_TOOLS_PER_DECISION = 4


class ModelUnavailable(RuntimeError):
    def __init__(self,message,details=None):
        super().__init__(message)
        self.details=details


class RetryableModelError(ModelUnavailable):
    pass


class Gateway:
    def __init__(self):
        self.requests = []
        self.name = os.getenv("LLM_MODEL_ID", "")
        key = os.getenv("LLM_API_KEY")
        url = os.getenv("LLM_BASE_URL")
        self.client = AsyncOpenAI(api_key=key, base_url=url, timeout=90, max_retries=0,
            http_client=httpx.AsyncClient(limits=httpx.Limits(max_connections=4,max_keepalive_connections=0),
                                         timeout=httpx.Timeout(90,connect=10),follow_redirects=False)) if key and url and self.name else None
        self.policy=Policy(url,key,self.name) if self.client else None
        if self.policy:self.requests=self.policy.events
        self.planner_options = {"reasoning_effort": "low"} if (
            "glm" in self.name.lower() and urlsplit(url or "").hostname == "aihubmix.com"
        ) else {}

    async def _complete(self, system, context, tools, *, max_tokens=3072, **options):
        if self.client is None:
            raise ModelUnavailable("缺少模型配置")
        role="reviewer" if system.startswith("METRIC_REVIEWER") else "investigator"
        async def send(timeout):
            response = await self.client.with_options(timeout=httpx.Timeout(timeout,connect=min(10,timeout))).chat.completions.create(
                model=self.name, messages=[{"role": "system", "content": system},
                                           {"role": "user", "content": context}],
                temperature=0, max_tokens=max_tokens, **({"tools":tools,"tool_choice":"auto"} if tools else {}), **options,
            )
            return response,{"requested_model":self.name,"served_model":response.model,
                             "output_limit":max_tokens,"reasoning_effort":options.get("reasoning_effort"),
                             "output_format":"json_object" if options.get("response_format") else "tools",
                             "usage":response.usage.model_dump() if response.usage else None,
                             "finish_reason":response.choices[0].finish_reason if response.choices else "empty",
                             "request_id":getattr(response,'_request_id',None)}
        try:response=await self.policy.acall(send,role)
        except ServiceFailure as error:raise ModelUnavailable(str(error),error.details) from None
        if not response.choices:
            raise ModelUnavailable("模型回复为空")
        return response.choices[0]

    @staticmethod
    def _action(choice):
        calls = choice.message.tool_calls or []
        if len(calls) > 1:
            raise ModelUnavailable("每轮调查只能提交一个工具调用")
        if not calls:
            raw = re.sub(r"^(?:\x60{3}(?:json)?\s*)|(?:\s*\x60{3})$", "", (choice.message.content or "").strip())
            return None, Gateway._decode(raw, choice.finish_reason), "json"
        function = calls[0].function
        return function.name, Gateway._decode(function.arguments, choice.finish_reason), "function_call"

    @staticmethod
    def _decode(raw, finish_reason):
        if finish_reason == "length":
            raise RetryableModelError("模型输出达到长度上限，未执行任何截断动作")
        try:
            return json.loads(raw)
        except ValueError:
            error = RetryableModelError if finish_reason == "length" else ModelUnavailable
            raise error(f"模型未返回有效工具参数（{finish_reason}）") from None

    async def choose(self, instruction, context, tool_name, properties):
        tool = function_tool(tool_name, instruction, {"type": "object", "properties": properties,
                             "required": list(properties), "additionalProperties": False})
        system = (instruction + f"\n调用一次 {tool_name} 提交结果。也可以直接输出一个 JSON 对象，字段为 "
                  + "、".join(properties) + "。")
        name, arguments, _ = self._action(await self._complete(system, context, [tool]))
        if (name is not None and name != tool_name) or not isinstance(arguments, dict) or set(arguments) != set(properties):
            raise ModelUnavailable("模型返回了无效工具参数")
        return arguments

    async def plan(self, instruction, context, tools):
        choice = await self._complete(instruction, context, tools, max_tokens=6144, **self.planner_options)
        if choice.finish_reason == "length":
            raise RetryableModelError("模型输出达到长度上限，未执行任何截断动作")
        if choice.message.tool_calls:
            if len(choice.message.tool_calls) > MAX_TOOLS_PER_DECISION:
                raise ModelUnavailable("模型一次提交的动作超过上限")
            return [
                {"tool": item.function.name, "arguments": self._decode(item.function.arguments, choice.finish_reason),
                 "transport": "function_call"}
                for item in choice.message.tool_calls
            ]
        name, arguments, transport = self._action(choice)
        if name is None and isinstance(arguments, dict):
            name, arguments = arguments.get("tool"), arguments.get("arguments")
        if not isinstance(name, str) or not isinstance(arguments, dict):
            raise ModelUnavailable("未收到结构化调查动作")
        return [{"tool": name, "arguments": arguments, "transport": transport}]

    async def plan_recovery(self, instruction, context, tools):
        """One budgeted format recovery; it does not relax executable contracts."""
        contract = [{"name": item["function"]["name"],
                     "parameters": item["function"]["parameters"]} for item in tools]
        system = instruction + (
            '\n上次输出被截断。本次只输出一个 JSON 对象 {"tool":"工具名","arguments":{}}。'
            '从以下允许的工具中选择一个，严格遵循参数约束，不输出说明或多个动作。\n'
            + json.dumps(contract, ensure_ascii=False, separators=(",", ":")))
        choice = await self._complete(system, context, [], max_tokens=8192,
                                      response_format={"type": "json_object"}, **self.planner_options)
        if choice.message.tool_calls:
            raise ModelUnavailable("格式恢复必须返回单个 JSON 动作")
        _, value, _ = self._action(choice)
        if (not isinstance(value, dict) or set(value) != {"tool", "arguments"}
                or not isinstance(value["tool"], str) or not isinstance(value["arguments"], dict)):
            raise ModelUnavailable("格式恢复未返回有效调查动作")
        return [{**value, "transport": "json_recovery"}]

    async def close(self):
        if self.client:
            await self.client.close()


def function_tool(name, description, schema):
    return {"type": "function", "function": {"name": name, "description": description, "parameters": schema}}
