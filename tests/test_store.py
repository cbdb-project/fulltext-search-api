"""The store: import a database into the service's own SQLite file, verify it, serve from it."""
import sqlite3

from fulltext_search.models import SearchRequest
from fulltext_search.query import parse
from fulltext_search.sources import build_source
from fulltext_search.store import compare, import_store

from conftest import make_source

SPEC = {"type": "store", "name": "lib", "title": {"en": "Library", "zh-Hant": "文庫"},
        "license": "CC BY-NC-SA 4.0", "attribution": {"en": "Credit line", "zh-Hant": "署名"}}


def _store_source(tmp_path, upstream, **extra):
    store = tmp_path / "store" / "lib.sqlite"
    counts = import_store(upstream, store, origin="test", progress=lambda *_: None)
    src = build_source({**SPEC, "store": str(store), "index": str(tmp_path / "lib-catalog.sqlite"), **extra})
    src.build(progress=lambda *_: None)
    return src, store, counts


def test_import_counts_and_atomic_file(tmp_path):
    up = make_source(tmp_path)
    _, store, counts = _store_source(tmp_path, up)
    assert counts == {"books": 2, "sections": 3, "pages": 5}
    assert store.exists() and not store.with_name(store.name + ".building").exists()
    meta = dict(sqlite3.connect(store).execute("SELECT k, v FROM meta").fetchall())
    assert meta["format"] == "1" and meta["count_pages"] == "5" and meta["origin"] == "test"


def test_store_is_identical_to_its_origin(tmp_path):
    up = make_source(tmp_path)
    src, _, _ = _store_source(tmp_path, up)
    assert compare(up, src, progress=lambda *_: None) == []


def test_compare_finds_a_changed_page(tmp_path):
    up = make_source(tmp_path)
    src, store, _ = _store_source(tmp_path, up)
    con = sqlite3.connect(store)
    con.execute("UPDATE pages SET text = text || '。' WHERE id = 2")
    con.commit(); con.close()
    diffs = compare(up, src, progress=lambda *_: None)
    assert len(diffs) == 1 and diffs[0].startswith("pages: 1 different") and "'A1'" in diffs[0]


def test_compare_finds_missing_book(tmp_path):
    up = make_source(tmp_path)
    src, store, _ = _store_source(tmp_path, up)
    con = sqlite3.connect(store)
    con.execute("DELETE FROM books WHERE book_id='B2'")
    con.execute("DELETE FROM pages WHERE book_id='B2'")
    con.commit(); con.close()
    diffs = compare(up, src, progress=lambda *_: None)
    assert any(d.startswith("books: 1 only in A") for d in diffs)
    assert any(d.startswith("page totals differ") for d in diffs)


def test_search_from_store_matches_origin(tmp_path):
    up = make_source(tmp_path)
    src, _, _ = _store_source(tmp_path, up)
    for q in ("舉人", "舉人 -知縣", "江南", "選舉", "鄭成功"):
        req = SearchRequest(query=parse(q), scopes=("book", "section", "page"))
        a, b = up.search(req), src.search(req)
        for scope in ("book", "section", "page"):
            assert [h.id for h in a[scope].hits] == [h.id for h in b[scope].hits], (q, scope)
            assert [h.snippet for h in a[scope].hits] == [h.snippet for h in b[scope].hits], (q, scope)


def test_page_and_description_carry_license(tmp_path):
    src, _, _ = _store_source(tmp_path, make_source(tmp_path))
    page = src.get_page("A1", 1)
    assert page["text"].startswith("乾隆元年") and page["license"] == "CC BY-NC-SA 4.0"
    assert page["attribution"]["zh-Hant"] == "署名"
    d = src.info.as_dict()
    assert d["license"] == "CC BY-NC-SA 4.0" and d["attribution"]["en"] == "Credit line"
    assert src.stats()["store"]["pages"] == 5


def test_store_source_needs_no_origin(tmp_path):
    """After import the origin can disappear: the store answers on its own."""
    up = make_source(tmp_path)
    src, _, _ = _store_source(tmp_path, up)
    up.data.unlink()
    assert src.get_page("B2", 2)["text"].startswith("物產")
    req = SearchRequest(query=parse("舉人"), scopes=("page",))
    assert src.search(req)["page"].total == 3
