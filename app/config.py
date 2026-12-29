import os
from dataclasses import dataclass, field
from datetime import date


@dataclass(frozen=True)
class TenantConfig:
    tenant_id: str
    default_tz: str = "America/Chicago"
    measures: frozenset[str] = frozenset({"EED", "GSD"})
    # measure -> claim codes that close it when the feed flags the claim as closing
    qualifying_codes: dict[str, frozenset[str]] = field(
        default_factory=lambda: {"EED": frozenset({"EED"}), "GSD": frozenset({"GSD"})}
    )
    closing_flag: str = "closes_gap"
    measure_start: date = date(2026, 1, 1)
    measure_end: date = date(2026, 12, 31)


TENANTS: dict[str, TenantConfig] = {"stonebridge": TenantConfig("stonebridge")}


def tenant_config(tenant_id: str) -> TenantConfig:
    try:
        return TENANTS[tenant_id]
    except KeyError:
        raise KeyError(f"unknown tenant {tenant_id!r}") from None


def database_url() -> str:
    url = os.environ.get("DATABASE_URL", "sqlite:///./stonebridge.db")
    if url.startswith("postgres://"):
        url = "postgresql+psycopg://" + url[len("postgres://"):]
    elif url.startswith("postgresql://"):
        url = "postgresql+psycopg://" + url[len("postgresql://"):]
    return url


def api_keys() -> dict[str, str]:
    """API_KEYS="stonebridge:key1,acme:key2" -> {key: tenant}."""
    raw = os.environ.get("API_KEYS", "stonebridge:demo-stonebridge-key")
    keys = {}
    for pair in filter(None, (p.strip() for p in raw.split(","))):
        tenant, _, key = pair.partition(":")
        if not key:
            raise ValueError("API_KEYS entries must look like tenant:key")
        keys[key] = tenant
    return keys


def member_key_secret() -> bytes:
    return os.environ.get("MEMBER_KEY_SECRET", "dev-only-secret").encode()
