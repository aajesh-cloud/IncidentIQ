"""Incident DNA - Identifies similarities between incidents based on service, symptoms, failure patterns, logs, and root causes.

Uses Hindsight persistent memory for historical incident comparison.

This module is called by:
- Engine.find_similar_incidents() for incident investigation
- API endpoint GET /incidents/{iid}/dna for DNA analysis
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from ..integrations.hindsight_memory import MemoryResult, ReflectionResult


@dataclass
class IncidentDNA:
    """DNA profile of an incident - identifiers for similarity matching."""
    incident_id: str
    service: str
    symptoms_signature: str
    failure_pattern: str
    root_cause_family: str
    environment: str
    severity_score: int
    timeline_events: list[str] = field(default_factory=list)
    tags: list[str] = field(default_factory=list)


@dataclass
class SimilarityResult:
    """Result of DNA similarity comparison between incidents."""
    source_incident_id: str
    similar_incident_id: str
    similarity_score: float
    shared_services: list[str]
    shared_symptoms: list[str]
    shared_root_cause_indicator: bool
    root_cause_family: str
    evidence: dict[str, Any] = field(default_factory=dict)
    memory_ids: list[str] = field(default_factory=list)
    latency_ms: float = 0.0
    error: str | None = None


@dataclass
class DNAComparisonReport:
    """Full comparison report between current incident and historical incidents."""
    current_incident_id: str
    matches: list[SimilarityResult]
    unmatched_patterns: list[str]
    common_root_causes: list[dict]
    confidence: float
    source_evidence: list[dict]
    recommendation: str
    latency_ms: float = 0.0


def extract_symptoms_signature(inc: dict) -> str:
    """Extract a normalized signature from incident symptoms."""
    symptoms = inc.get("symptoms", "")
    if not symptoms:
        return ""
    words = symptoms.lower().split()
    keywords = [
        w.strip(".,;:") for w in words
        if w.strip(".,;:") and len(w.strip(".,;:")) > 3
    ]
    return " ".join(sorted(set(keywords)))


def extract_failure_pattern(inc: dict) -> str:
    """Identify the failure pattern type from incident data."""
    symptoms = inc.get("symptoms", "").lower()
    logs = inc.get("logs", "").lower()
    description = inc.get("description", "").lower()

    if "timeout" in symptoms or "timeout" in logs or "timeout" in description:
        return "timeout"
    if "exhaustion" in symptoms or "exhausted" in logs or "out of memory" in description:
        return "resource_exhaustion"
    if "connection" in symptoms or "pool" in logs or "refused" in description:
        return "connection_failure"
    if "not found" in symptoms or "404" in logs or "does not exist" in description:
        return "resource_not_found"
    if "permission" in symptoms or "unauthorized" in logs or "denied" in description:
        return "authorization_failure"
    if "rate limit" in symptoms or "too many" in logs:
        return "rate_limiting"
    if "degraded" in symptoms or "slow" in logs:
        return "performance_degradation"
    if "corrupt" in symptoms or "invalid" in logs:
        return "data_corruption"

    return "unknown"


def extract_root_cause_family(inc: dict) -> str:
    """Extract root cause family from post-mortem or investigation."""
    postmortem = inc.get("postmortem") or {}
    root_cause = postmortem.get("root_cause", {})

    if isinstance(root_cause, dict):
        root_cause_text = root_cause.get("text", "").lower()
    else:
        root_cause_text = str(root_cause).lower()

    if not root_cause_text:
        investigation = inc.get("investigation") or {}
        hypotheses = investigation.get("hypotheses", [])
        if hypotheses:
            root_cause_text = hypotheses[0].get("cause", "").lower()

    text = root_cause_text

    if any(k in text for k in ["connection pool", "pool exhaustion", "max_connections"]):
        return "connection_pool"
    if any(k in text for k in ["cache", "redis", "memcached"]):
        return "cache_invalidation"
    if any(k in text for k in ["database", "sql", "query", "postgres"]):
        return "database"
    if any(k in text for k in ["memory", "heap", "allocation"]):
        return "memory"
    if any(k in text for k in ["disk", "storage", "volume"]):
        return "storage"
    if any(k in text for k in ["network", "dns", "ssl", "tls"]):
        return "network"
    if any(k in text for k in ["configuration", "config", "env"]):
        return "configuration"
    if any(k in text for k in ["deployment", "release", "rollback"]):
        return "deployment"
    if any(k in text for k in ["authorization", "auth", "permission", "role"]):
        return "authorization"
    if any(k in text for k in ["timeout", "latency", "slow"]):
        return "timeout"

    return "other"


def build_incident_dna(inc: dict) -> IncidentDNA:
    """Build DNA profile for an incident."""
    return IncidentDNA(
        incident_id=inc.get("id", ""),
        service=",".join(sorted(inc.get("services") or [])),
        symptoms_signature=extract_symptoms_signature(inc),
        failure_pattern=extract_failure_pattern(inc),
        root_cause_family=extract_root_cause_family(inc),
        environment=inc.get("environment", "prod"),
        severity_score=inc.get("severity_score", 0),
        timeline_events=[str(e) for e in inc.get("timeline", [])[:10]],
        tags=inc.get("metadata", {}).get("tags", [])
    )


def compute_dna_similarity(dna1: IncidentDNA, dna2: IncidentDNA) -> float:
    """Compute similarity score between two incident DNA profiles."""
    scores = []

    if dna1.service:
        if dna2.service:
            svc1 = set(dna1.service.split(","))
            svc2 = set(dna2.service.split(","))
            overlap = len(svc1 & svc2)
            union = len(svc1 | svc2)
            service_score = overlap / union if union > 0 else 0
            scores.append((service_score, 0.25))
        else:
            scores.append((0, 0.25))

    if dna1.failure_pattern != "unknown":
        pattern_score = 1.0 if dna1.failure_pattern == dna2.failure_pattern else 0
        scores.append((pattern_score, 0.20))
    else:
        scores.append((0.5, 0.20))

    if dna1.root_cause_family != "other":
        rc_score = 1.0 if dna1.root_cause_family == dna2.root_cause_family else 0.5
        scores.append((rc_score, 0.30))
    else:
        scores.append((0.3, 0.30))

    if dna1.severity_score > 0 and dna2.severity_score > 0:
        max_score = max(dna1.severity_score, dna2.severity_score)
        diff = abs(dna1.severity_score - dna2.severity_score)
        severity_score = max(0, 1 - (diff / max_score))
        scores.append((severity_score, 0.15))
    else:
        scores.append((0.5, 0.15))

    if dna1.environment and dna2.environment:
        env_score = 1.0 if dna1.environment == dna2.environment else 0.5 if dna1.environment in ("prod", "prod-*") or dna2.environment in ("prod", "prod-*") else 0
        scores.append((env_score, 0.10))
    else:
        scores.append((0.5, 0.10))

    if not scores:
        return 0.0

    total = sum(s * w for s, w in scores)
    weight_sum = sum(w for _, w in scores)

    return total / weight_sum if weight_sum > 0 else 0.0


def find_similar_incidents_via_memory(
    memory,
    current_incident: dict,
    max_results: int = 10,
    min_similarity: float = 0.3
) -> tuple[list[dict], dict]:
    """Use Hindsight recall to find similar historical incidents."""
    t0 = time.monotonic()

    if not memory or not hasattr(memory, "recall_incidents"):
        return [], {"error": "memory not available", "latency_ms": 0}

    services = current_incident.get("services", [])
    symptoms = current_incident.get("symptoms", "")

    query_parts = ["similar incidents"]
    if services:
        query_parts.append("services: " + ", ".join(services))
    if symptoms:
        query_parts.append("symptoms: " + symptoms)

    try:
        incidents, metadata = memory.recall_incidents(
            query=" ".join(query_parts),
            services=services if services else None,
            max_results=max_results * 2
        )

        current_dna = build_incident_dna(current_incident)
        similarities = []

        for hist_inc in incidents:
            hist_dna = build_incident_dna(hist_inc)
            score = compute_dna_similarity(current_dna, hist_dna)

            if score >= min_similarity:
                similarities.append({
                    "incident": hist_inc,
                    "score": score
                })

        similarities.sort(key=lambda x: x["score"], reverse=True)
        top_matches = similarities[:max_results]

        return [
            {
                "incident": m["incident"],
                "similarity_score": m["score"],
                "latency_ms": round((time.monotonic() - t0) * 1000, 2)
            }
            for m in top_matches
        ], metadata

    except Exception as exc:
        return [], {
            "error": f"{type(exc).__name__}: {str(exc)[:200]}",
            "latency_ms": round((time.monotonic() - t0) * 1000, 2)
        }


def find_similar_incidents_local(
    incidents_db: list[dict],
    current_incident_id: str,
    max_results: int = 10,
    min_similarity: float = 0.3
) -> list[SimilarityResult]:
    """Find similar incidents from local storage (when Hindsight is unavailable)."""
    current = None
    for inc in incidents_db:
        if inc.get("id") == current_incident_id:
            current = inc
            break

    if not current:
        return []

    current_dna = build_incident_dna(current)
    results = []

    for inc in incidents_db:
        if inc.get("id") == current_incident_id:
            continue

        hist_dna = build_incident_dna(inc)
        score = compute_dna_similarity(current_dna, hist_dna)

        if score >= min_similarity:
            shared_services = list(
                set(current.get("services", []) or []) &
                set(inc.get("services", []) or [])
            )

            shared_symptoms = [
                s for s in current.get("symptoms", "").split()
                if s in inc.get("symptoms", "")
            ]

            src_evidence = {}
            if inc.get("investigation"):
                src_evidence["memory_source"] = "local_incident"

            results.append(SimilarityResult(
                source_incident_id=current_incident_id,
                similar_incident_id=inc.get("id"),
                similarity_score=score,
                shared_services=shared_services,
                shared_symptoms=shared_symptoms,
                shared_root_cause_indicator=(
                    current_dna.root_cause_family == hist_dna.root_cause_family
                ),
                root_cause_family=hist_dna.root_cause_family,
                evidence=src_evidence,
                memory_ids=[],
                error=None
            ))

    results.sort(key=lambda x: x.similarity_score, reverse=True)
    return results[:max_results]


def analyze_dna_with_hindsight(
    memory,
    incident_dna: IncidentDNA,
    time_window_hours: int = 168
) -> ReflectionResult:
    """Use Hindsight REFLECT to analyze DNA patterns."""
    t0 = time.monotonic()

    if not memory or not hasattr(memory, "reflect"):
        return ReflectionResult(
            answer="",
            success=False,
            error="memory not available for reflection",
            latency_ms=round((time.monotonic() - t0) * 1000, 2)
        )

    query = f"""
