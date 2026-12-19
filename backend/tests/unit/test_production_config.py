"""Production configuration validation and hardening behaviour (no network, no PostgreSQL)."""
import asyncio
import os
import unittest
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import main
from app.config import cors_origins, validate_runtime_config
from app.integrations.groq_client import GroqClient
from app.integrations.hindsight_memory import HindsightMemory

VALID = {
    "OPSMEMORY_ENV": "production",
    "OPSMEMORY_API_KEYS": "a" * 24 + ":alice:sre," + "b" * 24 + ":bob:viewer",
    "POSTGRES_PASSWORD": "S3curePassw0rd!",
    "DATABASE_URL": "postgresql://postgres:S3curePassw0rd%21@db:5432/opsmemory",
    "GROQ_API_KEY": "gsk_" + "x" * 20,
    "HINDSIGHT_BASE_URL": "https://api.hindsight.ai",
    "HINDSIGHT_API_KEY": "hsk_" + "y" * 20,
    "OPSMEMORY_USE_ADAPTER_REGISTRY": "true",
    "OPSMEMORY_INGEST_SYNTHETIC": "false",
    "OPSMEMORY_ENABLE_DEMO_ADAPTER": "false",
    "CANARY_BASE_URL": "http://canary:8081",
    "CANARY_REMEDIATION_TOKEN": "t" * 24,
    "GATEWAY_BASE_URL": "http://gateway:8082",
    "GATEWAY_REMEDIATION_TOKEN": "g" * 24,
}


class ProductionConfigTests(unittest.TestCase):
    def test_valid_configuration_passes(self):
        self.assertEqual(validate_runtime_config(dict(VALID)), [])

    def test_non_production_is_not_restricted(self):
        self.assertEqual(validate_runtime_config({}), [])
        self.assertEqual(validate_runtime_config({"OPSMEMORY_ENV": "development"}), [])

    def test_production_rejects_unsafe_configuration_without_leaking_values(self):
        cases = [
            ("missing groq key", {"GROQ_API_KEY": ""}, "GROQ_API_KEY"),
            ("placeholder postgres password", {"POSTGRES_PASSWORD": "replace-with-a-long-random-password"}, "POSTGRES_PASSWORD"),
            ("weak api key", {"OPSMEMORY_API_KEYS": "short:alice:admin"}, "OPSMEMORY_API_KEYS"),
            ("synthetic ingestion", {"OPSMEMORY_INGEST_SYNTHETIC": "true"}, "OPSMEMORY_INGEST_SYNTHETIC"),
            ("demo adapter", {"OPSMEMORY_ENABLE_DEMO_ADAPTER": "true"}, "OPSMEMORY_ENABLE_DEMO_ADAPTER"),
            ("registry disabled", {"OPSMEMORY_USE_ADAPTER_REGISTRY": "false"}, "OPSMEMORY_USE_ADAPTER_REGISTRY"),
            ("wildcard cors", {"OPSMEMORY_CORS_ORIGINS": "*"}, "OPSMEMORY_CORS_ORIGINS"),
            ("plain http hindsight", {"HINDSIGHT_BASE_URL": "http://api.hindsight.ai"}, "HINDSIGHT_BASE_URL"),
            ("missing remediation token length", {"CANARY_REMEDIATION_TOKEN": "short"}, "CANARY_REMEDIATION_TOKEN"),
            ("bad timeout", {"GROQ_TIMEOUT_S": "zero"}, "GROQ_TIMEOUT_S"),
        ]
        for name, override, expected in cases:
            with self.subTest(name):
                env = {**VALID, **override}
                with self.assertRaises(RuntimeError) as caught:
                    validate_runtime_config(env)
                message = str(caught.exception)
                self.assertIn(expected, message)
                # Never echo the supplied secret values in the failure message.
                for field in ("GROQ_API_KEY", "POSTGRES_PASSWORD", "HINDSIGHT_API_KEY", "CANARY_REMEDIATION_TOKEN"):
                    value = env[field]
                    if value and value not in {"false", "true"}:
                        self.assertNotIn(value, message)

    def test_database_url_without_password_is_rejected(self):
        env = {**VALID, "DATABASE_URL": "postgresql://postgres@db:5432/opsmemory"}
        with self.assertRaisesRegex(RuntimeError, "DATABASE_URL"):
            validate_runtime_config(env)

    def test_cors_origins_parsing(self):
        env = {"OPSMEMORY_CORS_ORIGINS": "https://a.example.com/, https://b.example.com"}
        self.assertEqual(cors_origins(env), ["https://a.example.com", "https://b.example.com"])

    def test_provider_clients_read_env_timeouts(self):
        with patch.dict(os.environ, {"GROQ_TIMEOUT_S": "12.5", "GROQ_MAX_RETRIES": "4",
                                     "HINDSIGHT_TIMEOUT": "11.5", "HINDSIGHT_MAX_RETRIES": "2"}):
            groq = GroqClient("k", url="http://127.0.0.1:1/")
            self.assertEqual((groq.timeout, groq.max_retries), (12.5, 4))
            memory = HindsightMemory(base_url="http://127.0.0.1:1")
            self.assertEqual((memory.timeout, memory.max_retries), (11.5, 2))


