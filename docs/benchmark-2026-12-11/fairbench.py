"""Fair FTS5 vs Manticore benchmark on the gazetteers host.

Same host, same disk, same data, same queries, one thread per query on both sides.
Usage:  python3 -u fairbench.py latency   (cold + warm, per query and operation)
        python3 -u fairbench.py load      (concurrency 1/2/4 + upstream impact probes)
"""
import json
import os
import resource
import sqlite3
import statistics
import subprocess
import sys
import threading
import time
import urllib.request

sys.path.insert(0, "/srv/bench/src")
import pymysql  # noqa: E402
from fulltext_search.query import parse  # noqa: E402

FTS = "/srv/bench/fts5.sqlite"
CAP = 10000
QUERIES = ["李安仁", "鄭成功", "水利", "江南通志", "乾隆元年", "天下", "舉人", "之", "不",
           "舉人 知縣", "舉人 -知縣"]


def drop_caches():
    subprocess.run("sync; echo 3 | sudo tee /proc/sys/vm/drop_caches >/dev/null", shell=True, check=True)


def steal():
    return int(open("/proc/stat").readline().split()[8])


def rss_of(name):
    out = subprocess.run(["ps", "-o", "rss=", "-C", name], capture_output=True, text=True).stdout.split()
    return sum(int(x) for x in out) // 1024


# ---------------------------------------------------------------- engines
class Fts5:
    name = "fts5"

    def __init__(self):
        self.con = sqlite3.connect(f"file:{FTS}?mode=ro", uri=True, check_same_thread=False)

    def q(self, text):
        return parse(text).fts()

    def ops(self):
        return {
            "top25_order": lambda m: self.con.execute(
                "SELECT rowid FROM fts_page WHERE fts_page MATCH ? ORDER BY rowid LIMIT 25", (m,)).fetchall(),
            "count_capped": lambda m: self.con.execute(
                f"SELECT count(*) FROM (SELECT 1 FROM fts_page WHERE fts_page MATCH ? LIMIT {CAP})", (m,)).fetchone()[0],
            "count_exact": lambda m: self.con.execute(
                "SELECT count(*) FROM fts_page WHERE fts_page MATCH ?", (m,)).fetchone()[0],
            "top25_bm25": lambda m: self.con.execute(
                "SELECT rowid FROM fts_page WHERE fts_page MATCH ? ORDER BY bm25(fts_page) LIMIT 25", (m,)).fetchall(),
        }


class Manticore:
    name = "manticore"

    def __init__(self):
        self.con = pymysql.connect(host="127.0.0.1", port=19306, user="", charset="utf8mb4", autocommit=True)

    def q(self, text):
        p = parse(text)
        pos = " ".join('"' + "".join(t) + '"' for t in p.required)
        neg = " ".join('-"' + "".join(t) + '"' for t in p.excluded)
        return (pos + " " + neg).strip().replace("'", "\\'")

    def _run(self, sql):
        with self.con.cursor() as c:
            c.execute(sql)
            return c.fetchall()

    def ops(self):
        return {
            "top25_order": lambda m: self._run(
                f"SELECT id FROM pages WHERE MATCH('{m}') ORDER BY id ASC LIMIT 25 OPTION ranker=none"),
            "count_capped": lambda m: self._run(
                f"SELECT COUNT(*) FROM pages WHERE MATCH('{m}') OPTION cutoff={CAP}")[0][0],
            "count_exact": lambda m: self._run(f"SELECT COUNT(*) FROM pages WHERE MATCH('{m}')")[0][0],
            "top25_bm25": lambda m: self._run(
                f"SELECT id FROM pages WHERE MATCH('{m}') LIMIT 25 OPTION ranker=bm25"),
        }


def timed(fn, arg):
    t0 = time.perf_counter()
    r = fn(arg)
    return (time.perf_counter() - t0) * 1000, r


# ---------------------------------------------------------------- latency
def latency(engine):
    ops, res = engine.ops(), {}
    for text in QUERIES:
        m = engine.q(text)
        row = {}
        for op, fn in ops.items():
            drop_caches()
            cold, val = timed(fn, m)
            warm = statistics.median(timed(fn, m)[0] for _ in range(3))
            row[op] = {"cold_ms": round(cold, 1), "warm_ms": round(warm, 1)}
            if op.startswith("count"):
                row[op]["value"] = val
            print(f"{engine.name:9} {text:10} {op:13} cold {cold:9.1f} ms  warm {warm:9.1f} ms"
                  + (f"  n={val}" if op.startswith("count") else ""), flush=True)
        res[text] = row
    return res


