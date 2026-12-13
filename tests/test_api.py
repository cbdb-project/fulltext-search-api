from fastapi.testclient import TestClient

from fulltext_search.app import create_app
from fulltext_search.service import Registry

from conftest import make_source, BOOKS


def client(cfg, registry, host="1.2.3.4"):
    return TestClient(create_app(cfg, registry), client=(host, 5000))


def test_search_shape_and_headers(cfg, registry):
    r = client(cfg, registry).get("/v1/search", params={"q": "舉人"})
    assert r.status_code == 200
    b = r.json()
    assert set(b["groups"]) == {"database", "book", "section", "page"}
    assert b["groups"]["page"]["total"] == 3
    assert "RateLimit-Remaining" in r.headers


def test_database_name_is_searchable(cfg, registry):
    g = client(cfg, registry).get("/v1/search", params={"q": "文庫", "scope": "database"}).json()["groups"]
    assert [h["id"] for h in g["database"]["hits"]] == ["gz"]


def test_errors(cfg, registry):
    c = client(cfg, registry, "127.0.0.1")
    assert c.get("/v1/search", params={"q": "-x"}).json()["error"]["code"] == "bad_query"
    assert c.get("/v1/search", params={"q": "舉人", "scope": "nope"}).json()["error"]["code"] == "bad_scope"
    assert c.get("/v1/search", params={"q": "舉人", "db": "zzz"}).status_code == 404
    assert c.get("/v1/search", params={"q": "舉人", "offset": 5000}).json()["error"]["code"] == "window_too_deep"


def test_anonymous_gets_429_with_retry_after(cfg, registry):
    c = client(cfg, registry)
    codes = [c.get("/v1/search", params={"q": "舉人"}).status_code for _ in range(6)]
    assert 429 in codes
    r = c.get("/v1/search", params={"q": "舉人"})
    assert r.status_code == 429 and int(r.headers["Retry-After"]) >= 1
    assert r.json()["error"]["code"] in {"rate_limited", "budget_exceeded"}


def test_limits_endpoint_is_public_and_free(cfg, registry):
    r = client(cfg, registry).get("/v1/limits")
    assert r.status_code == 200 and r.json()["you"]["tier"] == "anonymous"


def test_multi_database_search(cfg, tmp_path, fts5_source):
    other = make_source(tmp_path, "other", [dict(BOOKS[1], id="Z9", title="別處縣志")])
    c = client(cfg, Registry([fts5_source, other]), "127.0.0.1")
    b = c.get("/v1/search", params={"q": "舉人", "scope": "page", "limit": 10}).json()
    assert {h["db"] for h in b["groups"]["page"]["hits"]} == {"gz", "other"}
    assert b["groups"]["page"]["total"] == 4
    only = c.get("/v1/search", params={"q": "舉人", "scope": "page", "db": "other"}).json()
    assert {h["db"] for h in only["groups"]["page"]["hits"]} == {"other"}


def test_lookups(cfg, registry):
    c = client(cfg, registry, "127.0.0.1")
    assert c.get("/v1/databases/gz/books/A1").json()["sections"][0]["title"] == "卷一!選舉"
    assert "鄭成功" in c.get("/v1/databases/gz/books/A1/pages/3").json()["text"]


def test_engine_down_degrades_to_catalog_only(cfg, tmp_path):
    # a Manticore-backed source whose engine is not running: page group reports an error,
    # book/section groups still answer from the SQLite catalog
    from conftest import _free_port
    src = make_source(tmp_path, "mt", engine={"type": "manticore", "port": _free_port()})
    b = client(cfg, Registry([src]), "127.0.0.1").get("/v1/search", params={"q": "選舉"}).json()
    assert b["groups"]["page"]["error"] == "engine_unavailable"
    assert b["groups"]["section"]["total"] == 2 and "error" not in b["groups"]["section"]


def test_demo_example_is_searchable(tmp_path):
    from pathlib import Path
    from fulltext_search.models import SearchRequest, SourceInfo
    from fulltext_search.query import parse
    from fulltext_search.sources.jsonl import JsonlSource
    demo = Path(__file__).resolve().parents[1] / "examples" / "demo.jsonl"
    s = JsonlSource(SourceInfo("demo", {"en": "Demo"}, {}), tmp_path / "demo.sqlite", demo)
    s.build(progress=lambda *_: None)
    g = s.search(SearchRequest(query=parse("學而時習之"), scopes=("page",)))["page"]
    assert g.total == 1 and "<mark>學而時習之</mark>" in g.hits[0].snippet


def test_index_page(cfg, registry):
    b = client(cfg, registry).get("/").json()
    assert b["databases"] == ["gz"] and b["interactive_docs"] == "/docs"


def test_section_lookup(cfg, registry):
    c = client(cfg, registry, "127.0.0.1")
    secs = c.get("/v1/databases/gz/books/A1").json()["sections"]
    first, second = (str(s["id"]) for s in secs)
    r = c.get(f"/v1/databases/gz/sections/{first}")
    assert r.status_code == 200 and "RateLimit-Remaining" in r.headers
    d = r.json()
    assert d["id"] == first and d["title"] == "卷一!選舉" and d["book"]["title"] == "江南通志"
    assert (d["page_count"], d["first_local_page"], d["last_local_page"]) == (2, 1, 2)
    assert d["prev"] is None and d["next"]["id"] == second
    assert c.get(f"/v1/databases/gz/sections/{second}").json()["prev"]["id"] == first


def test_section_pages(cfg, registry):
    c = client(cfg, registry, "127.0.0.1")
    sid = str(c.get("/v1/databases/gz/books/A1").json()["sections"][0]["id"])
    one = c.get(f"/v1/databases/gz/sections/{sid}/pages?limit=1").json()
    assert one["page_count"] == 2 and [p["local_page"] for p in one["pages"]] == [1]
    rest = c.get(f"/v1/databases/gz/sections/{sid}/pages?offset=1").json()["pages"]
    assert len(rest) == 1 and "水利" in rest[0]["text"]
    assert c.get(f"/v1/databases/gz/sections/{sid}/pages?offset=5").json()["pages"] == []


def test_section_errors(cfg, registry):
    c = client(cfg, registry, "127.0.0.1")
    assert c.get("/v1/databases/gz/sections/999999").status_code == 404
    assert c.get("/v1/databases/gz/sections/99999999999999999999").status_code == 404   # beyond 2**63
    assert c.get("/v1/databases/gz/sections/abc").status_code == 422
    assert c.get("/v1/databases/gz/sections/1/pages?limit=51").status_code == 422
    assert c.get("/v1/databases/nope/sections/1").status_code == 404