class ApiHardeningTests(unittest.TestCase):
    def setUp(self):
        self.env = patch.dict(os.environ, {"OPSMEMORY_API_KEYS": "viewer-key-123456:bob:viewer,admin-key-123456:root:admin",
                                           "OPSMEMORY_CORS_ORIGINS": ""})
        self.env.start()
        main._rl.__init__(10_000)
        main._auth_fail.__init__(10)
        self.c = TestClient(main.app)

    def tearDown(self):
        self.env.stop()

    def test_cors_allowlist_and_preflight(self):
        with patch.dict(os.environ, {"OPSMEMORY_CORS_ORIGINS": "https://console.example.com"}):
            allowed = self.c.get("/health", headers={"Origin": "https://console.example.com"})
            self.assertEqual(allowed.headers.get("access-control-allow-origin"), "https://console.example.com")
            self.assertIn("Origin", allowed.headers.get("vary", ""))
            preflight = self.c.options("/events", headers={
                "Origin": "https://console.example.com",
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": "X-API-Key",
            })
            self.assertEqual(preflight.status_code, 204)
            self.assertIn("X-API-Key", preflight.headers.get("access-control-allow-headers", ""))
            evil = self.c.get("/health", headers={"Origin": "https://evil.example"})
            self.assertIsNone(evil.headers.get("access-control-allow-origin"))

    def test_production_blocks_api_docs(self):
        self.assertEqual(self.c.get("/openapi.json").status_code, 200)
        with patch.dict(os.environ, {"OPSMEMORY_ENV": "production"}):
            for path in ("/docs", "/redoc", "/openapi.json"):
                self.assertEqual(self.c.get(path).status_code, 404, path)

    def test_hsts_only_on_https(self):
        self.assertIsNone(self.c.get("/health").headers.get("strict-transport-security"))
        secure = TestClient(main.app, base_url="https://testserver")
        self.assertIn("max-age=31536000", secure.get("/health").headers.get("strict-transport-security", ""))

    def test_request_id_echoed_or_generated(self):
        echoed = self.c.get("/health", headers={"X-Request-ID": "req-123_abc"})
        self.assertEqual(echoed.headers.get("x-request-id"), "req-123_abc")
        generated = self.c.get("/health", headers={"X-Request-ID": "bad id!*"})
        self.assertRegex(generated.headers.get("x-request-id", ""), r"^[0-9a-f]{32}$")

    def test_security_headers_present_on_rate_limited_response(self):
        main._rl.__init__(1)
        self.assertEqual(self.c.get("/health").status_code, 200)
        limited = self.c.get("/health")
        self.assertEqual(limited.status_code, 429)
        self.assertIn("default-src 'self'", limited.headers.get("content-security-policy", ""))
        self.assertEqual(limited.headers.get("x-content-type-options"), "nosniff")

    def test_metrics_expose_readiness_and_provider_gauges(self):
        body = self.c.get("/metrics").text
        self.assertIn("opsmemory_ready", body)
        self.assertIn("opsmemory_provider_up", body)

    def test_timeout_middleware_returns_504(self):
        mini = FastAPI()
        mini.add_middleware(main.RequestTimeoutMiddleware)

        @mini.get("/slow")
        async def slow():
            await asyncio.sleep(0.3)
            return {"ok": True}

        with patch.dict(os.environ, {"OPSMEMORY_REQUEST_TIMEOUT_S": "0.05"}):
            self.assertEqual(TestClient(mini).get("/slow").status_code, 504)
        with patch.dict(os.environ, {"OPSMEMORY_REQUEST_TIMEOUT_S": "0"}):
            self.assertEqual(TestClient(mini).get("/slow").status_code, 200)

    def test_startup_validation_fails_closed_in_production(self):
        unsafe = {"OPSMEMORY_ENV": "production", "GROQ_API_KEY": "", "DATABASE_URL": "",
                  "POSTGRES_PASSWORD": "", "HINDSIGHT_BASE_URL": "", "HINDSIGHT_API_KEY": "",
                  "OPSMEMORY_API_KEYS": ""}
        with patch.dict(os.environ, unsafe):
            with self.assertRaises(RuntimeError) as caught:
                with TestClient(main.app):
                    pass
        self.assertIn("GROQ_API_KEY", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
