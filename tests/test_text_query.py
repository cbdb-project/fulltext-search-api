import pytest

from fulltext_search.query import QueryError, parse
from fulltext_search.text import index_text, make_snippet


def test_whitespace_and_placeholders_do_not_break_phrase():
    assert index_text("舉 人") == index_text("舉人") == index_text("舉　人") == index_text("舉∈人") == "舉 人"


def test_punctuation_breaks_phrase():
    assert index_text("舉，人") == "舉 zbrk 人"


def test_ascii_runs_are_words():
    assert index_text("Qing2 period") == "qing2 period"


def test_parse_and_fts():
    q = parse('舉人 "知 縣" -水利')
    assert q.fts() == '("舉 人" AND "知 縣") NOT ("水 利")'
    assert parse("+舉人").required == [["舉", "人"]]


def test_single_char_flag():
    assert parse("之").has_single_char_term and not parse("之乎").has_single_char_term


@pytest.mark.parametrize("bad", ["", "   ", "-水利", "x" * 500])
def test_bad_queries(bad):
    with pytest.raises(QueryError):
        parse(bad)


def test_snippet_matches_across_layout_spaces():
    s = make_snippet("修　築隄岸。舉　人二十", ["舉人"], 4)
    assert "<mark>舉　人</mark>" in s


def test_manticore_expression():
    assert parse('舉人 "知 縣" -水利').manticore() == '"舉 人" "知 縣" -"水 利"'


def test_export_tsv_and_manticore_config(tmp_path):
    import io
    from conftest import make_source
    s = make_source(tmp_path, engine={"type": "manticore"})
    buf = io.StringIO()
    assert s.export_tsv(buf) == 5
    first = buf.getvalue().splitlines()[0].split("\t")
    assert first[0] == "1" and first[1].startswith("乾 隆 元 年 舉 人") and first[2:] == ["1", "1", "1737"]
    conf = s.manticore_config(data_dir="/d", tsv_command="cat x")
    assert "table gz_pages" in conf and "path          = /d/gz_pages" in conf and "ngram_len     = 1" in conf
    assert "pages" not in s.stats()          # no page table in the catalog: Manticore holds the text


def test_placeholder_strings_are_dropped_from_book_meta():
    from fulltext_search.sources.base import IndexedSource, clean_value
    assert clean_value(" NULL ") is None and clean_value("") is None and clean_value("金華") == "金華"
    row = {"author": "NULL", "period": "清", "year": None, "total_page": 10,
           "extra": '{"level1": "金華地區", "level2": "NULL", "edition": "none"}'}
    assert IndexedSource._book_meta(row) == {"period": "清", "total_page": 10, "level1": "金華地區"}


def test_section_span_clamps_to_the_book():
    from fulltext_search.sources.base import IndexedSource
    book = {"min_page": 1001, "total_page": 4}                               # pages 1001..1004
    span = lambda a, b: IndexedSource._section_span({"start_page": a, "end_page": b}, book)
    assert span(1002, 1003) == (1002, 1003)
    assert span(999, 1002) == (1001, 1002)        # starts before the book
    assert span(1004, 1003) is None               # reversed range
    assert span(5000, 5001) is None               # outside the book
    assert span(None, 1003) is None
    assert IndexedSource._section_span({"start_page": 1, "end_page": 2}, None) is None
