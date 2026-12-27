"""Deterministic regressions; scripted decisions are not live-model evaluations."""

import asyncio
import copy
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from evaluate import QUESTION, ScriptedModel
from metric_agent import evidence, investigation, review
from metric_agent.api import create_app
from metric_agent.retrieval import Knowledge
from metric_agent.vector_client import RetrievalError, normalized, reciprocal_rank_fusion, split_text


class TeamModel(ScriptedModel):
    """Explicit fixture for routing, rejection and correction paths."""
    def __init__(self, wrong_first=False, forged_approval=False, search=False):
        self.wrong_first = wrong_first
        self.forged_approval = forged_approval
        self.search = search

    async def plan(self, instruction, context, tools):
        if instruction.startswith("METRIC_REVIEWER"):
            state = json.loads(context)
            audit = state["verification"]
            if self.forged_approval:
                name, args = "approve", {"verification_id": "fabricated-id"}
            elif audit is None:
                name, args = "verify_claim", {}
            elif audit["status"] == "verified":
                name, args = "approve", {"verification_id": audit["verification_id"]}
            else:
                name, args = "request_recheck", {"reason": audit["detail"]}
            return {"tool": name, "arguments": args, "transport": "scripted"}
        if self.search:
            self.search = False
            return {"tool": "search_runbook", "arguments": {"query": "缓存键 cache_key 文件溯源"}, "transport": "scripted"}
        action = await super().plan(instruction, context, tools)
        if self.wrong_first and action["tool"] == "submit_finding":
            self.wrong_first = False
            action["arguments"]["cause"] = "runtime_version"
        return action


def fixture_state(scenario="standard", cause="scope"):
    facts = {}
    reports = ["city-ops", "district-weekly"]
    for report in reports:
        for kind in ("report", "release"):
            facts[f"{report}/{kind}"] = evidence.read_record(scenario, evidence.DAY, report, kind)
        facts[f"{report}/replay"] = evidence.replay(facts[f"{report}/report"], facts[f"{report}/release"], evidence.DAY)
    if scenario != "standard":
        report = "district-weekly"
        for kind in ("execution", "render"):
            facts[f"{report}/{kind}"] = evidence.read_record(scenario, evidence.DAY, report, kind)
        page = facts[f"{report}/render"]
        artifact = page.get("served_artifact_id")
        if page.get("cache_key"):
            key = page["cache_key"]
            facts[f"{report}/cache/{key}"] = evidence.read_record(scenario, evidence.DAY, report, "cache", key)
            artifact = facts[f"{report}/cache/{key}"]["artifact_id"]
        if artifact:
            facts[f"{report}/artifact/{artifact}"] = evidence.read_record(scenario, evidence.DAY, report, "artifact", artifact)
    return {"investigation_id": "fixture-current-turn", "scenario": scenario, "day": evidence.DAY,
            "scope": {"intent": "cross", "day": evidence.DAY, "report_ids": reports}, "report_ids": reports,
            "investigation_question": QUESTION, "facts": facts, "visible_evidence": list(facts),
            "action": {"tool": "submit_finding", "transport": "scripted", "arguments": {
                "cause": cause, "evidence_ids": [key for key,value in facts.items() if value is not None]}}}


def fixture_service(scenario="standard", change=None):
    async def call(tool, args):
        row = evidence.read_record(scenario, args["day"], args["report_id"], args["kind"], args.get("identifier", ""))
        if change and args["kind"] == "report":
            row = {**row, "reported_count": row["reported_count"] + 1}
        return {"record": row, "status": "ok" if row is not None else "missing"}
    return SimpleNamespace(call=call)


