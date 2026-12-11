"""TOML configuration with safe defaults.  Secrets come from the environment."""
from __future__ import annotations

import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


@dataclass
class Tier:
    name: str
    rate_per_sec: float = 2.0         # sustained requests / second
    burst: int = 10                   # bucket size
    budget_per_min: float = 60.0      # "cost units" / minute (fulltext costs more)
    max_concurrent: int = 2           # simultaneous in-flight searches
    max_window: int = 200             # offset + limit
    cidrs: list[str] = field(default_factory=list)  # callers matched into this tier


@dataclass
class GlobalLimits:
    # Defaults sized for a 2-vCPU host (docs/BENCHMARK.md): full-text throughput there
    # saturates at ~3 searches/s with 2 in flight; more concurrency only adds latency.
    rate_per_sec: float = 10.0
    burst: int = 20
    budget_per_min: float = 600.0     # ~2 full-text searches/s sustained, leaves headroom
    max_concurrent: int = 4           # all in-flight searches
    heavy_concurrent: int = 2         # in-flight full-text ('page' scope) searches
    queue_wait_ms: int = 2000         # how long a request may wait for a slot before 503
    subnet_factor: float = 4.0        # IPv4 /24 (IPv6 /56) may use N x a single client's rate


@dataclass
class Config:
    trusted_proxies: list[str] = field(default_factory=lambda: ["127.0.0.1/32", "::1/128"])
    cors_origins: list[str] = field(default_factory=lambda: ["*"])
    query_timeout_ms: int = 8000
    count_cap: int = 10000
    max_limit: int = 50
    max_query_len: int = 200
    max_terms: int = 8
    glob: GlobalLimits = field(default_factory=GlobalLimits)
    tiers: dict[str, Tier] = field(default_factory=dict)
    sources: list[dict[str, Any]] = field(default_factory=list)


def _tier(name: str, d: dict[str, Any]) -> Tier:
    t = Tier(name=name)
    for k, v in d.items():
        if hasattr(t, k):
            setattr(t, k, v)
    return t


def load(path: str | Path | None) -> Config:
    cfg = Config()
    raw: dict[str, Any] = {}
    if path:
        raw = tomllib.loads(Path(path).read_text(encoding="utf-8"))
    srv, sea = raw.get("server", {}), raw.get("search", {})
    cfg.trusted_proxies = srv.get("trusted_proxies", cfg.trusted_proxies)
    cfg.cors_origins = srv.get("cors_origins", cfg.cors_origins)
    for k in ("query_timeout_ms", "count_cap", "max_limit", "max_query_len", "max_terms"):
        if k in sea:
            setattr(cfg, k, sea[k])
    for k, v in raw.get("limits", {}).get("global", {}).items():
        if hasattr(cfg.glob, k):
            setattr(cfg.glob, k, v)
    tiers = raw.get("limits", {}).get("tiers", {})
    cfg.tiers = {n: _tier(n, d) for n, d in tiers.items()}
    cfg.tiers.setdefault("anonymous", Tier("anonymous"))
    cfg.tiers.setdefault("dev", Tier("dev", rate_per_sec=20, burst=60, budget_per_min=2000,
                                     max_concurrent=4, max_window=1000,
                                     cidrs=["127.0.0.1/32", "::1/128"]))
    cfg.sources = raw.get("sources", [])
    return cfg
