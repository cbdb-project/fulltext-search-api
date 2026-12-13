# Full-text Search API

**English** · [繁體中文](#繁體中文)

One read-only search API over many **digital-book and text databases**. A single request can search
**database names, book titles, section (table-of-contents) names and full page text**, in one database
or several at once. The API follows the conventions of open search APIs such as Wikisource / MediaWiki
(typed results, highlighted snippets, honest totals) with a small REST surface.

It is maintained by the China Biographical Database project (CBDB) both as a service and as a
**reference implementation** for other projects that need full-text search over large, mostly-CJK
corpora on modest hardware. The design choices — and the measurements behind them — are documented.

> Status: v0.1. No authentication yet; anonymous callers are protected by layered
> [rate limiting](docs/RATE_LIMITING.md), and tokens can be added later in one place.

## Highlights

* **Self-contained.** Every database lives in the service's own *store*: one SQLite file holding
  its books, sections and page text. The running service depends on no other system.
  Search indexes are derived from the stores and can be rebuilt from them at any time.
* **Databases are plug-ins.** Stores, a JSONL file, or your own adapter — including remote APIs with a
  completely different shape — plug in through one interface
  ([docs/ADDING_A_SOURCE.md](docs/ADDING_A_SOURCE.md)). `examples/demo.jsonl` is a tiny one.
* **Licences travel with the text.** A database can declare `license` and `attribution`; both are
  returned in `/v1/databases` and with every page the API serves.
* **Two page-text engines, same query semantics.**
  `manticore` (Manticore Search) for large corpora; `fts5` (SQLite) for small ones, development and
  tests — no extra service. Both index the same normalised token stream, so a query means the same
  thing on either; the test suite runs on both.
* **Measured, not guessed.** On a 2-vCPU / 4 GB host with 2.9 M pages, Manticore answers typical searches
  in 0.1–1.3 s whether the cache is warm or cold; SQLite FTS5 takes 4–11 s when cold.
  Method, numbers and scripts: [docs/BENCHMARK.md](docs/BENCHMARK.md).
* **CJK-aware.** One character per token with positions, so phrase search works without word
  segmentation; OCR layout spaces and placeholders (`○`, `∈`) do not break a phrase, punctuation does.
* **Safe to run next to someone else's service**: per-client and global limits, a separate lane for
  full-text searches, query timeouts, and graceful degradation (if the engine is down, title and
  section search still answer).

## Quick start (local, no database needed)

```bash
pip install -e ".[dev]"
cat > config/config.toml <<'EOF'
[[sources]]
type  = "jsonl"
name  = "demo"
title = { en = "Demo library", zh-Hant = "示範文庫" }
data  = "examples/demo.jsonl"
index = "data/demo.sqlite"
EOF
fulltext-search index demo
fulltext-search serve --port 8080
curl 'http://127.0.0.1:8080/v1/search?q=學而時習之'
pytest            # Manticore cases run too when MANTICORE_BIN points at searchd/indexer
```

Production setup (importing data into stores, Manticore, systemd, reverse proxy):
[docs/DEPLOYMENT.md](docs/DEPLOYMENT.md).

## API

| Endpoint | Purpose |
|---|---|
| `GET /v1/search` | search (below) |
| `GET /v1/databases`, `/v1/databases/{db}` | list / describe databases: description, licence and attribution, index and store stats |
| `GET /v1/databases/{db}/books/{id}` | a book and its table of contents |
| `GET /v1/databases/{db}/books/{id}/pages/{page_no}` | one page's text (with the database's licence and attribution, if any) |
| `GET /v1/databases/{db}/sections/{id}` | one section (table-of-contents entry): its book, the pages it covers, previous/next section |
| `GET /v1/databases/{db}/sections/{id}/pages` | the section's page text in order; `offset`, `limit` (≤ 50, default 20) |
| `GET /v1/limits` | public rate-limit policy and your remaining budget |
| `GET /healthz` | liveness |

`/v1/search` parameters

| Param | Meaning |
|---|---|
| `q` | query: words are ANDed, `"exact phrase"`, `-exclude` |
| `db` | comma-separated database names (default: all; aliases accepted) |
| `scope` | comma-separated `database,book,section,page` (default: all four) |
| `limit` / `offset` | per scope; `limit ≤ 50`, `offset+limit ≤ 200` for anonymous callers |
| `sort` | `relevance` (default, BM25) or `order` (corpus order) |
| `period`, `year_from`, `year_to`, `book` | filters |
| `snippets` | `true` (default): highlighted `<mark>` excerpt for page hits |
| `exact_total` | `fts5` engine only: count beyond the cheap cap (costs more) |

```bash
curl 'http://127.0.0.1:8080/v1/search?q=舉人%20-知縣&scope=page&db=gazetteers&limit=1'
```

Real output from the `gazetteers` database (2.9 M pages, Manticore engine, 2-vCPU host; snippet shortened):

```jsonc
{
  "took_ms": 691, "databases": ["gazetteers"],
  "query": {"q": "舉人 -知縣", "scope": ["page"], "limit": 1, "offset": 0, "sort": "relevance"},
  "groups": {
    "page": {
      "total": 132390, "total_relation": "eq",
      "hits": [{
        "db": "gazetteers", "type": "page", "id": "0688:330962", "title": "蘭谿縣志 · p.854",
        "score": 1505.0,
        "snippet": "…洪武定鄕會兩試爲取士之法以登鄕試榜爲<mark>舉人</mark>登】   【會試榜爲進士…",
        "meta": {"book_id": "0688", "book_title": "蘭谿縣志", "page_no": 330962, "local_page": 854,
                 "section": "科第表 / 選舉", "period": "清", "year": null}
      }]
    }
  }
}
```