# ---------------------------------------------------------------- load
def probe_upstream(stop, samples):
    """The upstream application's own responsiveness while the search engine is under load."""
    con = pymysql.connect(host="127.0.0.1", user="root", password=os.environ["BPW"], database="gazetteer")
    while not stop.is_set():
        t0 = time.perf_counter()
        with con.cursor() as c:
            c.execute("SELECT name, total_page FROM books WHERE id='0123'")
            c.fetchall()
            c.execute("SELECT count(*) FROM sections_index WHERE book_id='0123'")
            c.fetchall()
        t1 = time.perf_counter()
        try:
            urllib.request.urlopen("http://127.0.0.1/", timeout=10).read()
        except Exception:
            pass
        t2 = time.perf_counter()
        samples.append(((t1 - t0) * 1000, (t2 - t1) * 1000))
        time.sleep(0.5)
    con.close()


def load(engine_cls, conc, seconds=30):
    """Each client loops over the query list doing what one API search does:
    capped count + top-25 by relevance."""
    lat, stop, errors = [], threading.Event(), []
    def client(i):
        e = engine_cls()
        ops = e.ops()
        k = i
        while not stop.is_set():
            m = e.q(QUERIES[k % len(QUERIES)])
            k += 1
            t0 = time.perf_counter()
            try:
                ops["count_capped"](m)
                ops["top25_bm25"](m)
            except Exception as ex:  # noqa: BLE001
                errors.append(str(ex)[:80])
                continue
            lat.append((time.perf_counter() - t0) * 1000)
    probes, pstop = [], threading.Event()
    pt = threading.Thread(target=probe_upstream, args=(pstop, probes))
    pt.start()
    s0 = steal()
    ts = [threading.Thread(target=client, args=(i,)) for i in range(conc)]
    [t.start() for t in ts]
    time.sleep(seconds)
    stop.set()
    [t.join() for t in ts]
    pstop.set(); pt.join()
    lat.sort()
    pct = lambda p: round(lat[min(len(lat) - 1, int(len(lat) * p))], 1) if lat else None
    out = {"concurrency": conc, "searches": len(lat), "per_sec": round(len(lat) / seconds, 2),
           "p50_ms": pct(0.5), "p95_ms": pct(0.95), "max_ms": pct(1.0), "errors": len(errors),
           "steal_jiffies": steal() - s0,
           "upstream_mysql_p50_ms": round(statistics.median(p[0] for p in probes), 1),
           "upstream_mysql_max_ms": round(max(p[0] for p in probes), 1),
           "upstream_apache_p50_ms": round(statistics.median(p[1] for p in probes), 1),
           "upstream_apache_max_ms": round(max(p[1] for p in probes), 1)}
    print(engine_cls.name, json.dumps(out), flush=True)
    return out


if __name__ == "__main__":
    mode = sys.argv[1]
    engines = {"fts5": Fts5, "manticore": Manticore}
    pick = sys.argv[2:] or list(engines)
    result = {}
    if mode == "latency":
        for n in pick:
            result[n] = latency(engines[n]())
    elif mode == "load":
        # baseline: upstream probes with no search load
        probes, st = [], threading.Event()
        t = threading.Thread(target=probe_upstream, args=(st, probes)); t.start(); time.sleep(15); st.set(); t.join()
        result["idle_upstream_mysql_p50_ms"] = round(statistics.median(p[0] for p in probes), 1)
        result["idle_upstream_apache_p50_ms"] = round(statistics.median(p[1] for p in probes), 1)
        print("idle", result, flush=True)
        for n in pick:
            drop_caches()
            result[n] = [load(engines[n], c) for c in (1, 2, 4)]
    result["searchd_rss_mb"] = rss_of("searchd")
    result["bench_python_maxrss_mb"] = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss // 1024
    json.dump(result, open(f"/srv/bench/result_{mode}.json", "w"), ensure_ascii=False, indent=1)
    print("RESULT_WRITTEN", flush=True)
