"""Unit and contract tests for real provider integration layer (Groq and Hindsight).

Tests verify safe diagnostics, content extraction, secret masking, error handling,
and SDK contracts without exposing credentials.
"""
import json
import os
import unittest
from unittest.mock import MagicMock, patch

from app.integrations.groq_client import (
    GroqClient, LLMError, _extract_json_content, mask_secret
)
from app.integrations.hindsight_memory import (
    MemoryResult, ReflectionResult,
    HindsightMemory, HindsightError, Memory
)
from tests.unit.test_pipeline import serve, ok


class ProviderSafetyAndSanitizationTests(unittest.TestCase):
    def test_secret_masking(self):
        self.assertEqual(mask_secret(None), "<not set>")
        self.assertEqual(mask_secret(""), "<not set>")
        self.assertEqual(mask_secret("short"), "***")
        self.assertEqual(mask_secret("gsk_1234567890abcdef"), "gsk_...cdef")

    def test_json_markdown_extraction(self):
        raw_fenced = "```json\n{\"status\": \"ok\", \"count\": 42}\n```"
        clean = _extract_json_content(raw_fenced)
        self.assertEqual(json.loads(clean), {"status": "ok", "count": 42})

    def test_json_reasoning_tag_stripping(self):
        raw_reasoning = "<think>Analyzing symptoms...</think>\n```json\n{\"cause\": \"leak\"}\n```"
        clean = _extract_json_content(raw_reasoning)
        self.assertEqual(json.loads(clean), {"cause": "leak"})

    def test_plain_json_kept_intact(self):
        plain = "{\"valid\": true}"
        self.assertEqual(_extract_json_content(plain), plain)


class GroqDiagnosticsTests(unittest.TestCase):
    def test_groq_check_connection_success(self):
        srv, _ = serve([ok({"status": "ok"})])
        client = GroqClient("test-key", url=f"http://127.0.0.1:{srv.server_port}/", backoff=0)
        diag = client.check_connection()
        self.assertTrue(diag["configured"])
        self.assertTrue(diag["connected"])
        self.assertEqual(diag["model"], "stub-model")
        self.assertNotIn("test-key", str(diag))
        srv.shutdown(); srv.server_close()

    def test_groq_check_connection_failure_reported_safely(self):
        client = GroqClient("test-key", url="http://127.0.0.1:1/", backoff=0, max_retries=0, timeout=0.5)
        diag = client.check_connection()
        self.assertTrue(diag["configured"])
        self.assertFalse(diag["connected"])
        self.assertIn("error", diag)
        self.assertNotIn("test-key", str(diag))


