"""The service's own copy of a database: one self-contained SQLite file per database.

A *store* holds the canonical data of one searchable database — books, sections and the
full text of every page — so that the running service depends on nothing but its own
files.  Search indexes (the SQLite catalog, the fts5 or Manticore page index) are derived
from the store and can be rebuilt from it at any time.

Why SQLite: no extra server process or resident memory (it matters on a small host that
also runs other services), point lookups by primary key for snippets and page reads,
safe concurrent readers, and the whole database is one file to copy, back up or verify.

Data gets into a store with ``fulltext-search import``, which reads any source's loaders
(``iter_books`` / ``iter_sections`` / ``iter_pages``) — for example an upstream SQL
database read once through a read-only account — and ``fulltext-search compare`` checks
the result against the original, book by book, before the original is retired.

Format (``meta.format = 1``)::

    books(book_id TEXT PRIMARY KEY, title, author, period, year INTEGER, edition,
          total_page INTEGER, extra_text TEXT, extra TEXT /* JSON object */)
    sections(id INTEGER PRIMARY KEY, book_id, title, start_page INTEGER, end_page INTEGER, level INTEGER)
    pages(id INTEGER PRIMARY KEY, book_id TEXT NOT NULL, page_no INTEGER NOT NULL, text TEXT NOT NULL)

Books keep their import order (rowid), which is the order the catalog and ``sort=order`` use.
"""
from __future__ import annotations

import json
import sqlite3
import time
import zlib
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator

from .models import SourceInfo
from .sources.base import IndexedSource

FORMAT = "1"

STORE_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v TEXT);
CREATE TABLE IF NOT EXISTS books(
  book_id TEXT PRIMARY KEY, title TEXT, author TEXT, period TEXT, year INTEGER, edition TEXT,
  total_page INTEGER, extra_text TEXT, extra TEXT);
CREATE TABLE IF NOT EXISTS sections(
  id INTEGER PRIMARY KEY, book_id TEXT NOT NULL, title TEXT, start_page INTEGER, end_page INTEGER, level INTEGER);
