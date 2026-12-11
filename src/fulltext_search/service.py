"""Multi-database search: fan a request out to the selected databases and merge the answers."""
from __future__ import annotations

import asyncio
import time
from typing import Any

from starlette.concurrency import run_in_threadpool

from .models import Group, Hit, SearchRequest, SourceInfo
from .sources.base import Source
from .text import index_text

RRF_K = 60


class Registry:
    def __init__(self, sources: list[Source]):
        self.sources = {s.info.name: s for s in sources}

    def names(self) -> list[str]:
        return list(self.sources)

    def select(self, dbs: list[str] | None) -> list[Source]:
        if not dbs:
            return list(self.sources.values())
        out = []
        for d in dbs:
            s = self.sources.get(d) or next((x for x in self.sources.values() if d in x.info.aliases), None)
            if s is None:
                raise KeyError(d)
            out.append(s)
        return out

    def _db_hits(self, req: SearchRequest, sources: list[Source]) -> Group:
        """Search the *names* of the databases themselves."""
        phrases = ["".join(p) for p in req.query.required]
        g = Group()
        for s in sources:
            i: SourceInfo = s.info
            hay = "".join(index_text(" ".join([i.name, *i.title.values(), *i.description.values(), *i.aliases])).split())
            if all(p in hay for p in phrases):
                g.hits.append(Hit(i.name, "database", i.name, i.title.get("en", i.name), 1.0,
                                  snippet=i.description.get("en"), url=i.homepage,
                                  meta={"title": i.title, "description": i.description, "scopes": list(i.scopes)}))
        g.total = len(g.hits)
        g.hits = g.hits[req.offset:req.offset + req.limit]
        return g

    async def search(self, req: SearchRequest, dbs: list[str] | None) -> dict[str, Any]:
        t0 = time.perf_counter()
        sources = self.select(dbs)
        multi = len(sources) > 1
        sub = SearchRequest(**{**req.__dict__, **({"limit": req.offset + req.limit, "offset": 0} if multi else {})})
        sub.scopes = tuple(s for s in req.scopes if s != "database")
        parts = await asyncio.gather(*[run_in_threadpool(s.search, sub) for s in sources]) if sub.scopes else []
        groups: dict[str, Group] = {}
        if "database" in req.scopes:
            groups["database"] = self._db_hits(req, sources)
        for scope in sub.scopes:
            if not any(scope in p for p in parts):
                continue
            per = [(s.info.name, p[scope]) for s, p in zip(sources, parts) if scope in p]
            if not multi:
                groups[scope] = per[0][1]
                continue
            merged = Group(total=sum(g.total for _, g in per),
                           total_relation="gte" if any(g.total_relation == "gte" for _, g in per) else "eq",
                           error=next((f"{n}: {g.error}" for n, g in per if g.error), None))
            scored = [(1.0 / (RRF_K + rank), n, h) for n, g in per for rank, h in enumerate(g.hits)]
            scored.sort(key=lambda x: (-x[0], x[1]))
            merged.hits = [h for _, _, h in scored][req.offset:req.offset + req.limit]
            groups[scope] = merged
        return {
            "took_ms": round((time.perf_counter() - t0) * 1000),
            "databases": [s.info.name for s in sources],
            "groups": {k: {"total": g.total, "total_relation": g.total_relation,
                           "hits": [h.as_dict() for h in g.hits], **({"error": g.error} if g.error else {})}
                       for k, g in groups.items()},
        }
