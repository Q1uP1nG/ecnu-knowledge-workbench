"""python -m scripts.transfer_preview --help"""
import argparse
import csv
import gzip
import json
import os
import sqlite3
import sys
import time
import zlib
from collections import Counter, defaultdict
from contextlib import closing, nullcontext
from dataclasses import asdict
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import yaml

from app.collectors.transfer import TransferCollector
from app.collectors.transfer_preview import HOSTS, SOURCES, canonical, discover, pdf_candidates
from app.db import CONFIG, ROOT
from app.export import csv_value


def arguments():
    parser = argparse.ArgumentParser(description="校内成果转化候选预览。默认只读本地快照，不写库。")
    parser.add_argument("--db", type=Path, default=Path(os.getenv("KB_DB_PATH") or ROOT / "data/workbench.sqlite3"))
    parser.add_argument("--online", action="store_true", help="从公开来源读取列表和指定数量的详情")
    parser.add_argument("--source", action="append", choices=(*SOURCES, "pdf"), help="可重复指定，默认离线仅公示，联网全部网页")
    parser.add_argument("--pages", type=int, default=15, help="各栏目最多页数，默认 15")
    parser.add_argument("--details", type=int, help="最多读取多少条详情，默认联网 0，离线 200")
    parser.add_argument("--pdf", action="append", type=Path, default=[], help="本地成果汇编，按页预览，可重复指定")
    parser.add_argument("--out", type=Path, default=ROOT / "data/transfer-preview", help="每次在此目录新建时间戳子目录")
    args = parser.parse_args()
    if not 1 <= args.pages <= 100 or args.details is not None and not 0 <= args.details <= 1000:
        parser.error("页数范围 1–100，详情条数范围 0–1000")
    if args.details is None:
        args.details = 0 if args.online else 200
    if not args.source:
        args.source = list(SOURCES) if args.online else ["pdf"] if args.pdf else ["notices"]
    if "pdf" in args.source and not args.pdf:
        parser.error("请用 --pdf 指定汇编文件")
    return args


def preview(args):
    config = yaml.safe_load(CONFIG.read_text(encoding="utf-8"))
    config["http"]["source_hosts"]["transfer_preview"] = sorted(HOSTS)
    context = SimpleNamespace(source_id="transfer_preview", db=SimpleNamespace(config=config),
                              config=config["sources"]["ecnu_kjc_transfer"], options={}, dry_run=True,
                              wait=time.sleep, heartbeat=lambda: None,
                              log=lambda level, message, url: print(message, file=sys.stderr))
    collector = TransferCollector(context)
    sources = list(dict.fromkeys(s for s in args.source if s != "pdf"))
    rows, errors, counts = [], [], {}
    if sources:
        rows, errors, counts = web_preview(args, sources, collector)
    for path in dict.fromkeys(args.pdf):
        try:
            rows.extend(pdf_candidates(path))
        except (OSError, ValueError) as exc:
            errors.append({"url": str(path), "reason": str(exc)})
    return rows, errors, counts


def web_preview(args, sources, collector):
    with closing(sqlite3.connect(args.db.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
        conn.execute("PRAGMA query_only=ON")
        conn.execute("BEGIN")
        known = defaultdict(list)
        for record_id, url in conn.execute("SELECT id, source_url FROM kb_projects WHERE source_url IS NOT NULL"):
            if key := canonical(url):
                known[key].append(record_id)

        def read(url):
            if args.online:
                return collector.fetch(url, cache_response=False, follow_redirects=False, require_body=True)
            row = conn.execute("""SELECT content_gzip FROM raw_snapshots
                WHERE source_id='ecnu_kjc_transfer' AND url=? AND http_status=200
                ORDER BY last_seen_at DESC, id DESC LIMIT 1""", (url,)).fetchone()
            if not row:
                raise ValueError("缺少本地快照，未联网")
            try:
                return gzip.decompress(row[0])
            except (EOFError, gzip.BadGzipFile, zlib.error) as exc:
                raise ValueError("快照损坏") from exc

        if args.online:
            conn.rollback()  # Do not pin the database snapshot during network requests.
        with collector if args.online else nullcontext():
            return discover(sources, read, collector, known, args.pages, args.details,
                            include_known=not args.online)


def write_report(args, rows, errors, counts):
    folder = args.out / datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    folder.mkdir(parents=True, exist_ok=False)
    summary = {"列表来源": args.source, "页数上限": args.pages, "详情上限": args.details,
               "联网": args.online, "各栏目列表条数": counts, "去重后含排除项": len(rows),
               "已关联项目的来源数": sum(bool(r.project_ids) for r in rows),
               "状态": dict(Counter(r.state for r in rows)), "提取成果条数": sum(len(r.works) for r in rows),
               "未入库公示候选": sum(r.kind == "转化公示" and not r.project_ids for r in rows),
               "异常或截断": errors}
    (folder / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    with (folder / "candidates.jsonl").open("w", encoding="utf-8") as out, \
            (folder / "review.csv").open("w", encoding="utf-8-sig", newline="") as review, \
            (folder / "works.csv").open("w", encoding="utf-8-sig", newline="") as works:
        index, items = csv.writer(review), csv.writer(works)
        index.writerow(["类别", "标题", "日期", "状态", "说明", "项目ID", "成果数", "公示总价原文", "来源", "原始链接"])
        items.writerow(["公示链接", "成果名称", "完成人", "所属单位", "编号", "类型"])
        for row in rows:
            out.write(json.dumps(asdict(row), ensure_ascii=False) + "\n")
            index.writerow(map(csv_value, [row.kind, row.title, row.date, row.state, row.reason,
                ",".join(map(str, row.project_ids)), len(row.works), row.terms.get("price", ""),
                ",".join(dict.fromkeys(o["source"] for o in row.origins)), row.url]))
            for item in row.works:
                items.writerow(map(csv_value, [row.url, item["name"], item.get("people"), item.get("unit"),
                                                item.get("number") or item.get("application_number"), item.get("type")]))
    print(folder)
    print(json.dumps(summary, ensure_ascii=False))
    return folder


def main():
    args = arguments()
    try:
        rows, errors, counts = preview(args)
        write_report(args, rows, errors, counts)
        return 1 if errors else 0
    except (OSError, ValueError, sqlite3.Error) as exc:
        print(f"预览失败，{exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