Analyze incident patterns for DNA profile:
- Service: {incident_dna.service}
- Failure pattern: {incident_dna.failure_pattern}
- Root cause family: {incident_dna.root_cause_family}
- Environment: {incident_dna.environment}
- Time window: {time_window_hours} hours

Identify:
1. Similar historical incidents with this failure pattern
2. Common remediation approaches
3. Known root causes for this pattern
4. Any related incidents from related services
"""

    try:
        return memory.reflect(
            query=query,
            context=f"Incident DNA analysis for {incident_dna.incident_id}",
            budget="mid",
            max_tokens=1000
        )
    except Exception as exc:
        return ReflectionResult(
            answer="",
            success=False,
            error=f"{type(exc).__name__}: {str(exc)[:200]}",
            latency_ms=round((time.monotonic() - t0) * 1000, 2)
        )


def generate_dna_comparison_report(
    incident_id: str,
    incidents_db: list[dict],
    memory=None,
    use_memory: bool = True,
    max_results: int = 10
) -> tuple[DNAComparisonReport, str | None]:
    """Generate full DNA comparison report for an incident.

    Returns tuple of (report, error_message).
    """
    t0 = time.monotonic()

    current = None
    for inc in incidents_db:
        if inc.get("id") == incident_id:
            current = inc
            break

    if not current:
        return DNAComparisonReport(
            current_incident_id=incident_id,
            matches=[],
            unmatched_patterns=[],
            common_root_causes=[],
            confidence=0.0,
            source_evidence=[],
            recommendation="Incident not found in database",
            latency_ms=0
        ), "Incident not found"

    current_dna = build_incident_dna(current)
    memory_error = None

    if use_memory and memory:
        memory_matches, mem_metadata = find_similar_incidents_via_memory(
            memory, current, max_results
        )

        reflection = analyze_dna_with_hindsight(memory, current_dna)

        matches = []
        for mm in memory_matches:
            inc_data = mm["incident"]
            matches.append(SimilarityResult(
                source_incident_id=incident_id,
                similar_incident_id=inc_data.get("id", ""),
                similarity_score=mm["similarity_score"],
                shared_services=list(set(current.get("services", []) or []) & set(inc_data.get("services", []) or [])),
                shared_symptoms=[
                    s for s in current.get("symptoms", "").split()
                    if s in inc_data.get("symptoms", "")
                ],
                shared_root_cause_indicator=(
                    current_dna.root_cause_family == build_incident_dna(inc_data).root_cause_family
                ),
                root_cause_family=build_incident_dna(inc_data).root_cause_family,
                evidence=inc_data.get("memory_sources", [{}])[-1] if inc_data.get("memory_sources") else {},
                memory_ids=[mm["incident"].get("memory_id")] if mm.get("incident_id") else [],
                error=mm.get("error")
            ))
    else:
        matches = find_similar_incidents_local(incidents_db, incident_id, max_results)

    root_cause_families = {}
    for m in matches:
        rcf = m.root_cause_family
        root_cause_families[rcf] = root_cause_families.get(rcf, 0) + 1

    common_root_causes = [
        {"family": k, "count": v, "confidence": v / len(matches) if matches else 0}
        for k, v in sorted(root_cause_families.items(), key=lambda x: -x[1])
        if v > 0
    ]

    if matches:
        top_match = matches[0]
        recommendation = f"""
Similar incident {top_match.similar_incident_id} found with {top_match.similarity_score:.1%} similarity.
Root cause family: {top_match.root_cause_family}.
Shared services: {', '.join(top_match.shared_services) or 'none'}.
"""
        if top_match.memory_ids:
            recommendation += "Evidence sourced from verified post-mortem memory."
    else:
        recommendation = """
No similar historical incidents found. This may indicate:
1. A novel failure pattern
2. Insufficient historical data
3. Different service/configuration context

Proceed with standard investigation procedures and document findings for future reference.
"""

    latency = round((time.monotonic() - t0) * 1000, 2)

    return DNAComparisonReport(
        current_incident_id=incident_id,
        matches=matches,
        unmatched_patterns=[current_dna.failure_pattern],
        common_root_causes=common_root_causes,
        confidence=len([m for m in matches if m.similarity_score > 0.5]) / len(matches) if matches else 0,
        source_evidence=[m.evidence for m in matches[:3] if m.evidence],
        recommendation=recommendation.strip(),
        latency_ms=latency
    ), memory_error