"""Regression checks for the HTTP, checkpoint, RAG and MCP boundaries."""

import unittest
from tempfile import TemporaryDirectory

from fastapi.testclient import TestClient

from evaluate import QUESTION, ScriptedModel
from metric_agent.api import create_app
from metric_agent.context import LIMIT, assemble


class InvestigationTests(unittest.TestCase):
    def chat(self, client, question=QUESTION, mode="rules", scenario="standard", session="test"):
        response = client.post("/chat", json={"session_id": session, "question": question,
                                               "mode": mode, "scenario": scenario})
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def test_cache_requires_fresh_link(self):
        with TemporaryDirectory() as folder, TestClient(create_app(folder, ScriptedModel())) as client:
            self.assertEqual(client.get("/").status_code, 200)
            fixed = self.chat(client, scenario="cache_indirection")
            self.assertEqual(fixed["status"], "insufficient_evidence")
            for mode in ("linked_rules", "agent"):
                result = self.chat(client, mode=mode, scenario="cache_indirection", session=mode)
                self.assertEqual((result["cause"], result["gap"]), ("previous_artifact", 9157))
                self.assertIn("district-weekly/cache/GOV-REGION-V1", result["evidence"])
                self.assertIn("district-weekly/artifact/FILE-197", result["evidence"])
                self.assertNotIn("district-weekly/artifact/FILE-219", result["evidence"])
            missing = self.chat(client, mode="agent", scenario="artifact_link_missing")
            self.assertEqual(missing["status"], "insufficient_evidence")
            self.assertIn("FILE-261", missing["text"])

    def test_default_agent_controls_order_and_revises_hypotheses(self):
        with TemporaryDirectory() as folder, TestClient(create_app(folder, ScriptedModel())) as client:
            response = client.post("/chat", json={"session_id": "agent-default", "question": QUESTION + " 页面优先",
                                                   "scenario": "cache_indirection"})
            self.assertEqual(response.status_code, 200, response.text)
            result = response.json()
            self.assertEqual(result["cause"], "previous_artifact")
            self.assertEqual(result["tool_trace"][0]["evidence_id"], "district-weekly/render")
            self.assertEqual(result["decisions"][0]["hypotheses"], ["scope"])
            revision = next(step for step in result["decisions"] if step["tool"] == "update_hypotheses")
            self.assertIn("previous_artifact", revision["hypotheses"])
            self.assertTrue(result["hypotheses"][0]["verified"])
            self.assertIn("district-weekly/replay", result["citations"])
            self.assertIn("district-weekly/artifact/FILE-197", result["citations"])

    def test_invalid_file_and_premature_conclusion_are_rejected(self):
        class BoundaryModel(ScriptedModel):
            stage = 0

            async def plan(self, instruction, context, tools):
                if '"scope": null' not in context and self.stage < 2:
                    self.stage += 1
                    if self.stage == 1:
                        return {"tool": "read_metric_evidence", "transport": "scripted", "arguments": {
                            "report_id": "district-weekly", "day": "2024-01-17", "kind": "artifact",
                            "identifier": "FILE-INVENTED",
                        }}
                    return {"tool": "submit_finding", "transport": "scripted", "arguments": {
                        "cause": "previous_artifact", "evidence_ids": ["district-weekly/artifact/FILE-197"],
                    }}
                return await super().plan(instruction, context, tools)

        with TemporaryDirectory() as folder, TestClient(create_app(folder, BoundaryModel())) as client:
            result = self.chat(client, mode="agent", scenario="cache_indirection")
            self.assertEqual(result["status"], "confirmed")
            self.assertEqual([step["status"] for step in result["decisions"][1:3]], ["rejected", "rejected"])
            self.assertNotIn("district-weekly/artifact/FILE-INVENTED", result["evidence"])
            self.assertTrue(all("FILE-INVENTED" not in row["evidence_id"] for row in result["tool_trace"]))

    def test_agent_can_ask_user_and_continue_on_same_session(self):
        with TemporaryDirectory() as folder, TestClient(create_app(folder, ScriptedModel())) as client:
            clarification = self.chat(client, "2024-01-17 想比较哪张表？", mode="agent")
            self.assertEqual(clarification["status"], "clarification")
            self.assertEqual(clarification["tool_trace"], [])
            resumed = self.chat(client, "运营总览和治理周报", mode="agent")
            self.assertEqual((resumed["status"], resumed["day"], resumed["cause"]),
                             ("confirmed", "2024-01-17", "scope"))

    def test_grouped_calls_cannot_guess_an_id_from_a_pending_read(self):
        class GroupedModel(ScriptedModel):
            sent = False

            async def plan(self, instruction, context, tools):
                if '"scope": null' not in context and not self.sent:
                    self.sent = True
                    return [{"tool": "read_metric_evidence", "transport": "scripted", "arguments": {
                        "report_id": "district-weekly", "day": "2024-01-17", "kind": kind, "identifier": key,
                    }} for kind, key in (("render", ""), ("cache", "GOV-REGION-V1"))]
                return await super().plan(instruction, context, tools)

        with TemporaryDirectory() as folder, TestClient(create_app(folder, GroupedModel())) as client:
            result = self.chat(client, mode="agent", scenario="cache_indirection")
            self.assertEqual(result["status"], "confirmed")
            accepted, rejected = result["decisions"][1:3]
            self.assertEqual(accepted["evidence_id"], "district-weekly/render")
            self.assertEqual(accepted["step"], rejected["step"])
            self.assertEqual(rejected["status"], "rejected")
            self.assertEqual(sum(item["evidence_id"] == "district-weekly/cache/GOV-REGION-V1"
                                 for item in result["tool_trace"]), 1)

    def test_mcp_batch_and_rag_qa(self):
        with TemporaryDirectory() as folder, TestClient(create_app(folder, ScriptedModel())) as client:
            batch = self.chat(client, "2024-01-17 本地导入 历史批次 a93e8169a6124b858cf1152d3a1ab511")
            self.assertEqual(batch["gap"], 2528)
            self.assertEqual(batch["tool_trace"][0]["tool"], "lookup_nyc311_import_batch")
            report = self.chat(client, "查手册：页面缓存键 cache_key 怎么找文件？", mode="hybrid")
            self.assertEqual(report["status"], "reference")
            self.assertEqual(report["model_calls"], 1)
            self.assertIsNone(report["model_error"])
            self.assertIn("[KB-4]", report["text"])

    def test_single_report_checks(self):
        with TemporaryDirectory() as folder, TestClient(create_app(folder, ScriptedModel())) as client:
            for question, status, cause in (
                ("2019-12-31 日报为什么为零？", "confirmed", "source_moved"),
                ("2024-01-15 模拟导入日报为什么为零？", "confirmed", "ingestion_delayed"),
                ("2024-01-16 模拟导入日报为什么为零？", "insufficient_evidence", None),
                ("2024-01-17 筛选口径日报为什么少了？", "confirmed", "scope"),
            ):
                for mode in ("rules", "agent"):
                    with self.subTest(question=question, mode=mode):
                        report = self.chat(client, question, mode=mode)
                        self.assertEqual((report["status"], report["cause"]), (status, cause))

    def test_checkpoint_restart_and_cross_session_memory(self):
        with TemporaryDirectory() as folder:
            with TestClient(create_app(folder, ScriptedModel())) as client:
                first = self.chat(client)
                saved = client.post("/memory", json={"session_id": "test", "investigation_id": first["investigation_id"]})
                self.assertEqual(saved.status_code, 200)
            with TestClient(create_app(folder, ScriptedModel())) as client:
                followup = self.chat(client, "刚才这两张怎么核实的？")
                self.assertEqual(followup["report_ids"], first["report_ids"])
                fresh = self.chat(client, session="fresh")
                self.assertEqual(fresh["memories"][0]["id"], saved.json()["memory_id"])
                self.assertEqual(fresh["cause"], first["cause"])
                self.assertEqual(len(fresh["tool_trace"]), 4)

    def test_context_is_bounded(self):
        packed = assemble("用户问题", "2024-01-17", ["city-ops"], {"fact": "有证据"},
                          [{"text": "x" * LIMIT}], [{"text": "历史经验"}], [{"result": "上次结论"}])
        self.assertLessEqual(len(packed), LIMIT)
        self.assertIn("有证据", packed)
        self.assertIn("历史经验", packed)
        self.assertNotIn("xxx", packed)


if __name__ == "__main__":
    unittest.main()
