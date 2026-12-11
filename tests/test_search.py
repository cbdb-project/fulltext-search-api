"""Search behaviour — identical on both page engines (see conftest)."""
from fulltext_search.models import SearchRequest
from fulltext_search.query import parse


def run(source, q, **kw):
    kw.setdefault("scopes", ("book", "section", "page"))
    return source.search(SearchRequest(query=parse(q), **kw))


def test_book_title_and_author(source):
    assert [h.id for h in run(source, "江南")["book"].hits] == ["A1"]
    assert [h.id for h in run(source, "宋如林")["book"].hits] == ["B2"]


def test_section_search_with_hierarchy_marker(source):
    hits = run(source, "選舉")["section"].hits
    assert {h.title for h in hits} == {"卷一!選舉", "選舉志"}


def test_fulltext_phrase_across_layout_chars(source):
    g = run(source, "舉人")["page"]
    assert {h.id for h in g.hits} == {"A1:1", "A1:2", "B2:1"}   # plain, 舉∈人, and 舉 人 split by spaces
    assert g.total == 3


def test_punctuation_breaks_phrase(source):
    assert run(source, "隄岸舉人")["page"].total == 0           # 。 between them


def test_exclusion_is_phrase_based(source):
    assert {h.id for h in run(source, "舉人 -知縣")["page"].hits} == {"A1:2"}


def test_and(source):
    assert {h.id for h in run(source, "舉人 知縣")["page"].hits} == {"A1:1", "B2:1"}


def test_local_page_section_and_snippet(source):
    h = run(source, "鄭成功")["page"].hits[0]
    assert h.meta["local_page"] == 3 and h.meta["section"] == "卷二!兵事"
    assert "<mark>鄭成功</mark>" in h.snippet


def test_filters_and_paging(source):
    assert run(source, "舉人", filters={"period": "清", "year_to": 1800})["page"].total == 2
    assert run(source, "舉人", filters={"book": "B2"})["page"].total == 1
    assert run(source, "舉人", filters={"period": "明"})["page"].total == 0
    g = run(source, "舉人", limit=1, offset=1, sort="order")["page"]
    assert g.total == 3 and [x.id for x in g.hits] == ["A1:2"]


def test_relevance_sort_returns_all(source):
    g = run(source, "舉人", sort="relevance")["page"]
    assert len(g.hits) == 3 and all(h.score > 0 for h in g.hits)


def test_get_page(source):
    assert "鄭成功" in source.get_page("A1", 3)["text"]


def test_total_cap_reports_gte_on_fts5(fts5_source):
    g = run(fts5_source, "舉人", count_cap=2)["page"]
    assert (g.total, g.total_relation) == (2, "gte")