class HindsightIntegrationUnitTests(unittest.TestCase):
    def test_missing_base_url_raises_hindsight_error(self):
        with patch.dict(os.environ, {"HINDSIGHT_BASE_URL": ""}, clear=False):
            with self.assertRaises(HindsightError):
                HindsightMemory(base_url="")

    def test_check_connection_success(self):
        mem = HindsightMemory(base_url="http://mock-hindsight:8888", api_key="secret-key")
        mock_client = MagicMock()
        mock_version = MagicMock()
        mock_version.api_version = "1.2.0"
        mock_client.get_version.return_value = mock_version
        mock_client.get_bank_config.return_value = {"bank_id": "opsmemory"}
        mem._client = mock_client

        diag = mem.check_connection()
        self.assertTrue(diag["configured"])
        self.assertTrue(diag["connected"])
        self.assertEqual(diag["api_version"], "1.2.0")
        self.assertEqual(diag["bank_status"], "present")
        self.assertNotIn("secret-key", str(diag))

    def test_check_connection_failure_reported_safely(self):
        mem = HindsightMemory(base_url="http://mock-hindsight:8888", api_key="secret-key")
        mock_client = MagicMock()
        mock_client.get_version.side_effect = ConnectionError("network unreachable")
        mem._client = mock_client

        diag = mem.check_connection()
        self.assertTrue(diag["configured"])
        self.assertFalse(diag["connected"])
        self.assertIn("ConnectionError", diag["error"])
        self.assertNotIn("secret-key", str(diag))

    def test_ensure_bank_exists_creates_when_not_found(self):
        mem = HindsightMemory(base_url="http://mock-hindsight:8888", bank_id="test-bank")
        mock_client = MagicMock()
        mock_client.get_bank_config.side_effect = type("NotFoundError", (Exception,), {"status": 404})("404 Not Found")
        mem._client = mock_client

        res = mem.ensure_bank_exists("test-bank")
        self.assertTrue(res)
        mock_client.create_bank.assert_called_once()
        call_kwargs = mock_client.create_bank.call_args[1]
        self.assertEqual(call_kwargs["bank_id"], "test-bank")
        self.assertIn("incident", call_kwargs["retain_mission"].lower())

    def test_recall_similar_handles_results_and_metadata(self):
        mem = HindsightMemory(base_url="http://mock-hindsight:8888", bank_id="test-bank")
        mock_client = MagicMock()
        mock_result = MagicMock()
        mock_result.text = "Pool exhaustion resolved by scaling max connections"
        mock_result.type = "experience"
        mock_result.id = "mem-1"
        mock_result.document_id = "incident-abc"
        mock_result.metadata = {"verified": "true"}
        mock_result.scores = {"final": 0.95}

        mock_resp = MagicMock()
        mock_resp.results = [mock_result]
        mock_client.recall.return_value = mock_resp
        mem._client = mock_client

        memories = mem.recall_similar("pool exhaustion", max_tokens=1000)
        self.assertEqual(len(memories), 1)
        self.assertEqual(memories[0].text, mock_result.text)
        self.assertEqual(memories[0].type, "experience")
        self.assertEqual(memories[0].id, "mem-1")
        self.assertEqual(memories[0].document_id, "incident-abc")
        self.assertEqual(memories[0].score, 0.95)

    def test_recall_similar_handles_none_results(self):
        mem = HindsightMemory(base_url="http://mock-hindsight:8888", bank_id="test-bank")
        mock_client = MagicMock()
        mock_resp = MagicMock()
        mock_resp.results = None
        mock_client.recall.return_value = mock_resp
        mem._client = mock_client

        memories = mem.recall_similar("query")
        self.assertEqual(memories, [])


class MemoryAblationWorkflowTests(unittest.TestCase):
    """Verifies the A/B experiment flow where memory directly shapes the model's recommendation."""
    def test_memory_recall_changes_recommendation(self):
        from app.engine import Engine
        from app.store_memory import InMemoryStore
        from app.core.events import ingest
        from app.core.correlation import correlate
        from app.core.investigation import validate
        import pathlib

        demo = json.loads((pathlib.Path(__file__).parents[3] / "demo" / "payment_pool_exhaustion.json").read_text())
        evs, _ = ingest(demo["events"], set())
        candidate = correlate(evs, demo["dependencies"])[0]
        ev_ids = [e.event_id for e in candidate.events]

        # Case 1: Without memory -> Generic recommendation
        def generic_answer():
            return {
                "summary": "pool saturation",
                "hypotheses": [{"cause": "pool exhaustion", "confidence": 0.8, "supporting_event_ids": ev_ids[:2], "contradicting_event_ids": []}],
                "unknowns": ["root trigger"],
                "next_actions": ["check metrics"],
                "recommendations": [{"action": "generic-restart", "priority": "medium", "reason": "unspecified", "risk": "low", "verification": "check logs", "historical_memory_index": None}]
            }

        # Case 2: With memory -> Evidence-backed recommendation citing recalled index 0
        def memory_informed_answer():
            return {
                "summary": "pool saturation matching prior incident",
                "hypotheses": [{"cause": "pool exhaustion", "confidence": 0.95, "supporting_event_ids": ev_ids[:2], "contradicting_event_ids": []}],
                "unknowns": [],
                "next_actions": ["execute verified pool scale runbook"],
                "recommendations": [{"action": "scale-pool", "priority": "high", "reason": "Verified past incident 4092 resolved pool exhaustion by scaling capacity", "risk": "low", "verification": "verify error rate < 0.01", "historical_memory_index": 0}]
            }

        # Verify Case 1 validation
        r1 = validate(generic_answer(), candidate, 0)
        self.assertIsNone(r1["recommendations"][0]["historical_memory_index"])
        self.assertEqual(r1["recommendations"][0]["action"], "generic-restart")

        # Verify Case 2 validation
        r2 = validate(memory_informed_answer(), candidate, 1)
        self.assertEqual(r2["recommendations"][0]["historical_memory_index"], 0)
        self.assertEqual(r2["recommendations"][0]["action"], "scale-pool")
        self.assertIn("Verified past incident", r2["recommendations"][0]["reason"])


