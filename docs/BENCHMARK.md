# Choosing a page-text engine: SQLite FTS5 vs Manticore Search

**English** · [繁體中文](#繁體中文)

Measured 2026-12-11 on the production host of the first database (`gazetteers`). Raw logs, JSON
results and the benchmark script are in [`benchmark-2026-12-11/`](benchmark-2026-12-11/).

## Setup

| | |
|---|---|
| Host | AWS t3.medium: 2 vCPU (burstable), 3.8 GB RAM, no swap, EBS gp volume. Shared with the corpus's own MySQL (≈500 MB) and Java app server (≈350 MB): **≈2.4 GB left for the page cache** |
| Corpus | 2,880,919 pages, 3.5 GB of mostly Classical Chinese text (6,892 books, 407,384 sections) |
| Tokenisation | one CJK character per token, positions kept; identical rules on both engines |
| Engines | SQLite 3.45.1 FTS5 (Python 3.12 `sqlite3`), Manticore Search 32.1.3 plain table |
| Fairness | same host, same disk, same data, same queries; **one thread per query** on both (`max_threads_per_query = 1`); both engines' counts agree exactly (v2 run) |
| Cold | the OS page cache is dropped (`echo 3 > /proc/sys/vm/drop_caches`) before every measurement. On this host the index (3–3.6 GB) does not fit in the cache, so cold is the normal case for all but the most frequent queries |
| Warm | median of 3 repeats right after |

## Results

**One typical API search** = capped count + top 25 by BM25 relevance:

| Query (hits) | FTS5 cold | FTS5 warm | Manticore cold | Manticore warm |
|---|---|---|---|---|
| 李安仁 (231) | 3.9 s | 0.22 s | 0.20 s | 0.20 s |
| 鄭成功 (1,281) | 4.0 s | 0.20 s | 0.23 s | 0.14 s |
| 水利 (39 k) | 5.1 s | 0.18 s | 0.17 s | 0.16 s |
| 江南通志 (5.7 k) | 8.8 s | 0.44 s | 0.45 s | 0.46 s |
| 乾隆元年 (20 k) | 9.1 s | 0.32 s | 0.35 s | 0.35 s |
| 天下 (209 k) | 7.1 s | 0.53 s | 0.43 s | 0.43 s |
| 舉人 (207 k) | 8.8 s | 0.55 s | 0.58 s | 0.59 s |
| 之 (2.18 M) | 9.7 s | 2.2 s | 0.25 s | 0.25 s |
| 不 (1.80 M) | 8.7 s | 1.8 s | 0.22 s | 0.22 s |
| 舉人 知縣 (75 k) | 11.4 s | 0.77 s | 1.15 s | 1.15 s |
| 舉人 -知縣 (132 k) | 11.2 s | 0.87 s | 1.27 s | 1.24 s |

(Manticore columns: v2 run, see below. FTS5 counts are capped at 10,000 here; Manticore counts are exact.)

Where FTS5 wins: **first 25 hits in corpus order, warm** — it can stop early (≤ 13 ms vs 50–720 ms),
and a capped count on very frequent terms (≤ 12 ms warm).

**Concurrency** (each client loops over the queries above doing one typical search; 30 s per level;
started from a cold cache):

| Clients | FTS5 searches/s | FTS5 p95 | Manticore searches/s | Manticore p95 |
|---|---|---|---|---|
| 1 | 0.3 | 4.9 s | 2.2 | 1.2 s |
| 2 | 1.3 | 5.4 s | 2.9 | 1.9 s |
| 4 | 1.3 | 9.3 s | 2.7 | 3.7 s |

Throughput saturates at 2 concurrent searches on 2 vCPUs; more concurrency only adds latency. This is
why the default limits allow 2 full-text searches in flight ([RATE_LIMITING.md](RATE_LIMITING.md)).

**Impact on the co-located service** while under search load: its MySQL point queries went from 1.6 ms
(idle median) to ≤ 3.4 ms median, ≤ 19 ms max; its Apache static page stayed ≤ 2 ms median.
Its own slow MyISAM full-text search competing for the page cache was **not** measured.

**Building** (both at `nice 10`, `ionice` best-effort 7):

| | time | index size | notes |
|---|---|---|---|
| FTS5 | 35 min (24 min insert + 10 min `optimize`) | 2.8 GB | slowed from 2,800 to 1,950 pages/s as CPU credits ran down |
| Manticore, its own tokeniser (v1) | 15 min | 3.6 GB | |
| Manticore, pre-tokenised by this project (v2, shipped) | 23 min | 3.6 GB | bottleneck: Python tokenising in `export-tsv` (~2,100 pages/s) |

Memory: `searchd` 160–180 MB idle, ~500 MB under the 4-client load.

### v1 vs v2

v1 used Manticore's own CJK settings (as an earlier deployment did). The shipped design (v2) feeds
Manticore the token stream produced by `text.index_text()`, the same one FTS5 indexes, so both engines
answer every query identically — v2 counts match FTS5 exactly on all 11 queries (v1 differed by < 0.02%
because of punctuation rules). v2 query latency equals v1 within noise; the cost is +8 min of build time.

## Why the difference

With one character per token, even a rare phrase like 李安仁 must read the complete posting lists of
three *common* characters. FTS5 stores postings in SQLite B-tree pages; a cold read is thousands of
small random reads. Manticore stores compact, sequential doclists/hitlists and keeps its dictionary
in its own memory (part of the 160–180 MB), so a cold query costs about the same as a warm one.
Relevance ranking must score every match on both; Manticore does that ~15× faster for 2 M matches.

## Guidance for other projects

* Corpus fits comfortably in RAM, or tens of thousands of pages, or a single user: **FTS5** — no extra
  service, one file, fast when warm.
* Corpus larger than the free page cache, several users, relevance ranking on frequent terms, or a small
  shared host: **Manticore**.
* Expect FTS5 cold latency to grow with posting-list size, i.e. with the corpus; the gazetteers corpus is
  expected to more than double, which takes it further from fitting in the page cache. (Projection, not
  measured.)
* Not tried here: FTS5 tuning (larger `pgsz`, SQLite page size), Manticore multi-threaded queries,
  other engines (Tantivy, Meilisearch, Elasticsearch — the latter ruled out by memory on 4 GB).

---

## 繁體中文

### 設定

2026-12-11 在第一個資料庫（`gazetteers`）的生產主機上實測：AWS t3.medium（2 vCPU 可突發、3.8 GB 記憶體、無 swap），
與文本庫自身的 MySQL 和 Java 服務共用，**頁快取只剩約 2.4 GB**。文本庫 2,880,919 頁、3.5 GB（6,892 本書、407,384 個章節）。
兩邊用同一台機器、同一顆磁碟、同一份資料、同一批查詢，每個查詢都限單執行緒；分詞規則相同（v2 的計數完全一致）。
冷快取＝每次量測前清空作業系統頁快取（這台機器上索引放不進快取，冷才是常態）；熱快取＝隨後重複 3 次取中位數。

### 結果

* **一次典型檢索**（封頂計數＋按 BM25 取前 25 筆）：FTS5 冷快取 3.9–11.4 秒、熱快取 0.18–2.2 秒；
  Manticore 冷熱都在 0.14–1.27 秒。細表見上方英文。
* FTS5 唯一較快的情況：熱快取下按文本庫順序取前 25 筆（可提前結束，≤ 13 毫秒），以及高頻字的封頂計數。
* **並發**：Manticore 每秒 2.2–2.9 次、p95 1.2–3.7 秒；FTS5 每秒 0.3–1.3 次、p95 4.9–9.3 秒。
  2 個並發時吞吐即飽和，所以預設限流只允許同時 2 個全文檢索。
* **對同機服務的影響**：其 MySQL 單點查詢中位數由 1.6 毫秒升到最多 3.4 毫秒，Apache 不受影響；
  其自身 MyISAM 全文檢索與本服務搶頁快取的情況**未測**。
* **建索引**：FTS5 35 分鐘（2.8 GB）；Manticore 自帶分詞 15 分鐘、本專案預先分詞（v2，正式採用）23 分鐘（皆 3.6 GB）。
  `searchd` 閒置 160–180 MB，4 個並發壓測時約 500 MB。

### v1 與 v2

v1 使用 Manticore 自己的中日韓設定；正式採用的 v2 把 `text.index_text()` 產生的詞元（與 FTS5 相同）送進 Manticore，
兩種引擎對每個查詢的結果完全一致（v2 的 11 個查詢計數與 FTS5 完全相同；v1 因標點規則差異小於 0.02%）。
v2 查詢延遲與 v1 相同，代價是建索引多 8 分鐘。

### 原因

一字一詞時，即使查「李安仁」這樣的罕見詞，也要讀出三個**常用字**的完整倒排表。FTS5 把倒排表存在 SQLite 的 B 樹小頁裡，
冷讀時是大量小塊隨機讀取；Manticore 的倒排表緊湊且循序，詞典常駐在自身記憶體中，冷熱差距很小。
按相關度排序兩邊都要對全部命中評分，200 萬命中時 Manticore 快約 15 倍。

### 給其他專案的建議

* 文本庫能輕鬆放進記憶體、只有數萬頁、或只有單一使用者：用 **FTS5**（不需額外服務、單一檔案、熱快取時很快）。
* 文本庫大於可用頁快取、多人使用、需要對高頻詞做相關度排序、或主機小且與他人共用：用 **Manticore**。
* FTS5 的冷快取延遲會隨倒排表（即文本庫）增長；`gazetteers` 預計會增加一倍以上（推估，未實測）。
* 本次未嘗試：FTS5 調參（較大的 `pgsz`、SQLite 頁大小）、Manticore 多執行緒查詢、其他引擎（Tantivy、Meilisearch、
  Elasticsearch——後者在 4 GB 記憶體下已因記憶體被排除）。
