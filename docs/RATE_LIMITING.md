# Rate limiting / 限流方案

**English** · [繁體中文](#繁體中文)

No token is required at this stage: anyone can call the API, and development from `localhost` is
relaxed. The scheme protects (1) the service against one heavy user and (2) the whole service
against the sum of many users. Implementation: `src/fulltext_search/limits.py`; defaults:
`config/config.example.toml`; tests: `tests/test_limits.py`.

## Who is "one searcher"?

The client IP. `X-Forwarded-For` is trusted **only** when the TCP peer is in `trusted_proxies`
(your reverse proxy), so it cannot be spoofed by callers. IPv4 `/24` and IPv6 `/56` blocks are also
tracked, so rotating addresses inside one network does not multiply the allowance.

## Layers (a request must pass all, in this order)

| # | Scope | Mechanism | Default (anonymous) | Rejection |
|---|---|---|---|---|
| 1 | per searcher | request-rate token bucket | 2 req/s, burst 10 | 429 `rate_limited` |
| 2 | per network block | shared bucket, `subnet_factor`× one client | 8 req/s, burst 40 | 429 `rate_limited` |
| 3 | per searcher | **cost budget** per minute | 60 units/min | 429 `budget_exceeded` |
| 4 | per searcher | concurrent in-flight searches | 2 | 429 `too_many_concurrent` |
| 5 | global | request-rate bucket | 10 req/s, burst 20 | 503 `server_busy` |
| 6 | global | cost budget per minute | 600 units/min | 503 `server_busy` |
| 7 | global | in-flight searches; **separate lane for full-text** | 4 total, 2 full-text | waits ≤ 2 s, then 503 `server_busy` |

Plus per-request guards: `query_timeout_ms` (8 s, then 503 `query_timeout`), `count_cap` (totals above
10 000 are reported as `gte` instead of counted), `max_limit` (50), max window `offset+limit`
(200 anonymous), query length and term count caps.

### Cost units

| Request part | Cost |
|---|---|
| scope `book` | 1 |
| scope `section` | 2 |
| scope `page` (full text) | 5 |
| scope `database` | 0 |
| full-text with a single-character term (e.g. `之`) | +3 |
| `exact_total=true` on full text | +5 |
| lookup of one section or one page | 1 |
| section page text (`/sections/{id}/pages`) | 1 per started 10 of `limit` (50 pages = 5) |

So an anonymous caller gets ~12 full-text searches or 60 title searches per minute. Cheap lookups stay
cheap, expensive ones are rationed, and the separate full-text lane means a burst of heavy searches
cannot starve title/section search.

### Behaviour

* Rejections **refund** any tokens already taken, so a request refused by a later layer does not
  also drain the caller's earlier ones.
* Every answer carries `RateLimit-Limit: <budget>;w=60`, `RateLimit-Remaining`, `RateLimit-Reset`;
  rejections add `Retry-After` (seconds) and a JSON error body.
* `GET /v1/limits` (free) returns the policy and the caller's remaining budget.
* Per-client state is bounded (50 000 entries, least-recently-seen evicted).
* Loopback (`dev` tier: 20 req/s, 2000 units/min, window 1000) is relaxed for development.

## Where tokens plug in later

`Limiter.identify(peer, x_forwarded_for, authorization)` is the only place that decides *who* a caller is
and *which tier* they get. A future token scheme returns the token's id as `Identity.key` and, say,
`tier="partner"` (defined in `[limits.tiers.partner]`); layers 1–7 are unchanged. Per-tier values already
exist for rate, burst, budget, concurrency and maximum window.

## Limits of this version

State is in memory and the server runs as **one process** (`serve` uses `workers=1`), so limits are per process
and reset on restart. To run several processes/hosts, move the buckets to Redis (the bucket objects are the
only stateful part) or enforce the per-IP layers at the reverse proxy as well. Defaults are starting
points to tune against real traffic and the host size.

---

## 繁體中文

現階段**不需要 token**：任何人都能呼叫，本機（localhost）開發有放寬額度。方案同時保護兩件事：
(1) 不讓單一使用者拖垮服務；(2) 不讓大量使用者的總和拖垮服務。實作見
`src/fulltext_search/limits.py`，預設值見 `config/config.example.toml`，測試見 `tests/test_limits.py`。

### 如何辨識「一個檢索者」

用客戶端 IP。只有 TCP 對端屬於 `trusted_proxies`（你的反向代理）時才採信 `X-Forwarded-For`，呼叫者無法偽造。
另外按 IPv4 `/24`、IPv6 `/56` 網段共用一個額度，在同一網段內輪換位址不會讓額度成倍增加。

### 分層（依序全部通過才放行）

| # | 範圍 | 機制 | 匿名預設值 | 拒絕方式 |
|---|---|---|---|---|
| 1 | 單一檢索者 | 請求速率令牌桶 | 2 次/秒，突發 10 | 429 `rate_limited` |
| 2 | 同網段 | 共用桶，為單一客戶端的 `subnet_factor` 倍 | 8 次/秒，突發 40 | 429 `rate_limited` |
| 3 | 單一檢索者 | 每分鐘**成本預算** | 60 點/分鐘 | 429 `budget_exceeded` |
| 4 | 單一檢索者 | 同時進行中的檢索數 | 2 | 429 `too_many_concurrent` |
| 5 | 全域 | 請求速率桶 | 10 次/秒，突發 20 | 503 `server_busy` |
| 6 | 全域 | 每分鐘成本預算 | 600 點/分鐘 | 503 `server_busy` |
| 7 | 全域 | 同時進行中的檢索數；**全文另設獨立通道** | 總 4、全文 2 | 最多等 2 秒，之後 503 `server_busy` |

另有單次請求保護：`query_timeout_ms`（8 秒，逾時回 503 `query_timeout`）、`count_cap`（總數超過
10000 時回報 `gte` 而不精確計數）、`max_limit`（50）、翻頁深度 `offset+limit`（匿名 200）、查詢長度與詞數上限。

### 成本點數

書名 1、章節 2、全文 5、資料庫名 0；全文含單字詞（如「之」）+3；全文加 `exact_total=true` +5。
取單一章節或單頁 1；取章節逐頁全文（`/sections/{id}/pages`）按 `limit` 每 10 頁 1 點（50 頁 = 5）。
因此匿名者每分鐘約可做 12 次全文或 60 次書名檢索：便宜的查詢保持便宜，昂貴的被配給；全文有獨立通道，
所以一波重查詢也不會餓死書名/章節檢索。

### 行為細節

* 被後面的層拒絕時，會**退還**已扣的令牌，不會重複懲罰。
* 每個回應帶 `RateLimit-Limit`、`RateLimit-Remaining`、`RateLimit-Reset`；被拒時另有 `Retry-After`（秒）與 JSON 錯誤。
* `GET /v1/limits`（免費）回傳政策與你自己的剩餘額度。
* 單一客戶端狀態有上限（5 萬筆，淘汰最久未見者）。
* 本機位址使用 `dev` 層級（20 次/秒、2000 點/分鐘、翻頁深度 1000）以便開發。

### 日後接入 token

`Limiter.identify(peer, x_forwarded_for, authorization)` 是唯一決定「是誰、屬於哪個層級」的地方。
日後有 token，只要在這裡回傳 token 的 id 作為 `Identity.key`，並給予例如 `tier="partner"`
（在 `[limits.tiers.partner]` 定義），其餘 1–7 層不用改。每個層級已可獨立設定速率、突發、預算、並發與翻頁深度。

### 本版限制

狀態保存在記憶體、服務以**單一程序**運行（`serve` 固定 `workers=1`），所以限額按程序計算、重啟即歸零。
若要多程序/多主機，需把令牌桶移到 Redis（有狀態的只有桶物件），或同時在反向代理層做按 IP 限流。
預設值只是起點，需按實際流量與主機規格調整。
