"""HTTP layer (FastAPI).  Read-only, no authentication in this version."""
from __future__ import annotations

import math
import os
from typing import Annotated

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from . import __version__
from .config import Config, load
from .limits import COSTS, Limiter, Rejected, cost_of
from .models import SCOPES, EngineUnavailable, SearchRequest, SearchTimeout
from .query import QueryError, parse
from .service import Registry
from .sources import build_source

DEFAULT_SCOPES = ("database", "book", "section", "page")


def _err(status: int, code: str, message: str, headers: dict[str, str] | None = None) -> JSONResponse:
    return JSONResponse({"error": {"code": code, "message": message}}, status_code=status, headers=headers)


def create_app(cfg: Config | None = None, registry: Registry | None = None) -> FastAPI:
    cfg = cfg or load(os.environ.get("FULLTEXT_CONFIG"))
    reg = registry or Registry([build_source(s) for s in cfg.sources])
    limiter = Limiter(cfg)
    app = FastAPI(title="Full-text Search API", version=__version__,
                  description="Multi-database full-text search for digital books and text collections / 電子書籍與文本資料庫聯合全文檢索")
    app.add_middleware(CORSMiddleware, allow_origins=cfg.cors_origins, allow_methods=["GET"],
                       expose_headers=["RateLimit-Limit", "RateLimit-Remaining", "RateLimit-Reset", "Retry-After"])
    app.state.limiter, app.state.registry, app.state.cfg = limiter, reg, cfg

    def who(request: Request):
        peer = request.client.host if request.client else "0.0.0.0"
        return limiter.identify(peer, request.headers.get("x-forwarded-for"), request.headers.get("authorization"))

    @app.exception_handler(Rejected)
    async def _rejected(_: Request, e: Rejected):
        return _err(e.status, e.code, e.message, e.headers)

    @app.get("/")
    async def index():
        """Entry point: what this service is and where to go next."""
        return {
            "name": "Full-text Search API",
            "version": __version__,
            "description": {"en": "Multi-database full-text search for digital books and text collections.",
                            "zh-Hant": "電子書籍與文本資料庫聯合全文檢索。"},
            "source_code": "https://github.com/cbdb-project/fulltext-search-api",
            "interactive_docs": "/docs",
            "databases": reg.names(),
            "examples": ["/v1/search?q=學而時習之",
                         "/v1/search?q=舉人%20知縣&scope=page&limit=5",
                         "/v1/databases", "/v1/limits"],
        }

    @app.get("/healthz")
    async def healthz():
        return {"status": "ok", "version": __version__}

    @app.get("/v1/databases")
    async def databases():
        return {"databases": [{**s.info.as_dict(), "stats": s.stats()} for s in reg.sources.values()]}

    @app.get("/v1/databases/{name}")
    async def database(name: str):
        try:
            s = reg.select([name])[0]
        except KeyError:
            raise HTTPException(404, "unknown database")
        return {**s.info.as_dict(), "stats": s.stats()}

    @app.get("/v1/limits")
    async def limits(request: Request):
        """Public rate-limit policy and the caller's own remaining budget."""
        return limiter.policy(who(request))

    @app.get("/v1/search")
    async def search(
        request: Request,
        q: Annotated[str, Query(description='Query. Words AND together; "exact phrase"; -exclude')],
        db: Annotated[str | None, Query(description="Comma-separated database names; default all")] = None,
        scope: Annotated[str, Query(description="Comma-separated: database,book,section,page")] = ",".join(DEFAULT_SCOPES),
        limit: Annotated[int, Query(ge=1)] = 10,
        offset: Annotated[int, Query(ge=0)] = 0,
        sort: Annotated[str, Query(pattern="^(relevance|order)$")] = "relevance",
        period: str | None = None,
        year_from: int | None = None,
        year_to: int | None = None,
        book: str | None = None,
        snippets: bool = True,
        exact_total: bool = False,
    ):
        ident = who(request)
        tier = cfg.tiers.get(ident.tier) or cfg.tiers["anonymous"]
        scopes = tuple(dict.fromkeys(x.strip() for x in scope.split(",") if x.strip()))
        bad = [x for x in scopes if x not in SCOPES]
        if bad or not scopes:
            return _err(400, "bad_scope", f"scope must be a subset of {','.join(SCOPES)}")
        if limit > cfg.max_limit:
            return _err(400, "bad_limit", f"limit must be <= {cfg.max_limit}")
        if offset + limit > tier.max_window:
            return _err(400, "window_too_deep",
                        f"offset + limit must be <= {tier.max_window}; narrow the query with filters instead")
        try:
            pq = parse(q, max_len=cfg.max_query_len, max_terms=cfg.max_terms)
        except QueryError as e:
            return _err(400, "bad_query", str(e))
        dbs = [d.strip() for d in db.split(",") if d.strip()] if db else None
        try:
            reg.select(dbs)
        except KeyError as e:
            return _err(404, "unknown_database", f"unknown database {e.args[0]!r}")

        req = SearchRequest(
            query=pq, scopes=scopes, limit=limit, offset=offset, sort=sort, snippets=snippets,
            exact_total=exact_total, timeout_ms=cfg.query_timeout_ms, count_cap=cfg.count_cap,
            filters={k: v for k, v in dict(period=period, year_from=year_from, year_to=year_to, book=book).items()
                     if v is not None})
        heavy = "page" in scopes
        ticket = await limiter.acquire(ident, cost_of(scopes, pq.has_single_char_term, exact_total), heavy)
        try:
            body = await reg.search(req, dbs)
        except SearchTimeout:
            return _err(503, "query_timeout", "The search took too long; make the query more specific.",
                        {**ticket.headers, "Retry-After": "5"})
        except EngineUnavailable:
            return _err(503, "engine_unavailable", "The full-text engine is not reachable; retry later.",
                        {**ticket.headers, "Retry-After": "30"})
        finally:
            ticket.release()
        body["query"] = {"q": q, "scope": list(scopes), "limit": limit, "offset": offset, "sort": sort}
        return JSONResponse(body, headers=ticket.headers)

    @app.get("/v1/databases/{name}/books/{book_id}")
    async def get_book(name: str, book_id: str):
        try:
            s = reg.select([name])[0]
        except KeyError:
            raise HTTPException(404, "unknown database")
        r = s.get_book(book_id)
        if not r:
            raise HTTPException(404, "unknown book")
        return r

    @app.get("/v1/databases/{name}/books/{book_id}/pages/{page_no}")
    async def get_page(name: str, book_id: str, page_no: int, request: Request):
        """``page_no`` is the database-global number returned in search hits."""
        try:
            s = reg.select([name])[0]
        except KeyError:
            raise HTTPException(404, "unknown database")
        ticket = await limiter.acquire(who(request), 1, False)
        try:
            r = s.get_page(book_id, page_no)
        finally:
            ticket.release()
        if not r:
            raise HTTPException(404, "unknown page")
        return JSONResponse(r, headers=ticket.headers)

    MAX_ID = 2**63 - 1      # SQLite INTEGER PRIMARY KEY range

    @app.get("/v1/databases/{name}/sections/{section_id}")
    async def get_section(name: str, section_id: int, request: Request):
        """A section (table-of-contents entry) by the ``id`` used in ``sections[]`` and section search hits:
        its book, the pages it covers, and the previous/next section.  Ids are returned as strings."""
        try:
            s = reg.select([name])[0]
        except KeyError:
            raise HTTPException(404, "unknown database")
        if not 0 <= section_id <= MAX_ID:
            raise HTTPException(404, "unknown section")
        ticket = await limiter.acquire(who(request), COSTS["lookup"], False)
        try:
            r = s.get_section(section_id) if hasattr(s, "get_section") else None
        finally:
            ticket.release()
        if not r:
            raise HTTPException(404, "unknown section")
        return JSONResponse(r, headers=ticket.headers)

    @app.get("/v1/databases/{name}/sections/{section_id}/pages")
    async def get_section_pages(name: str, section_id: int, request: Request,
                                offset: Annotated[int, Query(ge=0, le=100_000)] = 0,
                                limit: Annotated[int, Query(ge=1, le=50)] = 20):
        """The text of a section's pages in order, ``limit`` (≤ 50) at a time from ``offset``."""
        try:
            s = reg.select([name])[0]
        except KeyError:
            raise HTTPException(404, "unknown database")
        if not 0 <= section_id <= MAX_ID:
            raise HTTPException(404, "unknown section")
        ticket = await limiter.acquire(who(request), math.ceil(limit / 10) * COSTS["section_pages_per_10"], False)
        try:
            r = s.get_section_pages(section_id, offset, limit) if hasattr(s, "get_section_pages") else None
        finally:
            ticket.release()
        if not r:
            raise HTTPException(404, "unknown section")
        return JSONResponse(r, headers=ticket.headers)

    return app
