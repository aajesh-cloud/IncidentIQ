"""Runtime configuration helpers and fail-fast production validation.

Validation errors name variables and reasons only; they never include values
or secrets. Local development (OPSMEMORY_ENV != production) is not restricted.
"""
from __future__ import annotations

import os
from typing import Mapping
from urllib.parse import urlparse

PLACEHOLDER_MARKERS = ("replace-with", "replace-key", "changeme", "change-me", "placeholder", "your-", "<", ">")


def _env(env: Mapping[str, str] | None) -> Mapping[str, str]:
    return os.environ if env is None else env


def _get(env: Mapping[str, str] | None, name: str, default: str = "") -> str:
    return str(_env(env).get(name, default) or "").strip()


def is_production(env: Mapping[str, str] | None = None) -> bool:
    return _get(env, "OPSMEMORY_ENV").lower() == "production"


def cors_origins(env: Mapping[str, str] | None = None) -> list[str]:
    raw = _get(env, "OPSMEMORY_CORS_ORIGINS")
    return [item.strip().rstrip("/") for item in raw.split(",") if item.strip()]


def _placeholder(value: str) -> bool:
    lowered = value.lower()
    return not lowered or any(marker in lowered for marker in PLACEHOLDER_MARKERS)


def _check_positive(env, name: str, errors: list[str], *, minimum: float, integer: bool = False) -> None:
    raw = _get(env, name)
    if not raw:
        return
    try:
        value = int(raw) if integer else float(raw)
    except ValueError:
        errors.append(f"{name} must be a valid {'integer' if integer else 'number'}")
        return
    if value < minimum:
        errors.append(f"{name} must be >= {minimum:g}")


def validate_runtime_config(env: Mapping[str, str] | None = None) -> list[str]:
    """Return production configuration errors; raise RuntimeError when any exist.

    Only enforced when OPSMEMORY_ENV=production. Returns an empty list otherwise.
    """
    if not is_production(env):
        return []
    errors: list[str] = []

    # API keys: key:user:role[:tenant], strong keys only.
    entries = [item.strip() for item in _get(env, "OPSMEMORY_API_KEYS").split(",") if item.strip()]
    if not entries:
        errors.append("OPSMEMORY_API_KEYS must define at least one key:user:role[:tenant] entry")
    for index, item in enumerate(entries):
        parts = item.split(":")
        if len(parts) not in {3, 4} or not all(part.strip() for part in parts):
            errors.append(f"OPSMEMORY_API_KEYS[{index}] must use key:user:role[:tenant]")
            continue
        key, _user, role = parts[:3]
        tenant = parts[3] if len(parts) == 4 else "default"
        if _placeholder(key) or len(key) < 16:
            errors.append(f"OPSMEMORY_API_KEYS[{index}] key must be at least 16 characters and not a placeholder")
        if role not in {"viewer", "sre", "admin"}:
            errors.append(f"OPSMEMORY_API_KEYS[{index}] has an unsupported role")
        if tenant in {".", ".."} or any(ch in tenant for ch in "/\\"):
            errors.append(f"OPSMEMORY_API_KEYS[{index}] has an invalid tenant")

    pg_password = _get(env, "POSTGRES_PASSWORD")
    if _placeholder(pg_password) or pg_password.lower() == "postgres" or len(pg_password) < 8:
        errors.append("POSTGRES_PASSWORD must be a non-placeholder secret of at least 8 characters")

    database_url = _get(env, "DATABASE_URL")
    if _placeholder(database_url):
        errors.append("DATABASE_URL must be configured with a non-placeholder value")
    else:
        parsed = urlparse(database_url)
        if parsed.scheme not in {"postgresql", "postgres"}:
            errors.append("DATABASE_URL must use the postgresql:// scheme")
        if not parsed.hostname or not parsed.path or parsed.path == "/":
            errors.append("DATABASE_URL must include a host and database name")
        if parsed.password is None or _placeholder(parsed.password):
            errors.append("DATABASE_URL must include a non-placeholder password")

    groq_key = _get(env, "GROQ_API_KEY")
    if _placeholder(groq_key) or len(groq_key) < 8:
        errors.append("GROQ_API_KEY must be configured")
    groq_url = _get(env, "GROQ_API_URL")
    if groq_url and not groq_url.startswith("https://"):
        errors.append("GROQ_API_URL must use https:// in production")

    hindsight_url = _get(env, "HINDSIGHT_BASE_URL")
    if _placeholder(hindsight_url) or not hindsight_url.startswith("https://"):
        errors.append("HINDSIGHT_BASE_URL must be an https:// URL")
    hindsight_key = _get(env, "HINDSIGHT_API_KEY")
    if _placeholder(hindsight_key) or len(hindsight_key) < 8:
        errors.append("HINDSIGHT_API_KEY must be configured")

    if _get(env, "OPSMEMORY_INGEST_SYNTHETIC").lower() == "true":
        errors.append("OPSMEMORY_INGEST_SYNTHETIC must be false in production")
    if _get(env, "OPSMEMORY_ENABLE_DEMO_ADAPTER").lower() == "true":
        errors.append("OPSMEMORY_ENABLE_DEMO_ADAPTER must be false in production")
    if _get(env, "OPSMEMORY_USE_ADAPTER_REGISTRY").lower() != "true":
        errors.append("OPSMEMORY_USE_ADAPTER_REGISTRY must be true in production")

    for origin in cors_origins(env):
        if "*" in origin or not origin.startswith("https://"):
            errors.append("OPSMEMORY_CORS_ORIGINS entries must be explicit https:// origins (no wildcard)")

    for base_var, token_var in (("CANARY_BASE_URL", "CANARY_REMEDIATION_TOKEN"),
                                ("GATEWAY_BASE_URL", "GATEWAY_REMEDIATION_TOKEN")):
        if _get(env, base_var):
            token = _get(env, token_var)
            if _placeholder(token) or len(token) < 16:
                errors.append(f"{token_var} must be at least 16 characters when {base_var} is configured")

    _check_positive(env, "GROQ_TIMEOUT_S", errors, minimum=0.1)
    _check_positive(env, "GROQ_MAX_RETRIES", errors, minimum=0, integer=True)
    _check_positive(env, "HINDSIGHT_TIMEOUT", errors, minimum=0.1)
    _check_positive(env, "HINDSIGHT_MAX_RETRIES", errors, minimum=1, integer=True)
    _check_positive(env, "OPSMEMORY_REQUEST_TIMEOUT_S", errors, minimum=0.1)
    _check_positive(env, "POSTGRES_POOL_MIN_SIZE", errors, minimum=1, integer=True)
    _check_positive(env, "POSTGRES_POOL_MAX_SIZE", errors, minimum=1, integer=True)
    pool_min = _get(env, "POSTGRES_POOL_MIN_SIZE")
    pool_max = _get(env, "POSTGRES_POOL_MAX_SIZE")
    if pool_min.isdigit() and pool_max.isdigit() and int(pool_max) < int(pool_min):
        errors.append("POSTGRES_POOL_MAX_SIZE must be >= POSTGRES_POOL_MIN_SIZE")

    if errors:
        raise RuntimeError("Invalid production configuration: " + "; ".join(errors))
    return []