class AuditTests(unittest.IsolatedAsyncioTestCase):
    async def test_fresh_source_and_recompute(self):
        result = await review.verify_claim(fixture_state(), fixture_service())
        self.assertEqual(result["status"], "verified")
        self.assertEqual(len(result["source_reads"]), 4)
        self.assertEqual(len(result["recomputed"]), 2)

    async def test_wrong_cause_rejected(self):
        result = await review.verify_claim(fixture_state(cause="previous_artifact"), fixture_service())
        self.assertEqual(result["status"], "rejected")

    async def test_source_drift_is_stale(self):
        result = await review.verify_claim(fixture_state(), fixture_service(change=True))
        self.assertEqual(result["status"], "stale")

    async def test_tampered_replay_rejected(self):
        state = fixture_state()
        state["facts"]["district-weekly/replay"]["count"] += 7
        result = await review.verify_claim(state, fixture_service())
        self.assertEqual(result["status"], "rejected")
        self.assertIn("独立重算", result["detail"])

    async def test_invented_citation_rejected(self):
        state = fixture_state()
        state["action"]["arguments"]["evidence_ids"].append("district-weekly/artifact/INVENTED")
        self.assertEqual((await review.verify_claim(state, fixture_service()))["status"], "rejected")

    async def test_required_citation_missing(self):
        state = fixture_state()
        state["action"]["arguments"]["evidence_ids"].remove("district-weekly/replay")
        self.assertEqual((await review.verify_claim(state, fixture_service()))["status"], "rejected")

    async def test_cache_follows_delivered_file(self):
        result = await review.verify_claim(fixture_state("cache_indirection", "previous_artifact"), fixture_service("cache_indirection"))
        self.assertEqual(result["status"], "verified")
        ids = [row["evidence_id"] for row in result["source_reads"]]
        self.assertIn("district-weekly/artifact/FILE-197", ids)
        self.assertNotIn("district-weekly/artifact/FILE-219", ids)

    async def test_current_output_cannot_substitute_delivered_file(self):
        state = fixture_state("cache_indirection", "previous_artifact")
        state["facts"]["district-weekly/artifact/FILE-219"] = evidence.read_record("cache_indirection", evidence.DAY, "district-weekly", "artifact", "FILE-219")
        self.assertEqual((await review.verify_claim(state, fixture_service("cache_indirection")))["status"], "rejected")

    async def test_missing_source_not_confirmed(self):
        result = await review.verify_claim(fixture_state("artifact_link_missing", "previous_artifact"), fixture_service("artifact_link_missing"))
        self.assertEqual(result["status"], "rejected")

    async def test_approval_digest_binds_candidate_and_current_turn(self):
        state = fixture_state()
        state.update(review_status="approved", reviewed_digest=review.fingerprint(state))
        self.assertTrue(review.approved(state))
        state["action"]["arguments"]["cause"] = "balanced"
        self.assertFalse(review.approved(state))
        state = fixture_state()
        state.update(review_status="approved", reviewed_digest=review.fingerprint(state))
        state["investigation_id"] = "next-turn"
        self.assertFalse(review.approved(state))


class Encoder:
    def __init__(self):
        self.calls = 0

    def encode(self, texts, kind):
        self.calls += len(texts)
        return [[1, float("缓存" in text or "cache" in text), float("批次" in text), float("历史" in text)] for text in texts]


class RagTests(unittest.TestCase):
    def setUp(self):
        self.folder = TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.path = Path(self.folder.name) / "knowledge.sqlite3"
        self.knowledge = Knowledge(self.path)

    def test_provenance_and_lexical_retrieval(self):
        result = self.knowledge.search_details("cache_key 缓存键 文件溯源")
        self.assertEqual(result["records"][0]["id"], "KB-4")
        self.assertEqual(result["records"][0]["origin"], "self_authored_runbook")
        self.assertEqual(len(result["records"][0]["revision"]), 64)

    def test_no_vector_index_explicit_fallback(self):
        result = self.knowledge.search_details("缓存键", mode="hybrid")
        self.assertTrue(result["metadata"]["degraded"])
        self.assertEqual(result["metadata"]["mode"], "bm25")
        with self.assertRaises(RetrievalError):
            self.knowledge.search_details("缓存键", mode="vector")

    def test_index_cache_and_dense_rrf(self):
        encoder = Encoder()
        first = self.knowledge.index_vectors("http://127.0.0.1:1/v1/embeddings", "fixture", encoder)
        second = self.knowledge.index_vectors("http://127.0.0.1:1/v1/embeddings", "fixture", encoder)
        self.assertEqual((first["embedded"], second["embedded"], encoder.calls), (5, 0, 5))
        for mode in ("vector", "hybrid"):
            result = self.knowledge.search_details("cache 缓存", mode=mode, encoder=encoder)
            self.assertFalse(result["metadata"]["degraded"])
            self.assertTrue(result["records"])
            self.assertIsNotNone(result["records"][0]["retrieval"]["vector_rank"])

    def test_unavailable_server_fallback_and_strict_failure(self):
        self.knowledge.index_vectors("http://127.0.0.1:1/v1/embeddings", "fixture", Encoder())
        class Broken:
            def encode(self, *args):
                raise RetrievalError("fixture offline")
        result = self.knowledge.search_details("缓存键", mode="hybrid", encoder=Broken())
        self.assertTrue(result["metadata"]["degraded"])
        with self.assertRaises(RetrievalError):
            self.knowledge.search_details("缓存键", mode="vector", encoder=Broken())

    def test_corpus_revision_invalidates_stale_vectors_and_preserves_memory(self):
        self.knowledge.index_vectors("http://127.0.0.1:1/v1/embeddings", "fixture", Encoder())
        self.knowledge.remember("standard", evidence.DAY, ["city-ops"], "批次记录")
        source = Path(self.folder.name) / "knowledge.md"
        source.write_text((evidence.DATA / "knowledge.md").read_text(encoding="utf-8") + "\n新增批次核验依据。", encoding="utf-8")
        with patch("metric_agent.retrieval.DATA", source.parent):
            changed = Knowledge(self.path)
        self.assertTrue(changed.search_details("批次", mode="hybrid")["metadata"]["degraded"])
        self.assertTrue(changed.recall("批次", "standard", evidence.DAY, ["city-ops"]))

    def test_dimension_change_rejected(self):
        self.knowledge.index_vectors("http://127.0.0.1:1/v1/embeddings", "fixture", Encoder())
        class Changed:
            def encode(self, *args):
                return [[1, 2]]
        with self.assertRaises(RetrievalError):
            self.knowledge.search_details("缓存键", mode="vector", encoder=Changed())

    def test_nonfinite_vectors_rejected(self):
        for vector in ([0, 0], [True, 1], [1, float("nan")]):
            with self.assertRaises(RetrievalError):
                normalized(vector)

    def test_chunks_keep_tail_and_rrf_both_channels(self):
        chunks = list(split_text("a" * 1200))
        self.assertEqual(chunks[-1][1], 1200)
        ranked, _ = reciprocal_rank_fusion(["a", "b"], ["b", "c"])
        self.assertEqual(ranked[0], "b")


