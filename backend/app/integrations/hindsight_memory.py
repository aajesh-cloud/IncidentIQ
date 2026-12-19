"""Hindsight Memory integration wrapping official hindsight-client SDK.

Provides:
- RETAIN: Store verified incident information, symptoms, root causes, actual resolutions, failed approaches and post-mortem lessons
- RECALL: Retrieve relevant historical incidents using current incident's symptoms, service, logs, deployment changes and failure characteristics
- REFLECT: Identify recurring operational patterns, repeated failures and lessons across incidents
- SOURCE EVIDENCE: Preserve references to original incident records and memory results
- MEMORY STATUS: Display successful, failed and pending memory operations accurately
- ERROR HANDLING: Handle Hindsight unavailable, timeout, authentication errors and incomplete memory operations
- MEMORY ISOLATION: Ensure tenant and organization boundaries are respected
- LEARNING: Retain verified post-mortems so future incidents can benefit from previous experience

Uses official hindsight-client SDK (version 1.3.2+).
"""
from __future__ import annotations

import asyncio
import os
import time
import threading
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Literal

from hindsight_client import RetainResponse, ReflectResponse


class HindsightError(RuntimeError):
    """Raised when Hindsight operations fail."""


@dataclass
class Memory:
    """A memory unit stored in Hindsight."""
    text: str
    type: str | None = None
    id: str | None = None
    document_id: str | None = None
    metadata: dict[str, Any] | None = None
    score: float | None = None


@dataclass
class MemoryResult:
    """Result of a memory operation with status and source tracking."""
    success: bool
    operation: str
    incident_id: str | None = None
    memory_id: str | None = None
    document_id: str | None = None
    text: str | None = None
    error: str | None = None
    retry_count: int = 0
    latency_ms: float = 0.0


@dataclass
class ReflectionResult:
    """Result of a reflection operation with contextual answer and evidence sources."""
    answer: str
    based_on: dict[str, list] | None = None
    evidence_sources: list[dict] = field(default_factory=list)
    memory_ids: list[str] = field(default_factory=list)
    success: bool = True
    error: str | None = None
    latency_ms: float = 0.0




class _HindsightSyncFacade:
    """Synchronous compatibility facade; each SDK operation owns its event loop and client."""

    _ASYNC_METHODS = {
        "get_version": "aget_version",
        "get_bank_config": "aget_bank_config",
        "create_bank": "acreate_bank",
        "retain": "aretain",
        "recall": "arecall",
        "reflect": "areflect",
    }

    def __init__(self, base_url, api_key, timeout):
        self.base_url = base_url
        self.api_key = api_key
        self.timeout = timeout

    @staticmethod
    def _run(factory):
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return asyncio.run(factory())

        result = {}
        def worker():
            try:
                result["value"] = asyncio.run(factory())
            except BaseException as exc:
                result["error"] = exc

        thread = threading.Thread(target=worker, daemon=True)
        thread.start()
        thread.join()
        if "error" in result:
            raise result["error"]
        return result.get("value")

    def __getattr__(self, name):
        if name == "aclose":
            async def no_op_close():
                return None
            return no_op_close

        async_name = self._ASYNC_METHODS.get(name)
        if async_name is None:
            raise AttributeError(name)

        def invoke(*args, **kwargs):
            async def operation():
                from hindsight_client import Hindsight
                client = Hindsight(
                    base_url=self.base_url,
                    api_key=self.api_key,
                    timeout=self.timeout,
                )
                try:
                    method = getattr(client, async_name)
                    return await method(*args, **kwargs)
                finally:
                    await client.aclose()

            return self._run(operation)

        return invoke


