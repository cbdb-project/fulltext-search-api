# Adding a database (source) / 新增資料庫

**English** · [繁體中文](#繁體中文)

A *source* is any object with `info: SourceInfo` and `search(SearchRequest) -> dict[scope, Group]`,
plus `get_book`, `get_page` and `stats` (return `None` / `{}` when unsupported). Three ways to add one:

1. **Local index, simple data** — use `type = "jsonl"` (`sources/jsonl.py`): one JSON object per book.
   It is also the smallest working example of an `IndexedSource`.
2. **Local index, your own upstream** — subclass `IndexedSource` and implement `iter_books`,
   `iter_sections`, `iter_pages(after_id)` (yield chunks; keyset-paginate; keep it read-only),
   `fetch_page_texts(ids)` for snippets, `fetch_page(book_id, page_no)` for page lookup, and optionally
   `book_page_offsets()` (first page number of each book, saves the Manticore build a pass).
   Searching, paging, filters, totals and timeouts are inherited, on either page engine
   (`[sources.engine] type = "fts5"` or `"manticore"`; see docs/BENCHMARK.md for which to pick).
   See `sources/gazetteers.py`.
3. **Remote API with a different shape** — implement `search()` yourself: translate `SearchRequest`
   (parsed query, scopes, limit/offset, filters) into the remote call, and map the response to
   `Hit`/`Group`. Honour `req.timeout_ms`; raise `SearchTimeout` on timeout. Remote scopes you
   cannot serve are simply omitted from the result and from `SourceInfo.scopes`.

Register it in `config.toml`:

```toml
[[sources]]
type = "mypackage.mymodule:MySource"   # or "jsonl" / "gazetteers"
name = "mydb"                           # the database name users see in `db=` and in search results
```

A third-party class is constructed as `MySource(spec_dict)`. Fill `SourceInfo.title/description` in
English and 繁體中文, and `aliases`, so that the database itself is found by name (`scope=database`).
Database names are chosen per source; the first one is `gazetteers`.

Rate limiting needs nothing from the source; if a source is much more expensive than others, give it
its own cost by adjusting `limits.COSTS` / `cost_of`.

---

## 繁體中文

*source* 是任何具備 `info: SourceInfo` 與 `search(SearchRequest) -> dict[scope, Group]` 的物件，
另有 `get_book`、`get_page`、`stats`（不支援時回傳 `None` / `{}`）。三種接入方式：

1. **本地索引、簡單資料**：用 `type = "jsonl"`（`sources/jsonl.py`），每本書一行 JSON，也是最小的 `IndexedSource` 範例。
2. **本地索引、自有上游**：繼承 `IndexedSource`，實作 `iter_books`、`iter_sections`、`iter_pages(after_id)`
   （分批 yield，用主鍵翻頁，保持唯讀）、取摘要用的 `fetch_page_texts(ids)`、取單頁用的 `fetch_page(book_id, page_no)`，
   以及可選的 `book_page_offsets()`（每本書的起始頁碼，可讓 Manticore 建索引少讀一遍）。檢索、翻頁、篩選、總數、逾時都已內建，
   兩種全文引擎都適用（`[sources.engine] type = "fts5"` 或 `"manticore"`，如何選擇見 docs/BENCHMARK.md）。
   範例見 `sources/gazetteers.py`。
3. **形態不同的遠端 API**：自行實作 `search()`：把 `SearchRequest`（已解析的查詢、scope、limit/offset、篩選）轉成遠端呼叫，
   再把回應轉成 `Hit`/`Group`；遵守 `req.timeout_ms`，逾時拋 `SearchTimeout`；遠端不支援的 scope 直接省略，並從
   `SourceInfo.scopes` 中去掉。

在 `config.toml` 登記：`type = "套件.模組:類別"`（或 `jsonl` / `gazetteers`）、`name = "資料庫名"`。第三方類別以
`MySource(spec_dict)` 建構。請以英文與繁體中文填寫 `SourceInfo.title/description` 與 `aliases`，這樣資料庫本身也能被
`scope=database` 搜到。限流不需要來源配合；若某來源特別昂貴，調整 `limits.COSTS` / `cost_of` 即可。
