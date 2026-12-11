# Deployment / 部署

**English** · [繁體中文](#繁體中文)

Target: one Linux host (Ubuntu 22.04/24.04 tested), possibly shared with the system that owns the
upstream data. The service keeps **its own copy** of every database it serves, in a *store*: one SQLite
file per database (books, sections, page text; see `src/fulltext_search/store.py`). Search indexes are
built from the stores. At run time the service touches nothing but its own files, so it does not depend
on, load or change any other application. Steps marked *(shared host)* matter when the box also runs
someone else's service — coordinate those with its owners.

## 1. Accounts and directories

```bash
sudo useradd --system --home /var/lib/fulltext-search --shell /usr/sbin/nologin fulltext
sudo install -d -o fulltext -g fulltext -m 750 /var/lib/fulltext-search /etc/fulltext-search
sudo install -d -o fulltext -g fulltext -m 750 /var/lib/fulltext-search/store
```

## 2. The application

```bash
sudo apt-get install -y python3-venv
sudo python3 -m venv /opt/fulltext-search
sudo /opt/fulltext-search/bin/pip install 'git+https://github.com/cbdb-project/fulltext-search-api'
sudo install -o fulltext -g fulltext -m 640 config/config.example.toml /etc/fulltext-search/config.toml
# edit /etc/fulltext-search/config.toml: one [[sources]] block (type = "store") per database
```

## 3. Get the data into stores

A store can be written by any source that can list its books, sections and pages. For data that lives
in someone else's SQL database, read it **once**, through a read-only account, with a separate import
configuration that the running service never sees:

```sql
-- shared host: this adds a user to their database server; agree on it first, drop it afterwards
CREATE USER 'fulltext_ro'@'localhost' IDENTIFIED BY '<random>';
GRANT SELECT ON gazetteer.* TO 'fulltext_ro'@'localhost';
```

`/etc/fulltext-search/import.toml` (mode 600, owner fulltext):

```toml
[[sources]]
type = "gazetteers"                 # upstream reader, src/fulltext_search/sources/gazetteers.py
name = "upstream"
books_where = "source = 'main'"     # optional: only some books (sections and pages follow them)
[sources.mysql]
host = "127.0.0.1"
user = "fulltext_ro"
database = "gazetteer"
password_file = "/etc/fulltext-search/mysql.pw"

[[sources]]                         # the copy, for `compare`
type  = "store"
name  = "copy"
store = "/var/lib/fulltext-search/store/gazetteers.sqlite"
index = "/var/lib/fulltext-search/compare-tmp.sqlite"
```

```bash
F=/opt/fulltext-search/bin/fulltext-search
I=/etc/fulltext-search/import.toml
sudo -u fulltext $F --config $I import upstream --out /var/lib/fulltext-search/store/gazetteers.sqlite
sudo -u fulltext $F --config $I compare upstream copy      # prints IDENTICAL, exit status 0
```

The store is written to `<file>.building` and moved into place only when it is complete. `compare`
then checks it against the original, book by book. It compares every book record, every section, and for
each book the page count, page-number range and a checksum over every page's id, number and text.

Once the copy is verified, the upstream account is no longer needed: delete `import.toml` and the
password file, and drop the database user.

Measured on a 2-vCPU host for 2.9 M pages (1.26 G characters) in two databases: the imports took
about 12 min, the two compares 11 min, and the stores take 4.5 GB, a little more than the raw text
(see `GET /v1/databases` → `stats.store`).

## 4. Manticore Search (engine `manticore`)

Skip this section for the `fts5` engine.

```bash
wget https://repo.manticoresearch.com/manticore-repo.noarch.deb
sudo dpkg -i manticore-repo.noarch.deb && sudo apt-get update
sudo apt-get install -y --no-install-recommends manticore-server manticore-tools   # not the "manticore" meta-package
sudo systemctl stop manticore
```

Compose `/etc/manticoresearch/manticore.conf` from the per-database blocks plus one `searchd` block:

```bash
C=/etc/fulltext-search/config.toml
{ for db in gazetteers; do $F --config $C manticore-config $db --data-dir /var/lib/manticore; done
  cat <<'EOF'
indexer
{
    mem_limit = 256M
}

searchd
{
    listen                = 127.0.0.1:9306:mysql     # localhost only
    log                   = /var/log/manticore/searchd.log
    query_log             = /var/log/manticore/query.log
    pid_file              = /run/manticore/searchd.pid
    binlog_path           =                          # plain tables need no binlog
    buddy_path            =                          # no PHP sidecar: saves memory
    max_threads_per_query = 1                        # small hosts: concurrency comes from clients
}
EOF
} | sudo tee /etc/manticoresearch/manticore.conf >/dev/null
```

Manticore's `indexer` runs `fulltext-search export-tsv` itself, as user `manticore`, so that user must be
able to read the config, the stores and the catalogs:

```bash
sudo usermod -aG fulltext manticore
```

## 5. Build the indexes

```bash
sudo -u fulltext $F --config $C index gazetteers          # catalog: books + sections (seconds)
sudo -u manticore indexer --all                            # page text (2.9 M pages: ~18 min from stores, see BENCHMARK.md)
sudo systemctl enable --now manticore
```

After a store changes (re-import, or a new database), rebuild without stopping search:

```bash
sudo -u fulltext $F --config $C index gazetteers
sudo -u manticore indexer --rotate gazetteers_pages        # builds beside the live table, then swaps
```

Index building keeps one CPU busy; run it off-peak *(shared host)*. `--rotate` needs free disk for a
second copy of the table while it runs.

## 6. Run the API

`/etc/systemd/system/fulltext-search.service`:

```ini
[Unit]
Description=Full-text Search API
After=network.target manticore.service

[Service]
User=fulltext
ExecStart=/opt/fulltext-search/bin/fulltext-search --config /etc/fulltext-search/config.toml serve --host 127.0.0.1 --port 8080
Restart=on-failure
# shared host: never take memory or CPU from the primary service
MemoryMax=400M
CPUWeight=50
Nice=5

[Install]
WantedBy=multi-user.target
```

```bash
sudo systemctl daemon-reload && sudo systemctl enable --now fulltext-search
curl -s 127.0.0.1:8080/healthz
```

Expose it through the existing reverse proxy, e.g. Apache:

```apache
ProxyPass        /fulltext/ http://127.0.0.1:8080/
ProxyPassReverse /fulltext/ http://127.0.0.1:8080/
```

Keep `trusted_proxies` = the proxy's address (`127.0.0.1`) so per-client limits see real client IPs.

## 7. Operating it

| Check | How |
|---|---|
| alive | `GET /healthz` |
| what is indexed | `GET /v1/databases` (catalog counts, store size and import time, engine) |
| engine down | page groups carry `"error": "engine_unavailable"`; book/section search keeps working. `sudo systemctl restart manticore` |
| slow / overloaded | 503 `server_busy` / `query_timeout`, `Retry-After`; see `docs/RATE_LIMITING.md` |
| memory | searchd ~180 MB idle, ~500 MB under load (2.9 M pages); API ~100 MB |
| backup | the stores are the only data that cannot be rebuilt: copy `/var/lib/fulltext-search/store/*.sqlite` |

Licences: a database whose texts carry conditions (attribution, non-commercial use, share-alike…)
must say so in its `[[sources]]` block (`license`, `attribution`, `homepage`). These appear in
`/v1/databases` and with every page the API returns.

Removing everything: `systemctl disable --now fulltext-search manticore`, `apt-get purge manticore-*`,
delete `/var/lib/manticore /var/lib/fulltext-search /etc/fulltext-search /opt/fulltext-search`, the unit
file, the apt source and the proxy rule.

---

## 繁體中文

目標：一台 Linux 主機（已在 Ubuntu 22.04/24.04 測試），可能與上游資料的擁有者共用。本服務為每個資料庫保留一份
**自己的副本**，稱為「存儲」（store）：每個資料庫一個 SQLite 檔，內含書目、章節與逐頁全文（見 `src/fulltext_search/store.py`）。
檢索索引都由存儲建出。運行時只讀自己的檔案，不依賴、不加重也不改動任何其他應用。標有「（共用主機）」的步驟，
在這台機器也運行別人的服務時要特別注意，並先與對方協調。

1. **帳號與目錄**：建立系統使用者 `fulltext` 與 `/var/lib/fulltext-search`（含 `store/`）、`/etc/fulltext-search`。
2. **應用程式**：用 venv 安裝到 `/opt/fulltext-search`，設定檔 `/etc/fulltext-search/config.toml`，每個資料庫一個
   `type = "store"` 的 `[[sources]]` 區塊。
3. **把資料匯入存儲**：資料在別人的 SQL 資料庫裡時，只讀**一次**。
   - 用一個只有 `SELECT` 權限的帳號（共用主機：需先取得同意，用完即刪），加上一份運行中的服務看不到的匯入設定 `import.toml`（600）。
   - 執行 `fulltext-search --config import.toml import <來源> --out <存儲檔>`。可用 `books_where` 只匯入部分書，章節與頁面跟隨所選的書。
     檔案先寫到 `.building`，完成後才換上。
   - 接著用 `fulltext-search compare <上游> <副本>` 逐本書核對：書目紀錄、每個章節，以及每本書的頁數、頁碼範圍與全部頁面
     （id、頁碼、全文）的校驗和。輸出 `IDENTICAL` 才算通過。
   - 核對通過後就不再需要上游帳號：刪掉 `import.toml` 和密碼檔，並刪除該資料庫帳號。
   - 實測（2 vCPU，兩個資料庫共 290 萬頁、12.6 億字）：匯入約 12 分鐘，核對 11 分鐘，存儲共 4.5 GB。
4. **Manticore**（`manticore` 引擎才需要）：只裝 `manticore-server`、`manticore-tools`（不裝 meta 套件），
   用 `fulltext-search manticore-config <資料庫>` 為每個資料庫產生資料表區塊，再加上只聽 `127.0.0.1` 的 `searchd` 區塊；
   把 `manticore` 使用者加入 `fulltext` 群組，讓 `indexer` 能讀設定、存儲與目錄庫。
5. **建索引**：先 `fulltext-search index <資料庫>`（書目與章節，數秒），再 `indexer --all`（290 萬頁從存儲讀約 18 分鐘）。
   存儲更新後用 `indexer --rotate` 線上重建，不中斷檢索；重建期間需要多一份索引的磁碟空間，請在低峰進行。
6. **啟動 API**：systemd 服務（`MemoryMax`、`CPUWeight`、`Nice` 確保不搶主服務的資源），經既有反向代理對外，
   `trusted_proxies` 設為代理位址，限流才能看到真實的客戶端 IP。
7. **維運**：
   - `/healthz` 存活檢查；`/v1/databases` 看索引與存儲狀態。
   - Manticore 停止時全文組會帶 `"error": "engine_unavailable"`，書名/章節檢索照常。
   - 存儲是唯一無法重建的資料，備份 `/var/lib/fulltext-search/store/*.sqlite` 即可。
   - 文字附有授權條件（署名、非商業、相同方式共享等）的資料庫，**必須**在 `[[sources]]` 填 `license`、`attribution`、`homepage`，
     這些會出現在 `/v1/databases` 與每一頁的回應中。
   - 完整移除步驟見上方英文。