class TeamFlowTests(unittest.TestCase):
    def test_mcp_review_all_supported_causes(self):
        with TemporaryDirectory() as folder, TestClient(create_app(folder, TeamModel())) as client:
            for scenario, cause in (("standard", "scope"), ("worker_uses_old_version", "runtime_version"),
                                    ("page_serves_previous_artifact", "previous_artifact"), ("cache_indirection", "previous_artifact")):
                result = client.post("/chat", json={"session_id": scenario, "question": QUESTION, "scenario": scenario, "team": True}).json()
                self.assertEqual((result["status"], result["cause"], result["review"]["status"]), ("confirmed", cause, "approved"))
                self.assertEqual(result["reviewer_model_calls"], 2)
                self.assertTrue(result["review"]["history"][0]["source_reads"])

    def test_bad_cause_returns_then_corrects(self):
        with TemporaryDirectory() as folder, TestClient(create_app(folder, TeamModel(wrong_first=True))) as client:
            result = client.post("/chat", json={"session_id": "return", "question": QUESTION, "team": True}).json()
            self.assertEqual(result["status"], "confirmed")
            self.assertEqual(result["cause"], "scope")
            self.assertEqual(result["review"]["rounds"], 2)
            self.assertTrue(any(item["status"] == "returned" for item in result["review"]["history"]))

    def test_forged_approval_never_confirms(self):
        with TemporaryDirectory() as folder, TestClient(create_app(folder, TeamModel(forged_approval=True))) as client:
            result = client.post("/chat", json={"session_id": "forge", "question": QUESTION, "team": True}).json()
            self.assertEqual(result["status"], "insufficient_evidence")
            self.assertEqual(result["review"]["status"], "exhausted")

    def test_active_retrieval_and_explicit_hybrid_fallback(self):
        with TemporaryDirectory() as folder, TestClient(create_app(folder, TeamModel(search=True))) as client:
            result = client.post("/chat", json={"session_id": "rag", "question": QUESTION, "team": True, "retrieval": "hybrid"}).json()
            self.assertEqual(result["status"], "confirmed")
            self.assertEqual(len(result["retrieval_trace"]), 2)
            self.assertTrue(result["retrieval_trace"][-1]["degraded"])
            self.assertTrue(any(row["tool"] == "search_runbook" for row in result["decisions"]))

    def test_new_turn_clears_review_approval(self):
        with TemporaryDirectory() as folder, TestClient(create_app(folder, TeamModel())) as client:
            first = client.post("/chat", json={"session_id": "same", "question": QUESTION, "team": True}).json()
            second = client.post("/chat", json={"session_id": "same", "question": QUESTION, "mode": "rules"}).json()
            self.assertEqual(first["review"]["status"], "approved")
            self.assertEqual(second["review"]["status"], "not_requested")
            self.assertEqual(second["reviewer_model_calls"], 0)
            self.assertNotEqual(first["investigation_id"], second["investigation_id"])

    def test_team_requires_agent_mode_and_strict_vector_requires_index(self):
        with TemporaryDirectory() as folder, TestClient(create_app(folder, TeamModel())) as client:
            self.assertEqual(client.post("/chat", json={"session_id": "invalid", "question": QUESTION, "team": True, "mode": "rules"}).status_code, 422)
            self.assertEqual(client.post("/chat", json={"session_id": "vector", "question": QUESTION, "retrieval": "vector"}).status_code, 503)


if __name__ == "__main__":
    unittest.main()
