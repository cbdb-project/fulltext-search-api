# Deployment / 部署

**English** · [繁體中文](#繁體中文)

Target: one Linux host (Ubuntu 22.04/24.04 tested), possibly shared with the system that owns the
upstream data. The service only **reads** the upstream database; it does not change the upstream
application, its configuration or its data. Steps marked *(shared host)* matter when the box also
runs someone else's service — coordinate those with its owners.

## 1. Accounts and directories

```bash
sudo useradd --system --home /var/lib/fulltext-search --shell /usr/sbin/nologin fulltext
sudo install -d -o fulltext -g fulltext -m 750 /var/lib/fulltext-search /etc/fulltext-search
```

A read-only database account (MySQL example) *(shared host: this adds a user to their database server —
agree on it first)*:

```sql
CREATE USER 'fulltext_ro'@'localhost' IDENTIFIED BY '<random>';
GRANT SELECT ON gazetteer.* TO 'fulltext_ro'@'localhost';
```

```bash
echo '<random>' | sudo install -o fulltext -g fulltext -m 640 /dev/stdin /etc/fulltext-search/mysql.pw
```

## 2. The application

```bash
sudo apt-get install -y python3-venv
sudo python3 -m venv /opt/fulltext-search
sudo /opt/fulltext-search/bin/pip install 'git+https://github.com/cbdb-project/fulltext-search-api'
sudo install -o fulltext -g fulltext -m 640 config/config.example.toml /etc/fulltext-search/config.toml
# edit /etc/fulltext-search/config.toml: [[sources]], [sources.engine], [sources.mysql]
```

## 3. Manticore Search (engine `manticore`)

Skip this section for the `fts5` engine.

```bash
wget https://repo.manticoresearch.com/manticore-repo.noarch.deb
sudo dpkg -i manticore-repo.noarch.deb && sudo apt-get update
sudo apt-get install -y --no-install-recommends manticore-server manticore-tools   # not the "manticore" meta-package
sudo systemctl stop manticore
```

Compose `/etc/manticoresearch/manticore.conf` from the per-database blocks plus one `searchd` block:

```bash
F=/opt/fulltext-search/bin/fulltext-search
C=/etc/fulltext-search/config.toml
{ $F --config $C manticore-config gazetteers --data-dir /var/lib/manticore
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
able to read the config, password file and catalog:

```bash
sudo usermod -aG fulltext manticore
```

## 4. Build the indexes

```bash
sudo -u fulltext $F --config $C index gazetteers          # catalog: books + sections (seconds)
sudo -u manticore indexer --all                            # page text (2.9 M pages: ~15 min, see BENCHMARK.md)
sudo systemctl enable --now manticore
```

Rebuild when the upstream text changes, without stopping search:

```bash
sudo -u fulltext $F --config $C index gazetteers
sudo -u manticore indexer --rotate gazetteers_pages        # builds beside the live table, then swaps
```

Index building reads the whole upstream text table and keeps one CPU busy; run it off-peak *(shared host)*.
`--rotate` needs free disk for a second copy of the table while it runs.

## 5. Run the API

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

## 6. Operating it

| Check | How |
|---|---|
| alive | `GET /healthz` |
| what is indexed | `GET /v1/databases` (catalog counts, build time, engine) |
| engine down | page groups carry `"error": "engine_unavailable"`; book/section search keeps working. `sudo systemctl restart manticore` |
| slow / overloaded | 503 `server_busy` / `query_timeout`, `Retry-After`; see `docs/RATE_LIMITING.md` |
| memory | searchd ~180 MB idle, ~500 MB under load (2.9 M pages); API ~100 MB |

Removing everything: `systemctl disable --now fulltext-search manticore`, `apt-get purge manticore-*`,
delete `/var/lib/manticore /var/lib/fulltext-search /etc/fulltext-search /opt/fulltext-search`, the unit
file, the apt source, the proxy rule, and drop the read-only database user.

---

## 繁體中文

目標：一台 Linux 主機（已在 Ubuntu 22.04/24.04 測試），可能與上游資料的擁有者共用。本服務只**讀取**上游資料庫，
不改動上游應用、其設定或資料。標有「（共用主機）」的步驟，在這台機器也運行別人的服務時要特別注意，並先與對方協調。

1. **帳號與目錄**：建立系統使用者 `fulltext` 與 `/var/lib/fulltext-search`、`/etc/fulltext-search`。在上游 MySQL
   建一個只有 `SELECT` 權限的帳號（共用主機：這是在對方資料庫伺服器上新增使用者，需先取得同意），密碼寫入
   `/etc/fulltext-search/mysql.pw`（640）。
2. **應用程式**：用 venv 安裝到 `/opt/fulltext-search`，設定檔 `/etc/fulltext-search/config.toml`。
3. **Manticore**（`manticore` 引擎才需要）：只裝 `manticore-server`、`manticore-tools`（不裝 meta 套件），
   用 `fulltext-search manticore-config <資料庫>` 產生資料表區塊，再加上只聽 `127.0.0.1` 的 `searchd` 區塊；
   把 `manticore` 使用者加入 `fulltext` 群組，讓 `indexer` 能讀設定、密碼與目錄庫。
4. **建索引**：先 `fulltext-search index <資料庫>`（書目與章節，數秒），再 `indexer --all`（290 萬頁約 15 分鐘）。
   上游文字變更後用 `indexer --rotate` 線上重建，不中斷檢索；重建期間需要多一份索引的磁碟空間，請在低峰進行。
5. **啟動 API**：systemd 服務（`MemoryMax`、`CPUWeight`、`Nice` 確保不搶主服務的資源），經既有反向代理對外，
   `trusted_proxies` 設為代理位址，限流才能看到真實的客戶端 IP。
6. **維運**：`/healthz` 存活檢查；`/v1/databases` 看索引狀態；Manticore 停止時全文組會帶
   `"error": "engine_unavailable"`，書名/章節檢索照常；記憶體 searchd 閒置約 180 MB、壓測時約 500 MB，API 約 100 MB。
   完整移除步驟見上方英文。