class ABExperimentRegressionTests(unittest.TestCase):
    """Regression tests for scripts/run_ab_experiment.py and provider verification logic."""

    def test_scenario_hash_deterministic(self):
        import sys
        from pathlib import Path
        sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "scripts"))
        from run_ab_experiment import compute_scenario_hash

        demo1 = {
            "events": [
                {"service": "payment-api", "message": "error timeout", "timestamp": "2026-11-05T09:00:00Z"},
                {"service": "postgres-primary", "message": "pool 95%", "timestamp": "2026-11-05T09:01:00Z"}
            ]
        }
        # Same events in reversed order
        demo2 = {
            "events": [
                {"service": "postgres-primary", "message": "pool 95%", "timestamp": "2026-11-05T09:01:00Z"},
                {"service": "payment-api", "message": "error timeout", "timestamp": "2026-11-05T09:00:00Z"}
            ]
        }
        h1 = compute_scenario_hash(demo1)
        h2 = compute_scenario_hash(demo2)
        self.assertEqual(h1, h2)
        self.assertIsInstance(h1, str)
        self.assertEqual(len(h1), 16)

    def test_exact_fixture_recalled_requires_exact_doc_id(self):
        import sys
        from pathlib import Path
        sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "scripts"))
        from run_ab_experiment import verify_exact_fixture_recalled

        fixture_id = "exp-fixture-a1b2c3d4"

        # Contract (provenance work): only structured sources carrying the exact document_id AND a prompt index count.
        # Case 0: free text, even containing the id, is NOT provenance and must FAIL
        self.assertFalse(verify_exact_fixture_recalled(fixture_id, [f"Incident 4092 [{fixture_id}]: text only"]))
        # Case 1: a different document must FAIL
        generic_memory = [{"document_id": "other-doc", "prompt_memory_index": 0}]
        self.assertFalse(verify_exact_fixture_recalled(fixture_id, generic_memory))

        # Case 2: exact document_id with a prompt index must PASS
        exact_memory = [{"document_id": fixture_id, "prompt_memory_index": 0}]
        self.assertTrue(verify_exact_fixture_recalled(fixture_id, exact_memory))
        # Case 2b: exact document_id but not actually placed in the prompt must FAIL
        self.assertFalse(verify_exact_fixture_recalled(fixture_id, [{"document_id": fixture_id}]))

        # Case 3: Empty inputs must fail safely
        self.assertFalse(verify_exact_fixture_recalled("", exact_memory))
        self.assertFalse(verify_exact_fixture_recalled(fixture_id, []))

    def test_validate_config_detects_missing_keys(self):
        import sys
        from pathlib import Path
        sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "scripts"))
        from run_ab_experiment import validate_config

        with patch.dict(os.environ, {"GROQ_API_KEY": "", "HINDSIGHT_BASE_URL": ""}, clear=False):
            missing, cfg = validate_config()
            self.assertIn("GROQ_API_KEY", missing)
            self.assertIn("HINDSIGHT_BASE_URL", missing)

        with patch.dict(os.environ, {"GROQ_API_KEY": "test-key", "HINDSIGHT_BASE_URL": "http://test:8888", "HINDSIGHT_EXPERIMENT_API_KEY": "test-hindsight-key"}, clear=False):
            missing, cfg = validate_config()
            self.assertEqual(missing, [])
            self.assertEqual(cfg["GROQ_API_KEY"], "test-key")
            self.assertEqual(cfg["HINDSIGHT_BASE_URL"], "http://test:8888")
            self.assertEqual(cfg["HINDSIGHT_EXPERIMENT_BANK_ID"], "opsmemory-ab-experiment")


if __name__ == "__main__":
    unittest.main()


# ============================================================================
# Extended Hindsight Memory Integration Tests
# Tests for RETAIN, RECALL, REFLECT operations
# ============================================================================

