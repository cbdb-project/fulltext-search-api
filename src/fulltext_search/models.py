from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

SCOPES = ("database", "book", "section", "page")


@dataclass
class SearchRequest:
    query: "Any"                      # ParsedQuery
    scopes: tuple[str, ...] = ("database", "book", "section", "page")
    limit: int = 10
    offset: int = 0
    sort: str = "relevance"           # relevance | order   (order = corpus order, cheapest)
    filters: dict[str, Any] = field(default_factory=dict)  # period, year_from, year_to, book
    snippets: bool = True
    exact_total: bool = False
    timeout_ms: int = 8000
    count_cap: int = 10000


@dataclass
class Hit:
    db: str
    type: str                         # database | book | section | page
    id: str
    title: str
    score: float = 0.0
    snippet: str | None = None
    url: str | None = None
    meta: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        d = {"db": self.db, "type": self.type, "id": self.id, "title": self.title,
             "score": round(self.score, 6), "snippet": self.snippet, "meta": self.meta}
        if self.url:
            d["url"] = self.url
        return d


@dataclass
class Group:
    total: int = 0
    total_relation: str = "eq"        # eq | gte  (gte = capped, like Elasticsearch)
    hits: list[Hit] = field(default_factory=list)
    error: str | None = None          # this group could not be answered (others may still be fine)


@dataclass
class SourceInfo:
    name: str
    title: dict[str, str]             # {"en": ..., "zh-Hant": ...}
    description: dict[str, str]
    aliases: list[str] = field(default_factory=list)
    scopes: tuple[str, ...] = ("book", "section", "page")
    homepage: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {"name": self.name, "title": self.title, "description": self.description,
                "aliases": self.aliases, "scopes": list(self.scopes), "homepage": self.homepage}


class SearchTimeout(Exception):
    pass


class EngineUnavailable(Exception):
    pass