* Results are grouped by `type`; each group paginates on its own.
* With several databases, hits are merged by reciprocal-rank fusion (scores from different engines are
  not comparable); `total` is the sum.
* `total_relation: "gte"` means "at least" (capped count on `fts5`, or a search stopped by the timeout).
* `page_no` is the database's own page number; `local_page` is 1-based inside the book.
* A section `id` (in `sections[]` and in section hits) is stable and addresses
  `/v1/databases/{db}/sections/{id}`. Ids are strings in responses: some exceed 2^53, beyond exact
  JavaScript numbers. `page_count` counts only the pages of the range that lie inside the book; legacy
  ranges that are empty, reversed or outside the book give `page_count: 0`.
* A group that could not be answered carries `"error"`; other groups are still returned.
* Errors are `{"error": {"code", "message"}}`; rate-limit responses carry `Retry-After` and `RateLimit-*`.

## Layout

```
src/fulltext_search/  app.py (HTTP) · service.py (multi-database merge) · limits.py (rate limiting)
                      query.py / text.py (syntax, tokenisation) · store.py (the service's own data)
                      sources/ (databases, upstream readers, engines)
config/               config.example.toml
docs/                 BENCHMARK.md · DEPLOYMENT.md · RATE_LIMITING.md · ADDING_A_SOURCE.md
examples/             demo.jsonl
tests/
```

License: MIT.

---

## 繁體中文

一個唯讀的檢索 API，同時涵蓋多個**電子書籍與文本資料庫**。一次請求即可檢索**資料庫名稱、書名、章節（目錄）
名稱與逐頁全文**，範圍可以是單一資料庫或同時多個。介面遵循 Wikisource / MediaWiki 等開放檢索 API 的慣例
（分類型結果、高亮摘要、如實的總數），REST 介面精簡。

本專案由中國歷代人物傳記資料庫（CBDB）維護，既是一個服務，也是給其他需要全文檢索的專案參考的**範例實作**，
特別針對以中日韓文字為主、規模大而硬體有限的文本庫。設計取捨與背後的實測數據都有文件。

> 狀態：v0.1。尚未提供驗證；匿名呼叫者由分層[限流](docs/RATE_LIMITING.md)保護，日後加入 token 只需改一處。

### 特點

* **自給自足**。每個資料庫都放在服務自己的「存儲」裡：一個 SQLite 檔，含書目、章節與逐頁全文。
  運行中的服務不依賴任何其他系統；檢索索引由存儲衍生，隨時可以重建。
* **資料庫以外掛接入**。存儲、JSONL 檔或自寫的轉接器（包括形態完全不同的遠端 API）都經同一介面接入
  （[docs/ADDING_A_SOURCE.md](docs/ADDING_A_SOURCE.md)），`examples/demo.jsonl` 是最小範例。
* **授權隨文字一起提供**。資料庫可宣告 `license` 與 `attribution`，兩者會出現在 `/v1/databases` 以及 API 回傳的每一頁中。
* **兩種全文引擎，查詢語義相同**。`manticore`（Manticore Search）適合大文本庫；`fts5`（SQLite）不需額外服務，
  適合小文本庫、開發與測試。兩者索引同一套正規化後的詞元，同一查詢在兩邊意義相同；測試在兩種引擎上都會跑。
* **以實測為據**。在 2 vCPU / 4 GB、290 萬頁的主機上，Manticore 不論快取冷熱，常見檢索都在 0.1–1.3 秒；
  SQLite FTS5 冷快取時要 4–11 秒。方法、數據與腳本見 [docs/BENCHMARK.md](docs/BENCHMARK.md)。
* **針對中日韓文字**。一字一詞並記錄位置，不需分詞即可做短語檢索；OCR 版面空格與佔位符（`○`、`∈`）不打斷短語，標點會。
* **可與他人的服務共用主機**：單一檢索者與全域限流、全文檢索獨立通道、查詢逾時；引擎停止時書名與章節檢索照常回應。

### 快速開始

不需任何資料庫即可在本機試用：見上方英文的指令（以 `examples/demo.jsonl` 建索引後啟動）。
正式部署（把資料匯入存儲、Manticore、systemd、反向代理）見 [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md)。

### 介面重點

* `q`：多個詞為 AND；`"精確短語"`；`-排除`。
* `scope`：`database`（資料庫名）、`book`（書名/作者）、`section`（章節名）、`page`（全文），預設全選。
* `sort`：`relevance`（預設，BM25）或 `order`（文本庫原始順序）。篩選：`period`、`year_from`、`year_to`、`book`。
* 結果按類型分組，各組獨立分頁；多資料庫時以倒數排名融合（RRF）合併，`total` 為各庫之和。
* `total_relation: "gte"` 表示「至少」（`fts5` 的封頂計數，或因逾時提前停止）。
* `page_no` 為資料庫自身的頁碼，`local_page` 為書內第幾頁（從 1 起）。
* 章節 `id`（`sections[]` 與章節命中裡的 `id`）是穩定的，可用 `/v1/databases/{db}/sections/{id}` 取該章節
  （所屬書目、涵蓋的頁、上一節／下一節），`/v1/databases/{db}/sections/{id}/pages?offset=&limit=` 依序取其逐頁全文（每次 ≤ 50 頁）。
  回應中的 id 一律是字串（部分超過 2^53，JavaScript 數字無法精確表示）。`page_count` 只計範圍內確實屬於本書的頁；
  範圍為空、顛倒或落在書外的舊資料，`page_count` 為 0。
* 某一組無法回答時帶 `"error"`，其他組照常回傳；限流回應帶 `Retry-After` 與 `RateLimit-*` 標頭。

授權：MIT。
