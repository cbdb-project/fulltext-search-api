"""Source registry.  ``type`` in config is a builtin name or ``module:Class``."""
from __future__ import annotations

import importlib
from typing import Any

from ..models import SourceInfo
from .base import IndexedSource, Source


def build_source(spec: dict[str, Any]) -> Source:
    t = spec["type"]
    if t == "store":                      # the recommended form: the service's own SQLite copy (store.py)
        from ..store import StoreSource
        return StoreSource(SourceInfo.from_spec(spec), spec["index"], spec["store"], spec.get("url_templates"),
                           spec.get("engine"))
    if t == "gazetteers":                 # upstream MySQL reader; normally only used by `import`
        from .gazetteers import GazetteersSource
        return GazetteersSource(spec.get("index", ""), spec.get("mysql"), spec.get("url_templates"),
                                max_pages=spec.get("max_pages"), engine=spec.get("engine"),
                                books_where=spec.get("books_where"))
    if t == "jsonl":
        from .jsonl import JsonlSource
        return JsonlSource(SourceInfo.from_spec(spec), spec["index"], spec["data"], spec.get("url_templates"),
                           spec.get("engine"))
    if ":" in t:  # third-party adapter: "package.module:ClassName", constructed with the whole spec
        mod, cls = t.split(":", 1)
        return getattr(importlib.import_module(mod), cls)(spec)
    raise ValueError(f"unknown source type {t!r}")


__all__ = ["build_source", "IndexedSource", "Source"]