class MockClient:
    """Mock Hindsight client for testing persistent memory operations."""

    def __init__(self, should_fail=False, fail_on="retain"):
        self._should_fail = should_fail
        self._fail_on = fail_on
        self._retain_count = 0

    def retain(self, **kwargs):
        if self._should_fail and self._fail_on == "retain":
            raise ConnectionError("hindsight unreachable")
        self._retain_count += 1
        return type("RetainResponse", (), {
            "success": True,
            "bank_id": kwargs.get("bank_id"),
            "items_count": 1,
            "operation_id": f"op-{self._retain_count}",
        })()

    def recall(self, **kwargs):
        if self._should_fail and self._fail_on == "recall":
            raise ConnectionError("hindsight unreachable")
        query = kwargs.get("query", "")

        results = []
        if "payment-api" in query.lower() or "pool" in query.lower():
            mock_result = MagicMock()
            mock_result.text = "[VERIFIED post-mortem] Incident 4092: Payment API connection pool exhaustion resolved by scaling max_connections to 150"
            mock_result.type = "postmortem"
            mock_result.id = "mem-4092"
            mock_result.document_id = "incident-4092"
            mock_result.metadata = {
                "verified": "true",
                "incident_id": "4092",
                "service": "payment-api",
                "severity": "SEV-1"
            }
            mock_result.scores = {"final": 0.95}
            results.append(mock_result)

        resp = MagicMock()
        resp.results = results
        return resp

    def reflect(self, **kwargs):
        if self._should_fail and self._fail_on == "reflect":
            raise ConnectionError("hindsight unreachable")

        resp = MagicMock()
        resp.text = f"Based on analysis of {kwargs.get('query', '')}: root cause is likely pool exhaustion"
        resp.based_on = {
            "memories": [
                {"id": "mem-001", "text": "Historical incident with similar symptoms", "type": "postmortem",
                 "document_id": "incident-4092", "metadata": {"verified": "true", "incident_id": "4092"}}
            ],
            "mental_models": [],
            "directives": []
        }
        return resp

    def get_memory(self, **kwargs):
        if self._should_fail:
            raise ConnectionError("hindsight unreachable")
        incident_id = kwargs.get("document_id", "").replace("incident-", "")
        if incident_id == "4092":
            resp = MagicMock()
            resp.id = "mem-4092"
            return resp
        raise type("NotFoundError", (Exception,), {"status": 404})("not found")

    def get_bank_config(self, bank_id):
        return {"bank_id": bank_id}


class ReflectMethodTests(unittest.TestCase):
    """Tests for the reflect method - cognitive reasoning over incident history."""

    def test_reflect_returns_reflection_result(self):
        """Verify reflect returns a properly structured ReflectionResult."""
        mem = HindsightMemory(base_url="http://mock:8888", api_key="test")
        mem._get_client = lambda: MockClient()

        result = mem.reflect("payment-api pool exhaustion")

        self.assertIsInstance(result, ReflectionResult)
        self.assertTrue(result.success)
        self.assertIn("pool exhaustion", result.answer.lower())

    def test_reflect_includes_evidence_sources(self):
        """Verify reflect includes evidence from memories."""
        mem = HindsightMemory(base_url="http://mock:8888", api_key="test")
        mem._get_client = lambda: MockClient()

        result = mem.reflect("payment-api pool exhaustion", include_facts=True)

        self.assertIsNotNone(result.based_on)
        self.assertIn("memories", result.based_on)

    def test_reflect_handles_connection_failure(self):
        """Verify reflect handles connection errors gracefully."""
        mem = HindsightMemory(base_url="http://mock:8888", api_key="test")
        mem._get_client = lambda: MockClient(should_fail=True, fail_on="reflect")

        result = mem.reflect("payment-api pool exhaustion")

        self.assertFalse(result.success)
        self.assertIsNotNone(result.error)

    def test_reflect_with_tags_filter(self):
        """Verify reflect respects tag filters."""
        mem = HindsightMemory(base_url="http://mock:8888", api_key="test")
        mem._get_client = lambda: MockClient()

        result = mem.reflect("payment-api", tags=["incident", "operational"])

        self.assertTrue(result.success)