CREATE TABLE IF NOT EXISTS pages(id INTEGER PRIMARY KEY, book_id TEXT NOT NULL, page_no INTEGER NOT NULL, text TEXT NOT NULL);
"""
STORE_INDEXES = """
CREATE INDEX IF NOT EXISTS sections_book ON sections(book_id, start_page);
CREATE INDEX IF NOT EXISTS pages_book ON pages(book_id, page_no);
"""


def _connect(path: Path, readonly: bool) -> sqlite3.Connection:
    if readonly:
        con = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True, check_same_thread=False)
    else:
        con = sqlite3.connect(path, check_same_thread=False)
    con.row_factory = sqlite3.Row
    return con


# ----------------------------------------------------------------------------------------
# import
# ----------------------------------------------------------------------------------------
def import_store(src: IndexedSource, out: str | Path, *, origin: str = "", progress: Callable = print) -> dict[str, int]:
    """Copy every book, section and page of ``src`` into a new store at ``out``.

    Written to ``<out>.building`` and moved into place only when complete, so a failed or
    interrupted import never leaves a half-written store behind.  Returns the row counts."""
    out = Path(out)
    tmp = out.with_name(out.name + ".building")
    tmp.unlink(missing_ok=True)
    out.parent.mkdir(parents=True, exist_ok=True)
    con = _connect(tmp, readonly=False)
    con.execute("PRAGMA journal_mode=OFF")
    con.execute("PRAGMA synchronous=OFF")
    con.executescript(STORE_SCHEMA)
    counts = {"books": 0, "sections": 0, "pages": 0}

    progress("books …")
    for b in src.iter_books():
        con.execute("INSERT INTO books VALUES(?,?,?,?,?,?,?,?,?)",
                    (b["id"], b.get("title"), b.get("author"), b.get("period"), b.get("year"), b.get("edition"),
                     b.get("total_page"), b.get("extra_text"), json.dumps(b.get("extra") or {}, ensure_ascii=False)))
        counts["books"] += 1
    progress(f"  {counts['books']} books")

    progress("sections …")
    batch: list[tuple] = []
    for s in src.iter_sections():
        batch.append((s["id"], s["book_id"], s.get("title"), s.get("start_page"), s.get("end_page"), s.get("level", 0)))
        if len(batch) >= 10000:
            con.executemany("INSERT INTO sections VALUES(?,?,?,?,?,?)", batch); batch.clear()
        counts["sections"] += 1
    if batch:
        con.executemany("INSERT INTO sections VALUES(?,?,?,?,?,?)", batch)
    progress(f"  {counts['sections']} sections")

    progress("pages …")
    t0 = time.time()
    for chunk in src.iter_pages(0):
        con.executemany("INSERT INTO pages VALUES(?,?,?,?)",
                        [(p["id"], p["book_id"], p["page_no"], p["text"] or "") for p in chunk])
        con.commit()
        before = counts["pages"]
        counts["pages"] += len(chunk)
        if counts["pages"] // 100000 > before // 100000:
            progress(f"  {counts['pages']} pages, {counts['pages'] / (time.time() - t0):.0f}/s")
    progress(f"  {counts['pages']} pages")

    progress("indexes …")
    con.executescript(STORE_INDEXES)
    meta = {"format": FORMAT, "origin": origin, "imported_at": time.strftime("%Y-%m-%d %H:%M:%SZ", time.gmtime()),
            **{f"count_{k}": str(v) for k, v in counts.items()}}
    con.executemany("INSERT OR REPLACE INTO meta VALUES(?,?)", list(meta.items()))
    con.commit()
    con.execute("ANALYZE")
    con.execute("PRAGMA journal_mode=DELETE")    # one self-contained file
    con.close()
    tmp.replace(out)
    progress(f"store written: {out}")
    return counts


# ----------------------------------------------------------------------------------------
# verification
# ----------------------------------------------------------------------------------------
def fingerprint(src: IndexedSource, progress: Callable = print) -> dict[str, Any]:
    """Everything that must survive a copy, reduced to comparable values:
    each book's record, each section, and per book: page count, page-number range and a
    checksum over (page id, page number, text)."""
    books = {}
    for b in src.iter_books():
        books[b["id"]] = (b.get("title"), b.get("author"), b.get("period"), b.get("year"), b.get("edition"),
                          b.get("total_page"), b.get("extra_text") or None,
                          json.dumps(b.get("extra") or {}, ensure_ascii=False, sort_keys=True))
    sections = {}
    for s in src.iter_sections():
        sections[int(s["id"])] = (s["book_id"], s.get("title"), s.get("start_page"), s.get("end_page"), s.get("level", 0))
    pages: dict[str, list[int]] = {}
    n = 0
    for chunk in src.iter_pages(0):
        for p in chunk:
            crc = zlib.crc32(f'{p["id"]}\t{p["page_no"]}\t'.encode() + (p["text"] or "").encode("utf-8"))
            e = pages.setdefault(p["book_id"], [0, 1 << 62, -1, 0])
            e[0] += 1
            e[1] = min(e[1], p["page_no"]); e[2] = max(e[2], p["page_no"])
            e[3] = (e[3] + crc) & 0xFFFFFFFFFFFFFFFF
        n += len(chunk)
        if n % 500000 < len(chunk):
            progress(f"  … {n} pages read")
    return {"books": books, "sections": sections, "pages": {k: tuple(v) for k, v in pages.items()}, "page_total": n}


def compare(a: IndexedSource, b: IndexedSource, progress: Callable = print, max_report: int = 20) -> list[str]:
    """Differences between two sources (an empty list means identical)."""
    progress("reading A …"); fa = fingerprint(a, progress)
    progress("reading B …"); fb = fingerprint(b, progress)
    diffs: list[str] = []
    for part in ("books", "sections", "pages"):
        da, db = fa[part], fb[part]
        only_a, only_b = sorted(set(da) - set(db)), sorted(set(db) - set(da))
        changed = sorted(k for k in set(da) & set(db) if da[k] != db[k])
        for label, keys in (("only in A", only_a), ("only in B", only_b), ("different", changed)):
            if keys:
                diffs.append(f"{part}: {len(keys)} {label}, e.g. {keys[:max_report]}")
        progress(f"{part}: A={len(da)} B={len(db)} only-A={len(only_a)} only-B={len(only_b)} different={len(changed)}")
    progress(f"pages read: A={fa['page_total']} B={fb['page_total']}")
    if fa["page_total"] != fb["page_total"]:
        diffs.append(f"page totals differ: {fa['page_total']} vs {fb['page_total']}")
    return diffs


# ----------------------------------------------------------------------------------------
# the source that reads a store
# ----------------------------------------------------------------------------------------
class StoreSource(IndexedSource):
    """A searchable database whose data lives in a store file (see module docstring)."""

    def __init__(self, info: SourceInfo, index_path, store_path, url_templates=None, engine=None,
                 page_chunk: int = 5000):
        super().__init__(info, index_path, url_templates, engine)
        self.store = Path(store_path)
        self.page_chunk = page_chunk

    def _store(self) -> sqlite3.Connection:
        return _connect(self.store, readonly=True)

    def iter_books(self) -> Iterable[dict[str, Any]]:
        con = self._store()
        try:
            for r in con.execute("SELECT * FROM books ORDER BY rowid"):
                yield {"id": r["book_id"], "title": r["title"], "author": r["author"], "period": r["period"],
                       "year": r["year"], "edition": r["edition"], "total_page": r["total_page"],
                       "extra_text": r["extra_text"], "extra": json.loads(r["extra"] or "{}")}
        finally:
            con.close()

    def iter_sections(self) -> Iterable[dict[str, Any]]:
        con = self._store()
        try:
            for r in con.execute("SELECT id,book_id,title,start_page,end_page,level FROM sections ORDER BY id"):
                yield {"id": r["id"], "book_id": r["book_id"], "title": r["title"], "start_page": r["start_page"],
                       "end_page": r["end_page"], "level": r["level"]}
        finally:
            con.close()

    def iter_pages(self, after_id: int) -> Iterator[list[dict[str, Any]]]:
        con = self._store()
        try:
            last = after_id
            while True:
                rows = con.execute("SELECT id,book_id,page_no,text FROM pages WHERE id>? ORDER BY id LIMIT ?",
                                   (last, self.page_chunk)).fetchall()
                if not rows:
                    return
                last = rows[-1]["id"]
                yield [{"id": r["id"], "book_id": r["book_id"], "page_no": r["page_no"], "text": r["text"]} for r in rows]
        finally:
            con.close()

    def fetch_page_texts(self, ids: list[int]) -> dict[int, str]:
        if not ids:
            return {}
        con = self._store()
        try:
            q = "SELECT id,text FROM pages WHERE id IN (%s)" % ",".join("?" * len(ids))
            return {r["id"]: r["text"] for r in con.execute(q, ids)}
        finally:
            con.close()

    def fetch_page(self, book_id: str, page_no: int) -> str | None:
        con = self._store()
        try:
            r = con.execute("SELECT text FROM pages WHERE book_id=? AND page_no=?", (book_id, page_no)).fetchone()
            return r["text"] if r else None
        finally:
            con.close()

    def fetch_page_range(self, book_id: str, first: int, last: int, offset: int, limit: int) -> list[tuple[int, str]]:
        con = self._store()
        try:
            return [(r["page_no"], r["text"]) for r in con.execute(
                "SELECT page_no, text FROM pages WHERE book_id=? AND page_no BETWEEN ? AND ? ORDER BY page_no "
                "LIMIT ? OFFSET ?", (book_id, first, last, limit, offset))]
        finally:
            con.close()

    def book_page_offsets(self) -> dict[str, int]:
        con = self._store()
        try:
            return {r[0]: r[1] for r in con.execute("SELECT book_id, MIN(page_no) FROM pages GROUP BY book_id")}
        finally:
            con.close()

    def stats(self) -> dict[str, Any]:
        out = super().stats()
        if self.store.exists():
            con = self._store()
            try:
                m = dict(con.execute("SELECT k, v FROM meta").fetchall())
            finally:
                con.close()
            out["store"] = {"pages": int(m.get("count_pages", 0)), "imported_at": m.get("imported_at")}
        return out
