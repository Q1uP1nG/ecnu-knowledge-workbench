"""python -m scripts.patent_discovery --help"""
import argparse
import json
import os
import sqlite3
from contextlib import closing
from pathlib import Path

from app.collectors.patent_discovery import collect, index
from app.db import ROOT
from app.patent_discovery_report import write_report


def preview(db, out, bulletins=(), faculty=True, expected=None):
    with closing(sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
        conn.execute("PRAGMA query_only=ON")
        conn.execute("BEGIN")
        sources, warnings = collect(conn, bulletins, faculty)
        classify = index(conn)
    return write_report(out, sources, classify, warnings, faculty, bulletins, expected)


def main():
    parser = argparse.ArgumentParser(description="离线发现专利线索，仅生成核查清单和待查询队列，不联网、不入库。")
    parser.add_argument("--db", type=Path, default=Path(os.getenv("KB_DB_PATH") or ROOT / "data/workbench.sqlite3"))
    parser.add_argument("--bulletin", type=Path, action="append", default=[], help="本地专利简报 PDF 或 UTF-8 TXT，可重复")
    parser.add_argument("--no-faculty", action="store_true", help="跳过教师主页，仅处理简报")
    parser.add_argument("--expected", type=int, help="简报公告号预期去重总数，数量不符时提示核查")
    parser.add_argument("--out", type=Path, default=ROOT / "data/patent-discovery")
    args = parser.parse_args()
    if args.no_faculty and not args.bulletin:
        parser.error("至少指定一份简报或启用教师主页")
    if args.expected is not None and (not args.bulletin or args.expected < 1):
        parser.error("--expected 只适用于简报，且必须为正数")
    folder, summary = preview(args.db, args.out, args.bulletin, not args.no_faculty, args.expected)
    print(folder)
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    if summary["warnings"]:
        raise SystemExit(2)


if __name__ == "__main__":
    main()
