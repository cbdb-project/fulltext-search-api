"""Query-string parser.

Syntax (deliberately small, close to what Wikisource / MediaWiki users expect):

    舉人 知縣          both phrases must occur (AND)
    "舉 人"            quoted: exact phrase (spaces inside are ignored for CJK)
    舉人 -知縣         must not contain 知縣
    +舉人              '+' is accepted and means the same as the default (required)

A bare word is already a phrase: ``舉人`` matches the two characters adjacent.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

from .text import to_tokens, BREAK

_PART = re.compile(r'([+-]?)(?:"([^"]*)"|(\S+))')


class QueryError(ValueError):
    pass


@dataclass
class ParsedQuery:
    raw: str
    required: list[list[str]] = field(default_factory=list)  # each = token list
    excluded: list[list[str]] = field(default_factory=list)

    @property
    def terms(self) -> list[str]:
        """Human-readable positive terms (for snippets)."""
        return ["".join(p) if all(len(t) == 1 for t in p) else " ".join(p) for p in self.required]

    @property
    def has_single_char_term(self) -> bool:
        return any(len(p) == 1 and len(p[0]) == 1 for p in self.required)

    def fts(self) -> str:
        """FTS5 MATCH expression."""
        def phrase(p: list[str]) -> str:
            return '"' + " ".join(p) + '"'
        pos = " AND ".join(phrase(p) for p in self.required)
        if self.excluded:
            neg = " OR ".join(phrase(p) for p in self.excluded)
            return f"({pos}) NOT ({neg})"
        return pos

    def manticore(self) -> str:
        """Manticore extended-query expression (implicit AND, ``-`` = NOT).
        Tokens are letters/digits only after normalisation, so no operator can leak in."""
        pos = " ".join('"' + " ".join(p) + '"' for p in self.required)
        neg = " ".join('-"' + " ".join(p) + '"' for p in self.excluded)
        return f"{pos} {neg}".strip()


def _split_phrases(tokens: list[str]) -> list[list[str]]:
    """A punctuation break inside a term splits it into independent phrases."""
    out, cur = [], []
    for t in tokens:
        if t == BREAK:
            if cur:
                out.append(cur)
            cur = []
        else:
            cur.append(t)
    if cur:
        out.append(cur)
    return out


def parse(q: str, *, max_len: int = 200, max_terms: int = 8) -> ParsedQuery:
    q = (q or "").strip()
    if not q:
        raise QueryError("empty query")
    if len(q) > max_len:
        raise QueryError(f"query longer than {max_len} characters")
    pq = ParsedQuery(raw=q)
    for sign, quoted, bare in _PART.findall(q):
        phrases = _split_phrases(to_tokens(quoted if quoted else bare))
        (pq.excluded if sign == "-" else pq.required).extend(phrases)
    if not pq.required:
        raise QueryError("query needs at least one positive term")
    if len(pq.required) + len(pq.excluded) > max_terms:
        raise QueryError(f"more than {max_terms} terms")
    return pq