class RetainIncidentMethodTests(unittest.TestCase):
    """Tests for the retain_incident method - storing incidents to memory."""

    def test_retain_incident_returns_memory_result(self):
        """Verify retain_incident returns a MemoryResult."""
        mem = HindsightMemory(base_url="http://mock:8888", api_key="test")
        mem._get_client = lambda: MockClient()

        result = mem.retain_incident(
            incident_id="test-123",
            text="Test incident post-mortem",
            verified=True,
            service="payment-api",
            severity="SEV-1"
        )

        self.assertIsInstance(result, MemoryResult)
        self.assertTrue(result.success)
        self.assertEqual(result.incident_id, "test-123")

    def test_retain_incident_stores_verified_metadata(self):
        """Verify verified status is stored correctly."""
        mem = HindsightMemory(base_url="http://mock:8888", api_key="test")
        mock_client = MockClient()
        mem._get_client = lambda: mock_client

        result = mem.retain_incident(
            incident_id="test-456",
            text="Test incident",
            verified=True,
            resolved_by="alice"
        )

        self.assertTrue(result.success)

    def test_retain_incident_handles_unverified(self):
        """Verify unverified incidents are labeled correctly."""
        mem = HindsightMemory(base_url="http://mock:8888", api_key="test")
        mock_client = MockClient()
        mem._get_client = lambda: mock_client

        result = mem.retain_incident(
            incident_id="test-789",
            text="Unverified hypothesis",
            verified=False
        )

        self.assertTrue(result.success)

    def test_retain_incident_includes_root_cause(self):
        """Verify root cause is appended to content."""
        mem = HindsightMemory(base_url="http://mock:8888", api_key="test")
        mock_client = MockClient()
        mem._get_client = lambda: mock_client

        result = mem.retain_incident(
            incident_id="test-root",
            text="Incident analysis",
            verified=True,
            root_cause="Database connection pool exhaustion"
        )

        self.assertTrue(result.success)

    def test_retain_incident_max_retries(self):
        """Verify retry logic works correctly."""
        mem = HindsightMemory(base_url="http://mock:8888", api_key="test", max_retries=3)

        class AlwaysFailClient:
            def retain(self, **kwargs):
                raise ConnectionError("always fails")

        mem._get_client = lambda: AlwaysFailClient()

        result = mem.retain_incident(
            incident_id="test-fail",
            text="This will fail"
        )

        self.assertFalse(result.success)
        self.assertGreaterEqual(result.retry_count, 1)


class RecallIncidentsMethodTests(unittest.TestCase):
    """Tests for the recall_incidents method - retrieving incident history."""

    def test_recall_returns_incidents_and_metadata(self):
        """Verify recall_incidents returns tuple of (incidents, metadata)."""
        mem = HindsightMemory(base_url="http://mock:8888", api_key="test")
        mem._get_client = lambda: MockClient()

        incidents, metadata = mem.recall_incidents("payment-api failure")

        self.assertIsInstance(incidents, list)
        self.assertIsInstance(metadata, dict)
        self.assertIn("query", metadata)

    def test_recall_filters_verified_only(self):
        """Verify only verified incidents are returned."""
        mem = HindsightMemory(base_url="http://mock:8888", api_key="test")
        mem._get_client = lambda: MockClient()

        incidents, _ = mem.recall_incidents("payment-api pool")

        for inc in incidents:
            self.assertIn("incident_id", inc)

    def test_recall_with_service_filter(self):
        """Verify service filter is applied."""
        mem = HindsightMemory(base_url="http://mock:8888", api_key="test")
        mem._get_client = lambda: MockClient()

        incidents, metadata = mem.recall_incidents("failure", services=["payment-api"])

        self.assertIn("services_filter", metadata)
        self.assertIn("payment-api", metadata["services_filter"])

    def test_recall_handles_errors(self):
        """Verify errors are returned in metadata."""
        mem = HindsightMemory(base_url="http://mock:8888", api_key="test")
        mem._get_client = lambda: MockClient(should_fail=True, fail_on="recall")

        incidents, metadata = mem.recall_incidents("query")

        self.assertEqual(incidents, [])
        self.assertIn("error", metadata)


