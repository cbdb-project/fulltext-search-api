"""Source interface + a ready-made local-index implementation.

A *source* is one database that can be searched.  Anything that can answer
``search(SearchRequest) -> dict[scope, Group]`` qualifies, so a source may also
wrap a remote API with a completely different shape (see docs/ADDING_A_SOURCE.md).

``IndexedSource`` is the common case.  It keeps a search index beside the service,
built from the upstream data by ``fulltext-search index``; the upstream database is
only read while indexing and to fetch the text of the few page hits that need a snippet.

Storage is split in two:

* a small SQLite **catalog** — books, sections, and their FTS5 indexes — always;
* the **page full text** in one of two engines (``engine.type`` in config):

  ``fts5``       in the same SQLite file.  No extra service; fine for small corpora,
                 development and tests.
  ``manticore``  in a Manticore Search plain table.  For large corpora; see
                 docs/BENCHMARK.md for why (2.9 M pages on a 2-vCPU host).

Both engines index the output of ``text.index_text()``, so a query means exactly the
same thing on either.
"""
from __future__ import annotations

import json
import sqlite3
import sys
import time
from pathlib import Path
from typing import Any, Iterable, Iterator, Protocol, TextIO

from ..models import EngineUnavailable, Group, Hit, SearchRequest, SearchTimeout, SourceInfo
from ..text import index_text, make_snippet


class Source(Protocol):
    info: SourceInfo

    def search(self, req: SearchRequest) -> dict[str, Group]: ...
    def get_book(self, book_id: str) -> dict[str, Any] | None: ...
    def get_page(self, book_id: str, page_no: int) -> dict[str, Any] | None: ...
    def stats(self) -> dict[str, Any]: ...


CATALOG_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v TEXT);
CREATE TABLE IF NOT EXISTS books(
  rid INTEGER PRIMARY KEY, book_id TEXT UNIQUE NOT NULL, title TEXT, author TEXT, period TEXT,
  year INTEGER, min_page INTEGER, total_page INTEGER, extra TEXT);
CREATE INDEX IF NOT EXISTS books_period ON books(period);
CREATE TABLE IF NOT EXISTS sections(
  id INTEGER PRIMARY KEY, book_id TEXT NOT NULL, title TEXT, start_page INTEGER, end_page INTEGER, level INTEGER);
