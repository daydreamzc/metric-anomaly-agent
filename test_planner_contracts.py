"""Planner contracts and bounded recovery; no live model calls in these tests."""
import copy
import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

from jsonschema import Draft202012Validator
from metric_agent import investigation as agent
from metric_agent.api import model_availability
from metric_agent.model import Gateway, ModelUnavailable, RetryableModelError, function_tool


def state(intent="source"):
    return {"scope": {"intent": intent, "day": "2019-12-31", "report_ids": []},
            "day": "2019-12-31", "facts": {}, "documents": [], "decisions": [], "calls": 0,
            "investigation_question": "查询数据源", "plan": [], "hypotheses": [], "last_observation": None,
            "evidence_status": {}, "report_ids": [], "memories": [], "candidates": [], "scenario": "standard",
            "tools": [], "visible_evidence": [], "retry_pending": False,
            "action": {"tool": "read_metric_evidence", "arguments": {
                "day": "2019-12-31", "report_id": "nyc311", "kind": "ingestion", "identifier": "ingestion"}}}


def service(model=None):
    read = agent.schema({"day": {"type": "string", "format": "date"},
                         "report_id": {"type": "string"},
                         "kind": {"type": "string", "enum": ["source", "filter", "ingestion", "report", "release",
                                                              "render", "execution", "cache", "artifact"]},
                         "identifier": {"type": "string"}})
    batch = agent.schema({"day": {"type": "string"}, "run_id": {"type": "string"}})
    return SimpleNamespace(schemas=[function_tool("read_metric_evidence", "Read", read),
                                    function_tool("lookup_nyc311_import_batch", "Batch", batch)],
                           call=AsyncMock(), model=model)


def contracts(s, services=None):
    return {x["function"]["name"]: x["function"]["parameters"] for x in agent.tool_definitions(services or service(), s)}


class SchemaTests(unittest.TestCase):
    def test_source_contract_prevents_known_kind_identifier_error(self):
        s = state(); original = service(); before = copy.deepcopy(original.schemas)
        schema = contracts(s, original)["read_metric_evidence"]
        self.assertFalse(Draft202012Validator(schema).is_valid(s["action"]["arguments"]))
        correct = {**s["action"]["arguments"], "kind": "source", "identifier": ""}
        self.assertTrue(Draft202012Validator(schema).is_valid(correct))
        for key, value in (("day", "2024-01-17"), ("report_id", "other")):
            self.assertFalse(Draft202012Validator(schema).is_valid({**correct, key: value}))
        self.assertEqual(original.schemas, before)

    def test_replay_and_submit_wait_for_evidence(self):
        s = state(); self.assertNotIn("replay_metric", contracts(s)); self.assertNotIn("submit_finding", contracts(s))
        s["facts"]["nyc311/source"] = {"status": "ok"}
        self.assertEqual(contracts(s)["replay_metric"]["properties"]["report_id"]["enum"], ["nyc311"])
        s["facts"]["nyc311/replay"] = {"status": "confirmed"}
        self.assertNotIn("replay_metric", contracts(s)); self.assertIn("submit_finding", contracts(s))

    def test_missing_record_does_not_enable_replay(self):
        s = state(); s["facts"]["nyc311/source"] = None
        self.assertNotIn("replay_metric", contracts(s)); self.assertIn("stop_investigation", contracts(s))

    def test_cross_keeps_authorized_choices_and_lineage_gate(self):
        s = state("cross"); s["scope"]["report_ids"] = ["city-ops", "district-weekly"]
        schema = contracts(s)["read_metric_evidence"]
        args = {"day": s["day"], "report_id": "district-weekly", "kind": "cache", "identifier": "invented"}
        self.assertTrue(Draft202012Validator(schema).is_valid(args))
        with self.assertRaisesRegex(ValueError, "缓存键"):
            agent.authorize_read(s, "read_metric_evidence", args)
        s["facts"].update({"city-ops/report": {}, "city-ops/release": {}})
        self.assertEqual(agent.replay_targets(s), ["city-ops"])

    def test_batch_id_bound_to_request(self):
        s = state("batch"); s["investigation_question"] += " a" + "0" * 31
        prop = contracts(s)["lookup_nyc311_import_batch"]["properties"]["run_id"]
        self.assertEqual(prop["enum"], ["a" + "0" * 31])


