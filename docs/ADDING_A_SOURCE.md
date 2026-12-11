# Adding a database (source) / 新增資料庫

**English** · [繁體中文](#繁體中文)

A *source* is any object with `info: SourceInfo` and `search(SearchRequest) -> dict[scope, Group]`,
plus `get_book`, `get_page` and `stats` (return `None` / `{}` when unsupported). Four ways to add one:

0. **A store (recommended)** — `type = "store"` (`store.py`): the database is one SQLite file in a fixed
   format (books, sections, pages). Fill it with `fulltext-search import <reader>` from any source below that
   implements the loaders, verify it with `fulltext-search compare`, and from then on serve it without
   touching the original. The running service then depends on nothing outside its own files.
1. **Local index, simple data** — use `type = "jsonl"` (`sources/jsonl.py`): one JSON object per book.
   It is also the smallest working example of an `IndexedSource`.
2. **Local index, your own upstream** — subclass `IndexedSource` and implement `iter_books`,
   `iter_sections`, `iter_pages(after_id)` (yield chunks; keyset-paginate; keep it read-only),
   `fetch_page_texts(ids)` for snippets, `fetch_page(book_id, page_no)` for page lookup, and optionally
   `book_page_offsets()` (first page number of each book, saves the Manticore build a pass).
   Searching, paging, filters, totals and timeouts are inherited, on either page engine
   (`[sources.engine] type = "fts5"` or `"manticore"`; see docs/BENCHMARK.md for which to pick).
   See `sources/gazetteers.py` (an upstream MySQL reader; `books_where` selects a subset of books).
   Such a reader is best used only to `import` into a store.
3. **Remote API with a different shape** — implement `search()` yourself: translate `SearchRequest`
   (parsed query, scopes, limit/offset, filters) into the remote call, and map the response to
   `Hit`/`Group`. Honour `req.timeout_ms`; raise `SearchTimeout` on timeout. Remote scopes you
   cannot serve are simply omitted from the result and from `SourceInfo.scopes`.

Register it in `config.toml`:

```toml
[[sources]]
type = "mypackage.mymodule:MySource"   # or "store" / "jsonl" / "gazetteers"
name = "mydb"                           # the database name users see in `db=` and in search results
```

A third-party class is constructed as `MySource(spec_dict)`. Fill `SourceInfo.title/description` in
English and 繁體中文, and `aliases`, so that the database itself is found by name (`scope=database`).
Database names are chosen per source; the first one is `gazetteers`. If the texts carry conditions
(attribution, non-commercial use, share-alike…), set `license`, `attribution` and `homepage`: they are
returned in `/v1/databases` and with every page served.

Rate limiting needs nothing from the source; if a source is much more expensive than others, give it
its own cost by adjusting `limits.COSTS` / `cost_of`.

---

## 繁體中文

*source* 是任何具備 `info: SourceInfo` 與 `search(SearchRequest) -> dict[scope, Group]` 的物件，
另有 `get_book`、`get_page`、`stats`（不支援時回傳 `None` / `{}`）。四種接入方式：

0. **存儲（建議）**：`type = "store"`（`store.py`），資料庫是一個固定格式的 SQLite 檔（書目、章節、頁面）。用
   `fulltext-search import <讀取器>` 從下列任一實作了載入方法的來源寫入，用 `fulltext-search compare` 核對，之後就不再碰原始資料，
   運行中的服務只依賴自己的檔案。

1. **本地索引、簡單資料**：用 `type = "jsonl"`（`sources/jsonl.py`），每本書一行 JSON，也是最小的 `IndexedSource` 範例。
2. **本地索引、自有上游**：繼承 `IndexedSource`，實作 `iter_books`、`iter_sections`、`iter_pages(after_id)`
   （分批 yield，用主鍵翻頁，保持唯讀）、取摘要用的 `fetch_page_texts(ids)`、取單頁用的 `fetch_page(book_id, page_no)`，
   以及可選的 `book_page_offsets()`（每本書的起始頁碼，可讓 Manticore 建索引少讀一遍）。檢索、翻頁、篩選、總數、逾時都已內建，
   兩種全文引擎都適用（`[sources.engine] type = "fts5"` 或 `"manticore"`，如何選擇見 docs/BENCHMARK.md）。
   範例見 `sources/gazetteers.py`（上游 MySQL 讀取器，`books_where` 可只選部分書），這類讀取器最好只用來 `import` 進存儲。
3. **形態不同的遠端 API**：自行實作 `search()`：把 `SearchRequest`（已解析的查詢、scope、limit/offset、篩選）轉成遠端呼叫，
   再把回應轉成 `Hit`/`Group`；遵守 `req.timeout_ms`，逾時拋 `SearchTimeout`；遠端不支援的 scope 直接省略，並從
   `SourceInfo.scopes` 中去掉。

在 `config.toml` 登記：`type = "套件.模組:類別"`（或 `jsonl` / `gazetteers`）、`name = "資料庫名"`。第三方類別以
`MySource(spec_dict)` 建構。請以英文與繁體中文填寫 `SourceInfo.title/description` 與 `aliases`，這樣資料庫本身也能被
`scope=database` 搜到。文字附有授權條件（署名、非商業、相同方式共享等）時，填 `license`、`attribution`、`homepage`，
它們會出現在 `/v1/databases` 與每一頁的回應中。限流不需要來源配合；若某來源特別昂貴，調整 `limits.COSTS` / `cost_of` 即可。