CREATE INDEX IF NOT EXISTS sections_book ON sections(book_id, start_page);
CREATE VIRTUAL TABLE IF NOT EXISTS fts_book USING fts5(title, author, extra, content='', tokenize='unicode61 remove_diacritics 0');
CREATE VIRTUAL TABLE IF NOT EXISTS fts_section USING fts5(title, content='', tokenize='unicode61 remove_diacritics 0');
"""

FTS5_PAGES_SCHEMA = """
CREATE TABLE IF NOT EXISTS pages(id INTEGER PRIMARY KEY, book_id TEXT NOT NULL, page_no INTEGER NOT NULL);
CREATE INDEX IF NOT EXISTS pages_book ON pages(book_id, page_no);
CREATE VIRTUAL TABLE IF NOT EXISTS fts_page USING fts5(body, content='', tokenize='unicode61 remove_diacritics 0');
"""


def open_index(path: Path, *, readonly: bool, schema: str = "") -> sqlite3.Connection:
    if readonly:
        con = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True, check_same_thread=False)
    else:
        con = sqlite3.connect(path, check_same_thread=False)
        con.execute("PRAGMA journal_mode=WAL")
        con.execute("PRAGMA synchronous=OFF")
        con.executescript(schema)
    con.row_factory = sqlite3.Row
    return con


_NULL_TEXT = {"null", "none", "n/a", "nan"}


def is_null_text(v: Any) -> bool:
    """True for placeholder strings that mean "no value" in upstream data (e.g. a literal 'NULL')."""
    return isinstance(v, str) and v.strip().lower() in _NULL_TEXT


def clean_value(v: Any) -> Any:
    """Normalise an upstream field: strip text, map '' and placeholder strings to None."""
    if isinstance(v, str):
        v = v.strip()
        return None if not v or is_null_text(v) else v
    return v


def _empty() -> Group:
    return Group()


class IndexedSource:
    """Subclass and implement the loaders: ``iter_books``, ``iter_sections``,
    ``iter_pages`` and (for snippets / page lookup) ``fetch_page_texts``, ``fetch_page``.
    ``book_page_offsets`` is optional but lets the Manticore engine skip a pass."""

    info: SourceInfo

    def __init__(self, info: SourceInfo, index_path: str | Path, url_templates: dict[str, str] | None = None,
                 engine: dict[str, Any] | None = None):
        self.info, self.path = info, Path(index_path)
        self.url_templates = url_templates or {}
        self.engine = {"type": "fts5", **(engine or {})}
        if self.engine["type"] not in ("fts5", "manticore"):
            raise ValueError(f"unknown engine {self.engine['type']!r}")
        self.engine.setdefault("table", f"{info.name}_pages")

    @property
    def is_manticore(self) -> bool:
        return self.engine["type"] == "manticore"

    # ----- loaders (override) -------------------------------------------
    def iter_books(self) -> Iterable[dict[str, Any]]: raise NotImplementedError
    def iter_sections(self) -> Iterable[dict[str, Any]]: raise NotImplementedError
    def iter_pages(self, after_id: int) -> Iterator[list[dict[str, Any]]]: raise NotImplementedError
    def fetch_page_texts(self, ids: list[int]) -> dict[int, str]: return {}
    def fetch_page(self, book_id: str, page_no: int) -> str | None: return None
    def book_page_offsets(self) -> dict[str, int] | None:
        """{book_id: first page_no}; None = derive it while reading the pages."""
        return None

    # ----- indexing -------------------------------------------------------
    def build(self, *, progress=print, resume: bool = False) -> None:
        """Build the catalog (and, for fts5, the page index) into ``<index>.building``,
        then swap it in atomically.  For manticore, page text is indexed afterwards by
        Manticore's ``indexer``, which reads ``export_tsv`` (see docs/DEPLOYMENT.md)."""
        tmp = self.path.with_suffix(self.path.suffix + ".building")
        if tmp.exists() and not resume:
            tmp.unlink()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        schema = CATALOG_SCHEMA + ("" if self.is_manticore else FTS5_PAGES_SCHEMA)
        con = open_index(tmp, readonly=False, schema=schema)
        if not con.execute("SELECT v FROM meta WHERE k='stage'").fetchone():
            self._build_catalog(con, progress)
            con.execute("INSERT OR REPLACE INTO meta VALUES('stage','pages')")
            con.commit()
        if self.is_manticore:
            offsets = self.book_page_offsets()
            if offsets is None:
                progress("deriving first page of each book …")
                offsets = {}
                for chunk in self.iter_pages(0):
                    for p in chunk:
                        if p["page_no"] < offsets.get(p["book_id"], 1 << 62):
                            offsets[p["book_id"]] = p["page_no"]
            con.executemany("UPDATE books SET min_page=? WHERE book_id=?", [(v, k) for k, v in offsets.items()])
        else:
            self._build_fts5_pages(con, progress)
            con.execute("UPDATE books SET min_page=(SELECT MIN(page_no) FROM pages WHERE pages.book_id=books.book_id)")
        con.execute("INSERT OR REPLACE INTO meta VALUES('engine',?)", (self.engine["type"],))
        con.execute("INSERT OR REPLACE INTO meta VALUES('built_at',datetime('now'))")
        con.execute("INSERT OR REPLACE INTO meta VALUES('stage','done')")
        con.commit()
        if not self.is_manticore:
            progress("optimizing page index …")
            con.execute("INSERT INTO fts_page(fts_page) VALUES('optimize')")
            con.commit()
        # leave a single self-contained file: read-only users (e.g. Manticore's indexer
        # running export-tsv) cannot open a WAL database without write access to its directory
        con.execute("PRAGMA journal_mode=DELETE")
        con.close()
        for ext in ("", "-wal", "-shm"):
            Path(str(self.path) + ext).unlink(missing_ok=True)
        tmp.replace(self.path)
        progress("catalog done" if self.is_manticore else "done")

    def _build_catalog(self, con, progress) -> None:
        progress("books …")
        n = 0
        for b in self.iter_books():
            extra = " ".join(str(x) for x in (b.get("extra_text"), b.get("period"), b.get("edition")) if x)
            cur = con.execute(
                "INSERT INTO books(book_id,title,author,period,year,total_page,extra) VALUES(?,?,?,?,?,?,?)",
                (b["id"], b["title"], b.get("author"), b.get("period"), b.get("year"),
                 b.get("total_page"), json.dumps(b.get("extra", {}), ensure_ascii=False)))
            con.execute("INSERT INTO fts_book(rowid,title,author,extra) VALUES(?,?,?,?)",
                        (cur.lastrowid, index_text(b["title"]), index_text(b.get("author") or ""), index_text(extra)))
            n += 1
        progress(f"  {n} books")
        progress("sections …")
        n = 0
        for s in self.iter_sections():
            con.execute("INSERT INTO sections VALUES(?,?,?,?,?,?)",
                        (s["id"], s["book_id"], s["title"], s["start_page"], s["end_page"], s.get("level", 0)))
            con.execute("INSERT INTO fts_section(rowid,title) VALUES(?,?)", (s["id"], index_text(s["title"])))
            n += 1
        progress(f"  {n} sections")

    def _build_fts5_pages(self, con, progress) -> None:
        last = int(((con.execute("SELECT v FROM meta WHERE k='last_page_id'").fetchone() or [0])[0]))
        t0, n = time.time(), 0
        progress(f"pages after id {last} …")
        for chunk in self.iter_pages(last):
            for p in chunk:
                con.execute("INSERT INTO pages VALUES(?,?,?)", (p["id"], p["book_id"], p["page_no"]))
                con.execute("INSERT INTO fts_page(rowid,body) VALUES(?,?)", (p["id"], index_text(p["text"])))
                last = p["id"]
            n += len(chunk)
            con.execute("INSERT OR REPLACE INTO meta VALUES('last_page_id',?)", (str(last),))
            con.commit()
            if n % 50000 < len(chunk):
                progress(f"  {n} pages, {n / (time.time() - t0):.0f}/s")

    def export_tsv(self, out: TextIO | None = None) -> int:
        """Stream pages as TSV for Manticore's ``tsvpipe``:
        ``id <TAB> tokens <TAB> book_rid <TAB> page_no <TAB> year``.
        Needs a built catalog (for book_rid / year)."""
        out = out or sys.stdout
        con = open_index(self.path, readonly=True)
        books = {r["book_id"]: (r["rid"], r["year"] or 0) for r in con.execute("SELECT book_id, rid, year FROM books")}
        con.close()
        n = 0
        for chunk in self.iter_pages(0):
            for p in chunk:
                rid, year = books.get(p["book_id"], (0, 0))
                out.write(f'{p["id"]}\t{index_text(p["text"])}\t{rid}\t{p["page_no"]}\t{max(0, int(year))}\n')
                n += 1
        out.flush()
        return n

    def manticore_config(self, *, data_dir: str, tsv_command: str) -> str:
        """The ``source`` + ``table`` blocks for this database (see docs/DEPLOYMENT.md)."""
        t = self.engine["table"]
        return f"""source {t}_src
{{
    type                = tsvpipe
    tsvpipe_command     = {tsv_command}
    tsvpipe_field       = body
    tsvpipe_attr_uint   = book_rid
    tsvpipe_attr_bigint = page_no
    tsvpipe_attr_uint   = year
}}

table {t}
{{
    source        = {t}_src
    path          = {data_dir.rstrip('/')}/{t}
    # Text arrives pre-tokenised by fulltext_search.text.index_text(): one CJK character
    # per token, 'zbrk' where punctuation breaks a phrase.  ngram_len=1 keeps CJK characters
    # as single tokens; nothing else is needed.
    charset_table = non_cjk
    ngram_len     = 1
    ngram_chars   = cjk, U+E000..U+F8FF
    min_word_len  = 1
    stored_fields =
}}
"""

    # ----- searching ------------------------------------------------------
    def _con(self, timeout_ms: int) -> sqlite3.Connection:
        con = open_index(self.path, readonly=True)
        deadline = time.monotonic() + timeout_ms / 1000
        con.set_progress_handler(lambda: 1 if time.monotonic() > deadline else 0, 20000)
        return con

    def _url(self, kind: str, **kw: Any) -> str | None:
        t = self.url_templates.get(kind)
        return t.format(**kw) if t else None

    def search(self, req: SearchRequest) -> dict[str, Group]:
        con = self._con(req.timeout_ms)
        out: dict[str, Group] = {}
        try:
            for scope in req.scopes:
                fn = getattr(self, f"_search_{scope}", None)
                if fn:
                    try:
                        out[scope] = fn(con, req)
                    except EngineUnavailable:
                        # book/section search lives in the SQLite catalog and keeps working
                        out[scope] = Group(error="engine_unavailable")
        except sqlite3.OperationalError as e:
            if "interrupt" in str(e).lower():
                raise SearchTimeout() from e
            raise
        finally:
            con.close()
        return out

    def _filter_sql(self, f: dict[str, Any], alias: str = "b") -> tuple[str, list[Any]]:
        sql, args = "", []
        if f.get("period"):
            sql += f" AND {alias}.period=?"; args.append(f["period"])
        if f.get("year_from") is not None:
            sql += f" AND {alias}.year>=?"; args.append(f["year_from"])
        if f.get("year_to") is not None:
            sql += f" AND {alias}.year<=?"; args.append(f["year_to"])
        if f.get("book"):
            sql += f" AND {alias}.book_id=?"; args.append(f["book"])
        return sql, args

    def _count(self, con, from_where: str, args: list[Any], req: SearchRequest) -> tuple[int, str]:
        cap = None if req.exact_total else req.count_cap
        q = f"SELECT COUNT(*) FROM (SELECT 1 {from_where}" + (f" LIMIT {cap})" if cap else ")")
        n = con.execute(q, args).fetchone()[0]
        return n, ("gte" if cap and n >= cap else "eq")

    def _search_book(self, con, req: SearchRequest) -> Group:
        fsql, fargs = self._filter_sql(req.filters)
        fw = f"FROM fts_book f JOIN books b ON b.rid=f.rowid WHERE fts_book MATCH ?{fsql}"
        args = [req.query.fts(), *fargs]
        g = Group()
        g.total, g.total_relation = self._count(con, fw, args, req)
        order = "bm25(fts_book,10,3,1)" if req.sort == "relevance" else "b.rid"
        for r in con.execute(f"SELECT b.*, bm25(fts_book,10,3,1) s {fw} ORDER BY {order} LIMIT ? OFFSET ?",
                             [*args, req.limit, req.offset]):
            g.hits.append(Hit(self.info.name, "book", r["book_id"], r["title"], -r["s"],
                              url=self._url("book", book_id=r["book_id"]), meta=self._book_meta(r)))
        return g

    @staticmethod
    def _book_meta(r) -> dict[str, Any]:
        m = {"author": r["author"], "period": r["period"], "year": r["year"], "total_page": r["total_page"]}
        m.update(json.loads(r["extra"] or "{}"))
        return {k: v for k, v in m.items() if v not in (None, "", 0) and not is_null_text(v)}

    def _search_section(self, con, req: SearchRequest) -> Group:
        fsql, fargs = self._filter_sql(req.filters)
        fw = ("FROM fts_section f JOIN sections s ON s.id=f.rowid JOIN books b ON b.book_id=s.book_id "
              f"WHERE fts_section MATCH ?{fsql}")
        args = [req.query.fts(), *fargs]
        g = Group()
        g.total, g.total_relation = self._count(con, fw, args, req)
        order = "bm25(fts_section)" if req.sort == "relevance" else "s.id"
        for r in con.execute(
                f"SELECT s.*, b.title book_title, b.min_page, bm25(fts_section) sc {fw} ORDER BY {order} LIMIT ? OFFSET ?",
                [*args, req.limit, req.offset]):
            mp = r["min_page"]
            g.hits.append(Hit(self.info.name, "section", str(r["id"]), r["title"], -r["sc"],
                              url=self._url("section", book_id=r["book_id"], section_id=r["id"]),
                              meta={"book_id": r["book_id"], "book_title": r["book_title"], "level": r["level"],
                                    "start_page": r["start_page"], "end_page": r["end_page"],
                                    **({"start_local_page": r["start_page"] - mp + 1} if mp else {})}))
        return g

    # page search: (id, book_id, page_no, score) rows from the engine, then enrichment
    def _search_page(self, con, req: SearchRequest) -> Group:
        g, rows = (self._pages_manticore if self.is_manticore else self._pages_fts5)(con, req)
        texts = self.fetch_page_texts([r[0] for r in rows]) if (req.snippets and rows) else {}
        books = {}
        for bid in {r[1] for r in rows}:
            b = con.execute("SELECT book_id,title,min_page,period,year FROM books WHERE book_id=?", (bid,)).fetchone()
            if b:
                books[bid] = b
        for pid, bid, page_no, score in rows:
            b = books.get(bid)
            mp = (b["min_page"] if b else None) or page_no
            sec = con.execute("SELECT title FROM sections WHERE book_id=? AND start_page<=? AND end_page>=? "
                              "ORDER BY level DESC LIMIT 1", (bid, page_no, page_no)).fetchone()
            local = page_no - mp + 1
            title = b["title"] if b else bid
            g.hits.append(Hit(
                self.info.name, "page", f"{bid}:{page_no}", f"{title} · p.{local}", score,
                snippet=make_snippet(texts[pid], req.query.terms) if pid in texts else None,
                url=self._url("page", book_id=bid, page_no=page_no, local_page=local),
                meta={"book_id": bid, "book_title": title, "page_no": page_no, "local_page": local,
                      "section": sec["title"] if sec else None,
                      "period": b["period"] if b else None, "year": b["year"] if b else None}))
        return g

    def _pages_fts5(self, con, req: SearchRequest):
        fsql, fargs = self._filter_sql(req.filters)
        if fsql:
            fw = ("FROM fts_page f JOIN pages p ON p.id=f.rowid JOIN books b ON b.book_id=p.book_id "
                  f"WHERE fts_page MATCH ?{fsql}")
        else:
            fw = "FROM fts_page f JOIN pages p ON p.id=f.rowid WHERE fts_page MATCH ?"
        args = [req.query.fts(), *fargs]
        g = Group()
        g.total, g.total_relation = self._count(con, fw, args, req)
        order = "bm25(fts_page)" if req.sort == "relevance" else "p.id"
        rows = [(r[0], r[1], r[2], -r[3]) for r in con.execute(
            f"SELECT p.id, p.book_id, p.page_no, bm25(fts_page) {fw} ORDER BY {order} LIMIT ? OFFSET ?",
            [*args, req.limit, req.offset])]
        return g, rows

    def _pages_manticore(self, con, req: SearchRequest):
        import pymysql

        f, where = req.filters, [f"MATCH('{_mt_escape(req.query.manticore())}')"]
        rids: list[int] | None = None
        if f.get("book") or f.get("period"):
            sql, args = "SELECT rid FROM books WHERE 1=1", []
            if f.get("book"):
                sql += " AND book_id=?"; args.append(f["book"])
            if f.get("period"):
                sql += " AND period=?"; args.append(f["period"])
            rids = [r[0] for r in con.execute(sql, args)]
            if not rids:
                return _empty(), []
            where.append(f"book_rid IN ({','.join(str(int(x)) for x in rids)})")
        if f.get("year_from") is not None:
            where.append(f"year>={int(f['year_from'])}")
        if f.get("year_to") is not None:
            where.append(f"year<={int(f['year_to'])}")
        rel = req.sort == "relevance"
        sql = (f"SELECT id, book_rid, page_no, WEIGHT() AS w FROM {self.engine['table']} "
               f"WHERE {' AND '.join(where)} "
               f"ORDER BY {'w DESC, id ASC' if rel else 'id ASC'} LIMIT {int(req.offset)},{int(req.limit)} "
               f"OPTION ranker={'bm25' if rel else 'none'}, max_matches={max(1000, req.offset + req.limit)}, "
               f"max_query_time={int(req.timeout_ms)}")
        try:
            mc = pymysql.connect(host=self.engine.get("host", "127.0.0.1"), port=int(self.engine.get("port", 9306)),
                                 user="", charset="utf8mb4", autocommit=True,
                                 read_timeout=req.timeout_ms / 1000 + 5, connect_timeout=5)
        except pymysql.MySQLError as e:
            raise EngineUnavailable(str(e)) from e
        try:
            with mc.cursor() as c:
                c.execute(sql)
                hits = c.fetchall()
                c.execute("SHOW META")
                meta = {k: v for k, v in c.fetchall()}
        except pymysql.err.OperationalError as e:
            if "timed out" in str(e).lower() or e.args and e.args[0] in (2013,):
                raise SearchTimeout() from e
            raise
        finally:
            mc.close()
        g = Group(total=int(meta.get("total_found", 0)))
        if "max_query_time" in str(meta.get("warning", "")):
            g.total_relation = "gte"        # stopped early: total and ranking are partial
        rid2book = {r[0]: r[1] for r in con.execute(
            f"SELECT rid, book_id FROM books WHERE rid IN ({','.join(str(int(h[1])) for h in hits) or '0'})")}
        return g, [(int(h[0]), rid2book.get(int(h[1]), str(h[1])), int(h[2]), float(h[3])) for h in hits]

    # ----- lookups --------------------------------------------------------
    def get_book(self, book_id: str) -> dict[str, Any] | None:
        con = open_index(self.path, readonly=True)
        try:
            r = con.execute("SELECT * FROM books WHERE book_id=?", (book_id,)).fetchone()
            if not r:
                return None
            secs = [dict(s) for s in con.execute(
                "SELECT id,title,level,start_page,end_page FROM sections WHERE book_id=? ORDER BY start_page,id", (book_id,))]
            return {"db": self.info.name, "id": r["book_id"], "title": r["title"], "meta": self._book_meta(r),
                    "min_page": r["min_page"], "sections": secs}
        finally:
            con.close()

    def get_page(self, book_id: str, page_no: int) -> dict[str, Any] | None:
        con = open_index(self.path, readonly=True)
        try:
            b = con.execute("SELECT title,min_page FROM books WHERE book_id=?", (book_id,)).fetchone()
        finally:
            con.close()
        if not b:
            return None
        text = self.fetch_page(book_id, page_no)
        if text is None:
            return None
        out = {"db": self.info.name, "book_id": book_id, "book_title": b["title"], "page_no": page_no,
               "local_page": page_no - (b["min_page"] or page_no) + 1, "text": text}
        if self.info.license:
            out["license"] = self.info.license
        if self.info.attribution:
            out["attribution"] = self.info.attribution
        return out

    def stats(self) -> dict[str, Any]:
        if not self.path.exists():
            return {"indexed": False, "engine": self.engine["type"]}
        con = open_index(self.path, readonly=True)
        try:
            c = lambda t: con.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
            built = con.execute("SELECT v FROM meta WHERE k='built_at'").fetchone()
            out = {"indexed": True, "engine": self.engine["type"], "books": c("books"), "sections": c("sections"),
                   "built_at": built[0] if built else None}
            if not self.is_manticore:
                out["pages"] = c("pages")
            return out
        finally:
            con.close()


def _mt_escape(s: str) -> str:
    return s.replace("\\", "\\\\").replace("'", "\\'")