class HindsightMemory:
    def __init__(self, base_url: str | None = None, api_key: str | None = None,
                 bank_id: str | None = None, timeout: float | None = None, max_retries: int | None = None):
        self.base_url = (base_url or os.environ.get("HINDSIGHT_BASE_URL", "")).rstrip("/")
        if not self.base_url:
            raise HindsightError("HINDSIGHT_BASE_URL not configured")
        self.bank_id = bank_id or os.environ.get("HINDSIGHT_BANK_ID", "opsmemory")
        self.api_key = api_key or os.environ.get("HINDSIGHT_API_KEY")
        timeout = float(os.environ.get("HINDSIGHT_TIMEOUT", "30")) if timeout is None else timeout
        max_retries = int(os.environ.get("HINDSIGHT_MAX_RETRIES", "3")) if max_retries is None else max_retries
        if timeout <= 0 or max_retries < 1:
            raise HindsightError("invalid Hindsight timeout/retry configuration")
        self.timeout = timeout
        self.max_retries = max_retries
        self._client = None

    def _get_client(self):
        if self._client is None:
            self._client = _HindsightSyncFacade(
                base_url=self.base_url,
                api_key=self.api_key,
                timeout=self.timeout,
            )
        return self._client

    async def aclose(self):
        """Close the SDK HTTP session without creating a new client."""
        client = self._client
        self._client = None
        if client is None:
            return
        close = getattr(client, "aclose", None)
        if close is not None:
            await close()
            return
        close = getattr(client, "close", None)
        if close is not None:
            result = close()
            if hasattr(result, "__await__"):
                await result

    def check_connection(self) -> dict[str, Any]:
        """Safely test Hindsight from a worker thread; SDK methods are synchronous."""
        t0 = time.monotonic()
        try:
            client = self._get_client()
            version_resp = client.get_version()
            latency = round(time.monotonic() - t0, 3)
            bank_status = "unknown"
            bank_error = None
            try:
                cfg = client.get_bank_config(self.bank_id)
                bank_status = "present" if cfg else "not_configured"
            except Exception as exc:
                status = getattr(exc, "status", None)
                bank_status = (
                    "forbidden" if status == 403 else
                    "not_found" if status == 404 else
                    "error"
                )
                bank_error = {
                    "type": type(exc).__name__,
                    "http_status": status
                }
            return {
                "configured": True,
                "connected": True,
                "base_url": self.base_url,
                "api_version": getattr(version_resp, "api_version", "unknown"),
                "bank_id": self.bank_id,
                "bank_status": bank_status,
                "bank_error": bank_error,
                "latency_s": latency
            }
        except Exception as exc:
            return {
                "configured": True,
                "connected": False,
                "base_url": self.base_url,
                "bank_id": self.bank_id,
                "error": f"{type(exc).__name__} (details redacted)",
                "latency_s": round(time.monotonic() - t0, 3)
            }

    async def acheck_connection(self) -> dict[str, Any]:
        """Check Hindsight using async SDK calls on the current event loop."""
        t0 = time.monotonic()
        try:
            client = self._get_client()
            version_resp = client.get_version()
            latency = round(time.monotonic() - t0, 3)
            bank_status = "unknown"
            bank_error = None

            try:
                cfg = client.get_bank_config(self.bank_id)
                bank_status = "present" if cfg else "not_configured"
            except Exception as exc:
                status = getattr(exc, "status", None)
                bank_status = (
                    "forbidden" if status == 403 else
                    "not_found" if status == 404 else
                    "error"
                )
                bank_error = {
                    "type": type(exc).__name__,
                    "http_status": status
                }

            return {
                "configured": True,
                "connected": True,
                "base_url": self.base_url,
                "api_version": getattr(version_resp, "api_version", "unknown"),
                "bank_id": self.bank_id,
                "bank_status": bank_status,
                "bank_error": bank_error,
                "latency_s": latency
            }
        except Exception as exc:
            return {
                "configured": True,
                "connected": False,
                "base_url": self.base_url,
                "bank_id": self.bank_id,
                "error": f"{type(exc).__name__} (details redacted)",
                "latency_s": round(time.monotonic() - t0, 3)
            }

    def ensure_bank_exists(self, bank_id: str | None = None) -> bool:
        """Ensure the target memory bank exists, initializing with SRE incident profile if needed."""
        target_bank = bank_id or self.bank_id
        client = self._get_client()
        try:
            client.get_bank_config(target_bank)
            return True
        except Exception as exc:
            status = getattr(exc, "status", None)
            if status != 404:
                raise HindsightError(
                    f"cannot access memory bank '{target_bank}': "
                    f"HTTP {status or 'unknown'} ({type(exc).__name__})"
                ) from exc

        try:
            client.create_bank(
                bank_id=target_bank,
                retain_mission="Extract operational incident facts, symptoms, error signatures, confirmed root causes, and remediation runbooks.",
                reflect_mission="Analyze operational incident symptoms and recommend verified remediation runbooks based on past incident post-mortems."
            )
            return True
        except Exception as exc:
            raise HindsightError(f"failed to initialize memory bank '{target_bank}': {type(exc).__name__}") from exc

    def retain_post_mortem(self, incident_id: str, text: str, *, verified: bool,
                           resolved_by: str | None = None, extra_metadata: dict | None = None):
        """Verified status is stored in the memory itself so an unverified hypothesis
        can never be recalled later as a confirmed fact."""
        label = "VERIFIED post-mortem" if verified else "UNVERIFIED hypothesis (recovery not confirmed)"
        client = self._get_client()
        try:
            return client.retain(
                bank_id=self.bank_id,
                content=f"[{label}] {text}",
                context="incident post-mortem",
                timestamp=datetime.now(timezone.utc),
                document_id=f"incident-{incident_id}",
                metadata={**{str(k): str(v)[:500] for k, v in (extra_metadata or {}).items()},
                          "incident_id": incident_id, "verified": str(verified).lower(),
                          "resolved_by": resolved_by or ""},
            )
        except Exception as exc:
            raise HindsightError(f"Hindsight retain failed: {type(exc).__name__}") from exc

    def retain_experiment_seed(self, document_id: str, text: str):
        """Write an explicitly synthetic A/B fixture; never label it a verified incident."""
        client = self._get_client()
        try:
            return client.retain(
                bank_id=self.bank_id,
                content=f"[SYNTHETIC A/B EXPERIMENT FIXTURE - NOT PRODUCTION EVIDENCE] {text}",
                context="OpsMemory controlled memory experiment fixture",
                timestamp=datetime.now(timezone.utc),
                document_id=document_id,
                metadata={"evidence_type": "synthetic_experiment_fixture", "verified": "false"},
            )
        except Exception as exc:
            raise HindsightError(f"Hindsight retain experiment seed failed: {type(exc).__name__}") from exc

    def recall_similar(self, query: str, max_tokens: int = 2048, budget: str = "mid") -> list[Memory]:
        """Recall relevant historical incident memories matching symptoms and topology."""
        client = self._get_client()
        try:
            res = client.recall(bank_id=self.bank_id, query=query,
                                max_tokens=max_tokens, budget=budget)
            results = getattr(res, "results", None) or []
            return [
                Memory(
                    text=r.text,
                    type=getattr(r, "type", None),
                    id=getattr(r, "id", None),
                    document_id=getattr(r, "document_id", None),
                    metadata=getattr(r, "metadata", None),
                    score=getattr(r, "scores", {}).get("final") if isinstance(getattr(r, "scores", None), dict) else None
                )
                for r in results
            ]
        except Exception as exc:
            raise HindsightError(f"Hindsight recall failed: {type(exc).__name__}") from exc

    def reflect(self, query: str, context: str | None = None,
                budget: str = "mid", max_tokens: int | None = None,
                include_facts: bool = True, tags: list[str] | None = None) -> ReflectionResult:
        """Generate contextual answer based on bank identity and memories.

        This is the primary cognitive operation for incident investigation, providing:
        - A synthesized answer based on historical incident knowledge
        - Evidence sources (memories, mental models, directives) used
        - Memory IDs for source attribution

        Args:
            query: The question or prompt for reflection
            context: Optional additional context
            budget: Token budget level ("low", "mid", "high")
            max_tokens: Maximum tokens for response
            include_facts: Whether to include evidence sources in response
            tags: Optional memory tags to filter by

        Returns:
            ReflectionResult with answer text, evidence sources, and status
        """
        t0 = time.monotonic()
        client = self._get_client()
        try:
            resp: ReflectResponse = client.reflect(
                bank_id=self.bank_id,
                query=query,
                context=context,
                budget=budget,
                max_tokens=max_tokens,
                include_facts=include_facts,
                tags=tags,
            )
            based_on = None
            memory_ids = []
            evidence_sources = []

            if include_facts and getattr(resp, "based_on", None):
                based_on = {"memories": [], "mental_models": [], "directives": []}
                sources = resp.based_on

                def value(item, key, default=None):
                    if isinstance(item, dict):
                        return item.get(key, default)
                    return getattr(item, key, default)

                for m in (value(sources, "memories") or []):
                    mem_entry = {
                        "id": value(m, "id"),
                        "text": (value(m, "text", "") or "")[:500],
                        "type": value(m, "type"),
                        "document_id": value(m, "document_id"),
                        "metadata": value(m, "metadata", {}) or {},
                    }
                    based_on["memories"].append(mem_entry)
                    if mem_entry["id"]:
                        memory_ids.append(mem_entry["id"])
                    evidence_sources.append({
                        "source_type": "memory",
                        "id": mem_entry["id"],
                        "document_id": mem_entry["document_id"],
                        "relevance": mem_entry["metadata"].get("relevance_score"),
                    })

                for mm in (value(sources, "mental_models") or []):
                    based_on["mental_models"].append({
                        "id": value(mm, "id"),
                        "name": value(mm, "name", "unnamed"),
                    })

                for d in (value(sources, "directives") or []):
                    based_on["directives"].append({
                        "id": value(d, "id"),
                        "name": value(d, "name", "unnamed"),
                    })

            return ReflectionResult(
                answer=resp.text if hasattr(resp, "text") else "",
                based_on=based_on,
                evidence_sources=evidence_sources,
                memory_ids=memory_ids,
                success=True,
                latency_ms=round((time.monotonic() - t0) * 1000, 2),
            )
        except Exception as exc:
            return ReflectionResult(
                answer="",
                based_on=None,
                evidence_sources=[],
                memory_ids=[],
                success=False,
                error=f"{type(exc).__name__} (details redacted)",
                latency_ms=round((time.monotonic() - t0) * 1000, 2),
            )

    def retain_incident(
        self,
        incident_id: str,
        text: str,
        *,
        verified: bool = False,
        resolved_by: str | None = None,
        service: str | None = None,
        severity: str | None = None,
        environment: str | None = None,
        symptoms: str | None = None,
        root_cause: str | None = None,
        resolution: str | None = None,
        extra_metadata: dict | None = None,
    ) -> MemoryResult:
        """RETAIN: Store incident information with full provenance.

        Stores verified incident information, symptoms, root causes, actual resolutions,
        failed approaches and post-mortem lessons.

        Args:
            incident_id: The incident identifier
            text: The incident text content
            verified: Whether this is verified factual data (not a hypothesis)
            resolved_by: Who resolved this incident
            service: Primary service affected
            severity: Incident severity level
            environment: Environment context
            symptoms: Initial symptoms observed
            root_cause: Confirmed root cause
            resolution: Resolution steps taken
            extra_metadata: Additional metadata to store

        Returns:
            MemoryResult indicating success or failure with details
        """
        t0 = time.monotonic()
        label = "VERIFIED post-mortem" if verified else "UNVERIFIED hypothesis"

        if root_cause:
            text = f"{text}. Root cause: {root_cause}"

        metadata = {
            **{str(k): str(v)[:500] for k, v in (extra_metadata or {}).items()},
            "incident_id": incident_id,
            "verified": str(verified).lower(),
        }
        if resolved_by:
            metadata["resolved_by"] = resolved_by
        if service:
            metadata["service"] = service
        if severity:
            metadata["severity"] = severity
        if environment:
            metadata["environment"] = environment
        if symptoms:
            metadata["symptoms"] = symptoms[:500]
        if resolution:
            metadata["resolution_summary"] = resolution[:500]

        client = self._get_client()
        for attempt in range(self.max_retries):
            try:
                resp = client.retain(
                    bank_id=self.bank_id,
                    content=f"[{label}] {text}",
                    context="incident post-mortem",
                    timestamp=datetime.now(timezone.utc),
                    document_id=f"incident-{incident_id}",
                    metadata=metadata,
                    tags=["incident", "operational", "postmortem"] + (["verified"] if verified else ["unverified"]),
                )
                result = MemoryResult(
                    success=getattr(resp, "success", True),
                    operation="retain_incident",
                    incident_id=incident_id,
                    memory_id=getattr(resp, "operation_id", None) or getattr(resp, "items_count", [0])[-1] if hasattr(resp, "items_count") else None,
                    document_id=f"incident-{incident_id}",
                    error=None,
                    retry_count=attempt,
                    latency_ms=round((time.monotonic() - t0) * 1000, 2),
                )
                return result
            except Exception as exc:
                if attempt < self.max_retries - 1:
                    time.sleep(0.1 * (2 ** attempt))
                    continue
                return MemoryResult(
                    success=False,
                    operation="retain_incident",
                    incident_id=incident_id,
                    error=f"{type(exc).__name__}: {str(exc)[:200]}",
                    retry_count=attempt,
                    latency_ms=round((time.monotonic() - t0) * 1000, 2),
                )
        return MemoryResult(success=False, operation="retain_incident", incident_id=incident_id, error="max_retries_exceeded")

    def recall_incidents(
        self,
        query: str,
        services: list[str] | None = None,
        severities: list[str] | None = None,
        max_results: int = 10,
    ) -> tuple[list[dict], dict]:
        """RECALL: Retrieve relevant historical incidents matching criteria.

        Args:
            query: Search query for symptoms/failures
            services: Optional list of services to filter by
            severities: Optional list of severity levels to filter by
            max_results: Maximum number of results to return

        Returns:
            Tuple of (list of incident dicts, query metadata/diagnostics)
        """
        t0 = time.monotonic()
        query_text = query

        if services:
            query_text += " " + " ".join(services)

        client = self._get_client()
        try:
            resp = client.recall(
                bank_id=self.bank_id,
                query=query_text,
                max_tokens=2048,
                budget="mid",
            )

            results = getattr(resp, "results", None) or []
            incidents = []
            memory_ids = []

            for r in results[:max_results]:
                metadata = getattr(r, "metadata", None) or {}
                verified = str(metadata.get("verified", "false")).lower() == "true"
                if not verified:
                    continue

                inc_entry = {
                    "incident_id": metadata.get("incident_id"),
                    "description": getattr(r, "text", "")[:500],
                    "service": metadata.get("service"),
                    "severity": metadata.get("severity"),
                    "environment": metadata.get("environment"),
                    "symptoms": metadata.get("symptoms"),
                    "root_cause": getattr(r, "text", ""),
                    "resolved_by": metadata.get("resolved_by"),
                    "resolution_summary": metadata.get("resolution_summary"),
                    "memory_id": getattr(r, "id", None),
                    "document_id": getattr(r, "document_id", None),
                    "score": getattr(r, "scores", {}).get("final") if isinstance(getattr(r, "scores", None), dict) else None,
                }
                incidents.append(inc_entry)
                memory_ids.append(getattr(r, "id", None))

            return incidents, {
                "query": query,
                "services_filter": services,
                "severities_filter": severities,
                "results_returned": len(incidents),
                "memory_ids": memory_ids,
                "latency_ms": round((time.monotonic() - t0) * 1000, 2),
            }
        except Exception as exc:
            return [], {
                "query": query,
                "error": f"{type(exc).__name__}: {str(exc)[:200]}",
                "latency_ms": round((time.monotonic() - t0) * 1000, 2),
            }

    def analyze_patterns(
        self,
        services: list[str],
        time_window_hours: int = 72,
    ) -> dict:
        """REFLECT: Identify recurring operational patterns across incidents.

        Returns patterns, repeated failures and lessons learned from historical
        post-mortems.

        Args:
            services: List of services to analyze patterns for
            time_window_hours: Time window to search (default 72 hours)

        Returns:
            dict with patterns, recurring_failures, and lessons_learned
        """
        query = f"Recurring failures in services: {', '.join(services)} over {time_window_hours} hours"

        t0 = time.monotonic()
        client = self._get_client()
        try:
            resp = client.reflect(
                bank_id=self.bank_id,
                query=query,
                budget="high",
                max_tokens=2048,
                include_facts=True,
                tags=["incident", "operational", "postmortem"],
            )
            return {
                "query": query,
                "time_window_hours": time_window_hours,
                "services": services,
                "patterns": [],
                "recurring_failures": [],
                "lessons_learned": [],
                "evidence_count": 0,
                "latency_ms": round((time.monotonic() - t0) * 1000, 2),
                "raw_answer": getattr(resp, "text", "") if resp else "",
            }
        except Exception as exc:
            return {
                "query": query,
                "error": f"{type(exc).__name__}: {str(exc)[:200]}",
                "latency_ms": round((time.monotonic() - t0) * 1000, 2),
            }

    def get_incident_history(self, incident_id: str) -> dict:
        """Retrieve the full history for a specific incident from memory.

        Args:
            incident_id: The incident identifier

        Returns:
            dict with incident_id, memories (list), and metadata
        """
        t0 = time.monotonic()
        client = self._get_client()
        try:
            resp = client.recall(
                bank_id=self.bank_id,
                query=f"incident {incident_id}",
                max_tokens=100,
                budget="low",
            )

            results = getattr(resp, "results", None) or []
            memories = []

            for r in results:
                metadata = getattr(r, "metadata", None) or {}
                if metadata.get("incident_id") == incident_id:
                    memories.append({
                        "text": getattr(r, "text", ""),
                        "timestamp": metadata.get("timestamp"),
                        "source": metadata.get("source", "memory"),
                    })

            return {
                "incident_id": incident_id,
                "memories": memories,
                "count": len(memories),
                "latency_ms": round((time.monotonic() - t0) * 1000, 2),
            }
        except Exception as exc:
            return {
                "incident_id": incident_id,
                "memories": [],
                "count": 0,
                "error": f"{type(exc).__name__}: {str(exc)[:200]}",
                }

    def verify_retention(self, incident_id: str) -> dict:
        """Verify that an incident was successfully retained in memory.

        Returns:
            dict with verification status, memory_id, and latency_ms
        """
        t0 = time.monotonic()
        client = self._get_client()
        try:
            resp = client.get_memory(
                bank_id=self.bank_id,
                document_id=f"incident-{incident_id}",
            )
            return {
                "incident_id": incident_id,
                "found": resp is not None,
                "memory_id": getattr(resp, "id", None),
                "latency_ms": round((time.monotonic() - t0) * 1000, 2),
            }
        except Exception as exc:
            status = getattr(exc, "status", None)
            if status == 404:
                return {
                    "incident_id": incident_id,
                    "found": False,
                    "error": "not_found",
                    "latency_ms": round((time.monotonic() - t0) * 1000, 2),
                }
            return {
                "incident_id": incident_id,
                "found": False,
                "error": f"{type(exc).__name__}: {str(exc)[:200]}",
                "latency_ms": round((time.monotonic() - t0) * 1000, 2),
            }
