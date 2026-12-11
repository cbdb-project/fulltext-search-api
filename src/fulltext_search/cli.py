from __future__ import annotations

import argparse
import os
import shlex
import sys
from pathlib import Path

from .config import load
from .sources import build_source


def _source(cfg, name, config_path):
    spec = next((s for s in cfg.sources if s.get("name", s["type"]) == name), None)
    if not spec:
        sys.exit(f"no source named {name!r} in {config_path}")
    return build_source(spec)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser("fulltext-search")
    ap.add_argument("--config", default=os.environ.get("FULLTEXT_CONFIG", "config/config.toml"))
    sub = ap.add_subparsers(dest="cmd", required=True)
    ix = sub.add_parser("index", help="build the catalog (and, for the fts5 engine, the page index) of one database")
    ix.add_argument("name")
    ix.add_argument("--resume", action="store_true", help="continue an interrupted fts5 build")
    ex = sub.add_parser("export-tsv", help="stream pages as TSV for Manticore's indexer (tsvpipe_command)")
    ex.add_argument("name")
    mc = sub.add_parser("manticore-config", help="print the Manticore source/table blocks for one database")
    mc.add_argument("name")
    mc.add_argument("--data-dir", default="/var/lib/manticore")
    im = sub.add_parser("import", help="copy one database (books, sections, page text) into a store file")
    im.add_argument("name", help="a [[sources]] entry to read from, e.g. an upstream reader")
    im.add_argument("--out", required=True, help="store file to write, e.g. /var/lib/fulltext-search/store/<db>.sqlite")
    im.add_argument("--origin", default="", help="free text recorded in the store's meta table")
    cp = sub.add_parser("compare", help="check that two databases hold identical books, sections and pages")
    cp.add_argument("a")
    cp.add_argument("b")
    sv = sub.add_parser("serve", help="run the HTTP API (single process: global limits are per process)")
    sv.add_argument("--host", default="127.0.0.1")
    sv.add_argument("--port", type=int, default=8080)
    a = ap.parse_args(argv)
    cfg = load(a.config)

    if a.cmd == "index":
        src = _source(cfg, a.name, a.config)
        src.build(resume=a.resume)
        if getattr(src, "is_manticore", False):
            print(f"next: index the page text with Manticore, e.g.\n"
                  f"  sudo -u manticore indexer --rotate {src.engine['table']}")
        return 0
    if a.cmd == "import":
        from .store import import_store
        counts = import_store(_source(cfg, a.name, a.config), a.out, origin=a.origin or a.name)
        print(f"imported: {counts}")
        return 0
    if a.cmd == "compare":
        from .store import compare
        diffs = compare(_source(cfg, a.a, a.config), _source(cfg, a.b, a.config))
        for d in diffs:
            print("DIFF", d)
        print("IDENTICAL" if not diffs else f"{len(diffs)} difference(s)")
        return 0 if not diffs else 1
    if a.cmd == "export-tsv":
        n = _source(cfg, a.name, a.config).export_tsv(sys.stdout)
        print(f"export-tsv: {n} pages", file=sys.stderr)
        return 0
    if a.cmd == "manticore-config":
        src = _source(cfg, a.name, a.config)
        cmd = " ".join(shlex.quote(x) for x in
                       [sys.executable, "-m", "fulltext_search", "--config", str(Path(a.config).resolve()),
                        "export-tsv", a.name])
        print(src.manticore_config(data_dir=a.data_dir, tsv_command=cmd))
        return 0

    import uvicorn
    from .app import create_app
    uvicorn.run(create_app(cfg), host=a.host, port=a.port, workers=1)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