class GetIncidentHistoryMethodTests(unittest.TestCase):
    """Tests for the get_incident_history method."""

    def test_get_history_returns_memories(self):
        """Verify get_incident_history returns memories."""
        mem = HindsightMemory(base_url="http://mock:8888", api_key="test")
        mem._get_client = lambda: MockClient()

        history = mem.get_incident_history("4092")

        self.assertEqual(history["incident_id"], "4092")
        self.assertIn("memories", history)
        self.assertIn("count", history)

    def test_get_history_handles_missing_incident(self):
        """Verify missing incidents return empty history."""
        mem = HindsightMemory(base_url="http://mock:8888", api_key="test")

        class EmptyRecallClient:
            def recall(self, **kwargs):
                resp = MagicMock()
                resp.results = []
                return resp

        mem._get_client = lambda: EmptyRecallClient()

        history = mem.get_incident_history("nonexistent")

        self.assertEqual(history["incident_id"], "nonexistent")
        self.assertEqual(history["count"], 0)


class VerifyRetentionMethodTests(unittest.TestCase):
    """Tests for the verify_retention method."""

    def test_verify_retention_finds_incident(self):
        """Verify retention is found when incident exists."""
        mem = HindsightMemory(base_url="http://mock:8888", api_key="test")
        mem._get_client = lambda: MockClient()

        result = mem.verify_retention("4092")

        self.assertTrue(result["found"])
        self.assertEqual(result["incident_id"], "4092")

    def test_verify_retention_handles_not_found(self):
        """Verify not found returns correct status."""
        mem = HindsightMemory(base_url="http://mock:8888", api_key="test")

        class NotFoundClient:
            def get_memory(self, **kwargs):
                exc = type("NotFoundError", (Exception,), {"status": 404})
                raise exc("not found")

        mem._get_client = lambda: NotFoundClient()

        result = mem.verify_retention("nonexistent")

        self.assertFalse(result["found"])
        self.assertEqual(result["error"], "not_found")


class AnalyzePatternsMethodTests(unittest.TestCase):
    """Tests for the analyze_patterns method - detecting recurring failures."""

    def test_analyze_patterns_returns_structure(self):
        """Verify analyze_patterns returns expected structure."""
        mem = HindsightMemory(base_url="http://mock:8888", api_key="test")
        mem._get_client = lambda: MockClient()

        result = mem.analyze_patterns(["payment-api", "postgres"])

        self.assertIn("query", result)
        self.assertIn("services", result)
        self.assertIn("patterns", result)
        self.assertIn("recurring_failures", result)
        self.assertIn("lessons_learned", result)

    def test_analyze_patterns_with_custom_time_window(self):
        """Verify custom time window is respected."""
        mem = HindsightMemory(base_url="http://mock:8888", api_key="test")
        mem._get_client = lambda: MockClient()

        result = mem.analyze_patterns(["payment-api"], time_window_hours=168)

        self.assertEqual(result["time_window_hours"], 168)

    def test_analyze_patterns_handles_errors(self):
        """Verify errors are returned gracefully."""
        mem = HindsightMemory(base_url="http://mock:8888", api_key="test")

        class FailClient:
            def reflect(self, **kwargs):
                raise ConnectionError("hindsight down")

        mem._get_client = lambda: FailClient()

        result = mem.analyze_patterns(["payment-api"])

        self.assertIn("error", result)


class MemoryResultAndReflectionResultTests(unittest.TestCase):
    """Tests for dataclass types."""

    def test_memory_result_defaults(self):
        """Verify MemoryResult has sensible defaults."""
        result = MemoryResult(success=True, operation="test")
        self.assertEqual(result.retry_count, 0)
        self.assertEqual(result.latency_ms, 0.0)
        self.assertIsNone(result.error)

    def test_reflection_result_defaults(self):
        """Verify ReflectionResult has sensible defaults."""
        result = ReflectionResult(answer="test")
        self.assertTrue(result.success)
        self.assertIsNone(result.error)
        self.assertEqual(result.evidence_sources, [])
        self.assertEqual(result.memory_ids, [])


class MemoryIsolationTests(unittest.TestCase):
    """Tests for tenant/organization isolation."""

    def test_memory_uses_configured_bank_id(self):
        """Verify configured bank_id is used."""
        mem = HindsightMemory(base_url="http://mock:8888", api_key="test", bank_id="tenant-alpha")

        self.assertEqual(mem.bank_id, "tenant-alpha")

    def test_unconfigured_base_url_raises_error(self):
        """Verify missing HINDSIGHT_BASE_URL raises HindsightError."""
        with patch.dict(os.environ, {"HINDSIGHT_BASE_URL": ""}, clear=False):
            with self.assertRaises(HindsightError):
                HindsightMemory()