class PlannerTests(unittest.IsolatedAsyncioTestCase):
    async def test_repeated_rejection_stops_without_model_or_mcp(self):
        s = state(); services = service(SimpleNamespace(plan=AsyncMock()))
        runtime = SimpleNamespace(context=services)
        for _ in range(2):
            s.update(await agent.tool_executor(s, runtime))
        self.assertIn("source", s["last_observation"]["detail"])
        result = await agent.planner(s, runtime)
        self.assertEqual(result["planner_stop_reason"], "repeated_rejection")
        self.assertEqual(result["result"]["status"], "insufficient_evidence")
        services.model.plan.assert_not_awaited(); services.call.assert_not_awaited()

    async def test_new_evidence_or_different_action_does_not_trigger_guard(self):
        s = state()
        for _ in range(2): s.update(agent.record_observation(s, "read_metric_evidence", "rejected"))
        self.assertTrue(agent.repeated_rejection(s))
        s["facts"]["nyc311/source"] = {"new": "evidence"}
        self.assertFalse(agent.repeated_rejection(s))
        s.update(agent.record_observation(s, "read_metric_evidence", "unavailable"))
        self.assertFalse(agent.repeated_rejection(s))

    async def test_one_recovery_uses_separate_method_and_consumes_decision(self):
        s = state(); model = SimpleNamespace(plan=AsyncMock(side_effect=RetryableModelError("length")),
            plan_recovery=AsyncMock(return_value=[{"tool": "stop_investigation", "arguments": {"reason": "missing", "evidence_ids": []}}]))
        runtime = SimpleNamespace(context=service(model))
        s.update(await agent.planner(s, runtime)); self.assertTrue(s["retry_pending"])
        s.update(await agent.planner(s, runtime)); self.assertEqual(s["calls"], 2)
        self.assertFalse(s["retry_pending"]); self.assertTrue(s["recovery_used"])
        self.assertEqual(model.plan.await_count, 1); self.assertEqual(model.plan_recovery.await_count, 1)
        final = await agent.planner(s, runtime)
        self.assertIn("model_error", final); self.assertNotIn("retry_pending", final)

    async def test_no_recovery_after_decision_budget(self):
        s = state(); s["calls"] = agent.MAX_DECISIONS - 1
        model = SimpleNamespace(plan=AsyncMock(side_effect=RetryableModelError("length")))
        result = await agent.planner(s, SimpleNamespace(context=service(model)))
        self.assertIn("model_error", result); self.assertNotIn("retry_pending", result)

    async def test_empty_actions_become_explicit_model_error(self):
        model = SimpleNamespace(plan=AsyncMock(return_value=[]))
        result = await agent.planner(state(), SimpleNamespace(context=service(model)))
        self.assertIn("model_error", result)


class GatewayTests(unittest.IsolatedAsyncioTestCase):
    async def test_valid_partial_json_is_never_executed_after_length(self):
        with self.assertRaises(RetryableModelError): Gateway._decode('{"tool":"replay_metric"}', "length")
        gateway = Gateway.__new__(Gateway); gateway.planner_options = {}
        gateway._complete = AsyncMock(return_value=SimpleNamespace(finish_reason="length", message=SimpleNamespace(
            tool_calls=[SimpleNamespace(function=SimpleNamespace(name="replay_metric", arguments='{"report_id":"nyc311"}'))])))
        with self.assertRaises(RetryableModelError): await gateway.plan("test", "context", [])

    async def test_recovery_changes_format_and_output_budget(self):
        gateway = Gateway.__new__(Gateway); gateway.planner_options = {"reasoning_effort": "low"}
        gateway._complete = AsyncMock(return_value=SimpleNamespace(finish_reason="stop", message=SimpleNamespace(
            tool_calls=None, content=json.dumps({"tool": "stop_investigation", "arguments": {"reason": "missing", "evidence_ids": []}}))))
        result = await gateway.plan_recovery("instruction", "context", agent.tool_definitions(service(), state()))
        args, kwargs = gateway._complete.call_args
        self.assertEqual(args[2], []); self.assertIn('"enum":["source"]', args[0])
        self.assertEqual(kwargs["response_format"], {"type": "json_object"}); self.assertEqual(kwargs["max_tokens"], 8192)
        self.assertEqual(result[0]["transport"], "json_recovery")

    async def test_too_many_native_calls_are_not_silently_discarded(self):
        gateway = Gateway.__new__(Gateway); gateway.planner_options = {}
        gateway._complete = AsyncMock(return_value=SimpleNamespace(finish_reason="tool_calls", message=SimpleNamespace(tool_calls=[None]*5)))
        with self.assertRaises(ModelUnavailable): await gateway.plan("test", "context", [])


class AvailabilityTests(unittest.TestCase):
    def test_recovered_timeout_does_not_mask_later_output_failure(self):
        attempts = [{"error": "timeout"}, {"finish_reason": "length"}]
        self.assertEqual(model_availability(attempts, "invalid output"), {"status": "output_invalid", "last_error": None})
        self.assertEqual(model_availability(attempts[:1], "timeout")["status"], "unavailable")


if __name__ == "__main__":
    unittest.main()
