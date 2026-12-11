"""Shared fixtures.

The search tests run against both page engines.  The Manticore variant needs the
``searchd`` and ``indexer`` binaries: set ``MANTICORE_BIN`` to the directory holding
them (e.g. /usr/bin); otherwise those cases are skipped.
"""
import json
import os
import socket
import subprocess
import time
from pathlib import Path

import pytest

from fulltext_search.config import Config, Tier
from fulltext_search.models import SourceInfo

from fulltext_search.sources.jsonl import JsonlSource

BOOKS = [
    {"id": "A1", "title": "江南通志", "author": "尹繼善", "period": "清", "year": 1737,
     "pages": ["乾隆元年 舉人 李安仁 授知縣。", "水利志：修　築隄岸。舉∈人二十。", "鄭成功入崇明界，總兵梁化鳳禦之。"],
     "sections": [{"title": "卷一!選舉", "start_page": 1, "end_page": 2},
                  {"title": "卷二!兵事", "start_page": 3, "end_page": 3}]},
    {"id": "B2", "title": "松江府志", "author": "宋如林", "period": "清", "year": 1819,
     "pages": ["舉人 之 名 皆 載 於 此，知縣 無。", "物產：稻、麥、棉。"],
     "sections": [{"title": "選舉志", "start_page": 1, "end_page": 1}]},
]

MANTICORE_BIN = os.environ.get("MANTICORE_BIN")


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _write_jsonl(tmp_path: Path, name: str, books) -> Path:
    data = tmp_path / f"{name}.jsonl"
    data.write_text("\n".join(json.dumps(b, ensure_ascii=False) for b in books), encoding="utf-8")
    return data


def make_source(tmp_path, name="gz", books=BOOKS, engine=None):
    s = JsonlSource(SourceInfo(name, {"en": "Test Library", "zh-Hant": "測試文庫"}, {"en": "demo"}, ["文庫"]),
                    tmp_path / f"{name}.sqlite", _write_jsonl(tmp_path, name, books), engine=engine)
    s.build(progress=lambda *_: None)
    return s


class ManticoreServer:
    """A throw-away searchd + indexer run for one test source."""

    def __init__(self, tmp_path: Path, src: JsonlSource):
        b = Path(MANTICORE_BIN)
        self.dir = tmp_path / "mt"
        (self.dir / "data").mkdir(parents=True)
        tsv = self.dir / "pages.tsv"
        with open(tsv, "w", encoding="utf-8") as fh:
            src.export_tsv(fh)
        self.conf = self.dir / "manticore.conf"
        self.conf.write_text(
            src.manticore_config(data_dir=str(self.dir / "data"), tsv_command=f"cat {tsv}")
            + f"""
indexer
{{
    mem_limit = 64M
}}

searchd
{{
    listen        = 127.0.0.1:{src.engine['port']}:mysql
    log           = {self.dir}/searchd.log
    query_log     = {self.dir}/query.log
    pid_file      = {self.dir}/searchd.pid
    binlog_path   =
    buddy_path    =
}}
""", encoding="utf-8")
        subprocess.run([str(b / "indexer"), "--config", str(self.conf), "--all", "--quiet"], check=True)
        subprocess.run([str(b / "searchd"), "--config", str(self.conf)], check=True, capture_output=True)
        for _ in range(50):
            try:
                socket.create_connection(("127.0.0.1", src.engine["port"]), 0.2).close()
                return
            except OSError:
                time.sleep(0.1)
        raise RuntimeError("searchd did not start")

    def stop(self):
        subprocess.run([str(Path(MANTICORE_BIN) / "searchd"), "--config", str(self.conf), "--stopwait"],
                       capture_output=True)


@pytest.fixture(params=["fts5", "manticore"])
def source(request, tmp_path):
    if request.param == "fts5":
        yield make_source(tmp_path)
        return
    if not MANTICORE_BIN:
        pytest.skip("set MANTICORE_BIN to run the Manticore engine tests")
    src = make_source(tmp_path, engine={"type": "manticore", "port": _free_port()})
    srv = ManticoreServer(tmp_path, src)
    try:
        yield src
    finally:
        srv.stop()


@pytest.fixture
def fts5_source(tmp_path):
    return make_source(tmp_path)


@pytest.fixture
def cfg():
    c = Config()
    c.tiers = {"anonymous": Tier("anonymous", rate_per_sec=1, burst=3, budget_per_min=60, max_concurrent=2),
               "dev": Tier("dev", cidrs=["127.0.0.1/32"])}
    return c


@pytest.fixture
def registry(fts5_source):
    from fulltext_search.service import Registry
    return Registry([fts5_source])
