"""Reader for an upstream local-gazetteer MySQL schema (``books``, ``sections_index``,
``contents_myisam_ft``), used to **import** that data into the service's own store::

    fulltext-search import <name> --out /var/lib/fulltext-search/store/<db>.sqlite

It only ever reads (``SET SESSION TRANSACTION READ ONLY``, keyset pagination in small
chunks).  ``books_where`` selects a subset of books — e.g. one upstream collection — and
sections and pages follow the selected books.  Once a store has been imported and
verified (``fulltext-search compare``), the running service no longer needs the upstream
database at all; it can still serve directly from MySQL, but that is not recommended.

Page numbers upstream are corpus-global; hits therefore carry both ``page_no``
(global) and ``local_page`` (1-based inside the book).
"""
from __future__ import annotations

import os
from typing import Any, Iterable, Iterator

import pymysql

from ..models import SourceInfo
from .base import IndexedSource
from .base import clean_value as _clean

INFO = SourceInfo(
    name="gazetteers",
    title={"en": "Local Gazetteers", "zh-Hant": "地方志"},
    description={
        "en": "Digitised Chinese local gazetteers: bibliographic records, tables of contents and page text.",
        "zh-Hant": "數位化中國地方志：書目、目錄與逐頁全文。",
    },
    aliases=["gazetteer", "difangzhi", "地方志", "方志"],
    scopes=("book", "section", "page"),
)


class GazetteersSource(IndexedSource):
    def __init__(self, index_path, mysql: dict[str, Any] | None = None, url_templates=None,
                 page_chunk: int = 5000, max_pages: int | None = None, engine: dict[str, Any] | None = None,
                 books_where: str | None = None):
        super().__init__(INFO, index_path, url_templates, engine)
        self.mysql = mysql or {}
        self.books_where = books_where      # SQL condition on `books`, written by the operator in config
        self._ids: set[str] | None = None
        self.page_chunk = page_chunk
        self.max_pages = max_pages        # testing/benchmarking only: index just the first N pages

    def _connect(self):
        m = self.mysql
        if m.get("password_file"):          # e.g. /etc/fulltext-search/mysql.pw, mode 600
            with open(m["password_file"], encoding="utf-8") as fh:
                password = fh.read().strip()
        else:
            password = os.environ.get(m.get("password_env", "GAZETTEERS_MYSQL_PASSWORD"), m.get("password", ""))
        return pymysql.connect(
            host=m.get("host", "127.0.0.1"), port=int(m.get("port", 3306)), user=m.get("user", "readonly"),
            password=password,
            database=m.get("database", "gazetteer"), charset="utf8mb4", read_timeout=300,
            cursorclass=pymysql.cursors.DictCursor, init_command="SET SESSION TRANSACTION READ ONLY")

    def _where(self) -> str:
        return f" WHERE ({self.books_where})" if self.books_where else ""

    def _book_ids(self) -> set[str] | None:
        """Ids of the selected books (None = all).  Filtering sections and pages in Python
        avoids cross-table joins, which upstream may not be able to index."""
        if not self.books_where:
            return None
        if self._ids is None:
            con = self._connect()
            try:
                with con.cursor() as c:
                    c.execute("SELECT id FROM books" + self._where())
                    self._ids = {r["id"] for r in c.fetchall()}
            finally:
                con.close()
        return self._ids

    def iter_books(self) -> Iterable[dict[str, Any]]:
        con = self._connect()
        try:
            with con.cursor() as c:
                c.execute("SELECT id,name,author,dynasty AS period,book_year,edition,level1,level2,source,total_page,volume "
                          "FROM books" + self._where() + " ORDER BY id")
                for r in c.fetchall():
                    r = {k: _clean(v) for k, v in r.items()}
                    yield {"id": r["id"], "title": r["name"] or r["id"], "author": r["author"],
                           "period": r["period"], "year": r["book_year"] or None,
                           "edition": r["edition"], "total_page": r["total_page"],
                           "extra_text": " ".join(x for x in (r["level1"], r["level2"], r["volume"]) if x),
                           "extra": {"source": r["source"], "edition": r["edition"],
                                     "level1": r["level1"], "level2": r["level2"]}}
        finally:
            con.close()

    def iter_sections(self) -> Iterable[dict[str, Any]]:
        ids = self._book_ids()
        con = self._connect()
        try:
            with con.cursor(pymysql.cursors.SSDictCursor) as c:
                c.execute("SELECT id,book_id,name,start_page,end_page,level FROM sections_index")
                for r in c:
                    if ids is not None and r["book_id"] not in ids:
                        continue
                    yield {"id": r["id"], "book_id": r["book_id"], "title": r["name"].replace("!", " / "),
                           "start_page": r["start_page"], "end_page": r["end_page"], "level": r["level"]}
        finally:
            con.close()

    def iter_pages(self, after_id: int) -> Iterator[list[dict[str, Any]]]:
        """Keyset pagination: small, resumable, gentle on the upstream server."""
        ids = self._book_ids()
        con = self._connect()
        try:
            last, seen = after_id, 0
            while self.max_pages is None or seen < self.max_pages:
                with con.cursor() as c:
                    c.execute("SELECT id,book_id,page_no,content FROM contents_myisam_ft "
                              "WHERE id>%s ORDER BY id LIMIT %s", (last, self.page_chunk))
                    rows = c.fetchall()
                if not rows:
                    return
                last = rows[-1]["id"]
                if ids is not None:
                    rows = [r for r in rows if r["book_id"] in ids]
                    if not rows:
                        continue
                seen += len(rows)
                yield [{"id": r["id"], "book_id": r["book_id"], "page_no": r["page_no"], "text": r["content"]}
                       for r in rows]
        finally:
            con.close()

    def fetch_page_texts(self, ids: list[int]) -> dict[int, str]:
        if not ids:
            return {}
        try:
            con = self._connect()
            try:
                with con.cursor() as c:
                    c.execute("SELECT id,content FROM contents_myisam_ft WHERE id IN (%s)" % ",".join(["%s"] * len(ids)), ids)
                    return {r["id"]: r["content"] for r in c.fetchall()}
            finally:
                con.close()
        except pymysql.MySQLError:
            return {}     # snippets are optional; search still works if upstream is down

    def fetch_page(self, book_id: str, page_no: int) -> str | None:
        con = self._connect()
        try:
            with con.cursor() as c:
                c.execute("SELECT content FROM contents_myisam_ft WHERE book_id=%s AND page_no=%s", (book_id, page_no))
                r = c.fetchone()
                return r["content"] if r else None
        finally:
            con.close()

    def fetch_page_range(self, book_id: str, first: int, last: int, offset: int, limit: int) -> list[tuple[int, str]]:
        con = self._connect()
        try:
            with con.cursor() as c:
                c.execute("SELECT page_no, content FROM contents_myisam_ft WHERE book_id=%s AND page_no BETWEEN %s AND %s "
                          "ORDER BY page_no LIMIT %s OFFSET %s", (book_id, first, last, limit, offset))
                return [(r["page_no"], r["content"]) for r in c.fetchall()]
        finally:
            con.close()

    def book_page_offsets(self) -> dict[str, int]:
        """First (corpus-global) page number of every book, in one aggregate query."""
        con = self._connect()
        try:
            with con.cursor() as c:
                c.execute("SELECT book_id, MIN(page_no) AS p FROM contents_myisam_ft GROUP BY book_id")
                ids = self._book_ids()
                return {r["book_id"]: r["p"] for r in c.fetchall() if ids is None or r["book_id"] in ids}
        finally:
            con.close()
