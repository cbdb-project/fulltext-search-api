"""Tiny reference source over a JSONL file — also the template for new sources.

Each line: {"id","title","author","period","year","pages":["text of page 1", ...],
            "sections":[{"title","start_page","end_page"}]}   (page numbers 1-based, local)
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Iterable, Iterator

from ..models import SourceInfo
from .base import IndexedSource


class JsonlSource(IndexedSource):
    def __init__(self, info: SourceInfo, index_path, data_path, url_templates=None, engine=None):
        super().__init__(info, index_path, url_templates, engine)
        self.data = Path(data_path)
        self._texts: dict[int, tuple[str, int, str]] | None = None

    def _rows(self):
        for line in self.data.read_text(encoding="utf-8").splitlines():
            if line.strip():
                yield json.loads(line)

    def _pages(self):
        """(page id, book_id, page_no, text); page ids are 1..N over the file."""
        pid = 0
        for b in self._rows():
            for i, t in enumerate(b.get("pages", []), 1):
                pid += 1
                yield pid, str(b["id"]), i, t

    def iter_books(self) -> Iterable[dict[str, Any]]:
        for b in self._rows():
            yield {"id": str(b["id"]), "title": b["title"], "author": b.get("author"),
                   "period": b.get("period"), "year": b.get("year"), "total_page": len(b.get("pages", []))}

    def iter_sections(self) -> Iterable[dict[str, Any]]:
        n = 0
        for b in self._rows():
            for s in b.get("sections", []):
                n += 1
                yield {"id": n, "book_id": str(b["id"]), "title": s["title"],
                       "start_page": s["start_page"], "end_page": s["end_page"], "level": s.get("level", 1)}

    def iter_pages(self, after_id: int) -> Iterator[list[dict[str, Any]]]:
        yield [{"id": pid, "book_id": bid, "page_no": no, "text": t}
               for pid, bid, no, t in self._pages() if pid > after_id]

    def book_page_offsets(self) -> dict[str, int]:
        return {str(b["id"]): 1 for b in self._rows() if b.get("pages")}

    def _load(self) -> dict[int, tuple[str, int, str]]:
        if self._texts is None:
            self._texts = {pid: (bid, no, t) for pid, bid, no, t in self._pages()}
        return self._texts

    def fetch_page_texts(self, ids: list[int]) -> dict[int, str]:
        d = self._load()
        return {i: d[i][2] for i in ids if i in d}

    def fetch_page(self, book_id: str, page_no: int) -> str | None:
        return next((t for bid, no, t in self._load().values() if bid == book_id and no == page_no), None)
