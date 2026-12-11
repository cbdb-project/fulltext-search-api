"""Text normalisation shared by indexing and querying.

Chinese has no word boundaries, so the index is **one token per character**
and phrase queries rely on token positions.  Rules (identical for index
and query, which is what makes phrase matching reliable):

* NFKC-normalised, lower-cased.
* Whitespace (incl. U+3000) is ignored: OCR/layout spaces do not break a phrase.
* Placeholder marks ``○ □ ■ ? ？ ∈`` are ignored as well.
* Any other punctuation/symbol is a **break**: it emits the sentinel token
  ``zbrk`` so a phrase can never match across it.
* Runs of ASCII letters/digits form one token (``Qing2`` is one token).
"""
from __future__ import annotations

import html
import re
import unicodedata

BREAK = "zbrk"
_IGNORED = set("○□■?？∈")


def to_tokens(text: str) -> list[str]:
    out: list[str] = []
    ascii_run: list[str] = []

    def flush() -> None:
        if ascii_run:
            out.append("".join(ascii_run))
            ascii_run.clear()

    def brk() -> None:
        flush()
        if out and out[-1] != BREAK:
            out.append(BREAK)

    for ch in unicodedata.normalize("NFKC", text).lower():
        if ch.isspace() or ch in _IGNORED:
            # whitespace ends an ASCII word but never breaks a CJK phrase
            flush()
            continue
        if ch.isascii() and ch.isalnum():
            ascii_run.append(ch)
            continue
        cat = unicodedata.category(ch)
        if cat[0] in "LN" or cat == "Mn":
            flush()
            out.append(ch)
        elif cat[0] in "CZ":
            flush()
        else:  # punctuation, symbols
            brk()
    flush()
    while out and out[-1] == BREAK:
        out.pop()
    return out


def index_text(text: str) -> str:
    """Space-joined tokens, ready for an FTS5 column."""
    return " ".join(to_tokens(text))


def _char_pattern(term: str) -> re.Pattern[str]:
    gap = r"[\s\u3000○□■?？∈]*"
    return re.compile(gap.join(re.escape(c) for c in term if not c.isspace()), re.I)


def make_snippet(text: str, terms: list[str], width: int = 50) -> str | None:
    """Return an HTML-escaped excerpt with the first hit wrapped in <mark>."""
    for term in terms:
        if not term:
            continue
        m = _char_pattern(term).search(text)
        if m:
            a, b = max(0, m.start() - width), min(len(text), m.end() + width)
            return (
                ("…" if a else "")
                + html.escape(text[a:m.start()])
                + "<mark>" + html.escape(text[m.start():m.end()]) + "</mark>"
                + html.escape(text[m.end():b])
                + ("…" if b < len(text) else "")
            )
    return None
