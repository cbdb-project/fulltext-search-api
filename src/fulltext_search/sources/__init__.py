"""Source registry.  ``type`` in config is a builtin name or ``module:Class``."""
from __future__ import annotations

import importlib
from typing import Any

from ..models import SourceInfo
from .base import IndexedSource, Source


def build_source(spec: dict[str, Any]) -> Source:
    t = spec["type"]
    if t == "gazetteers":
        from .gazetteers import GazetteersSource
        return GazetteersSource(spec["index"], spec.get("mysql"), spec.get("url_templates"),
                                max_pages=spec.get("max_pages"), engine=spec.get("engine"))
    if t == "jsonl":
        from .jsonl import JsonlSource
        info = SourceInfo(spec["name"], spec.get("title", {"en": spec["name"]}), spec.get("description", {}),
                          spec.get("aliases", []))
        return JsonlSource(info, spec["index"], spec["data"], spec.get("url_templates"), spec.get("engine"))
    if ":" in t:  # third-party adapter: "package.module:ClassName", constructed with the whole spec
        mod, cls = t.split(":", 1)
        return getattr(importlib.import_module(mod), cls)(spec)
    raise ValueError(f"unknown source type {t!r}")


__all__ = ["build_source", "IndexedSource", "Source"]
