"""Aggregate grant leads. Only verified imports may write patent records."""
import csv
import json
import re
import sqlite3
from contextlib import closing

from ..patent_discovery_report import write_report
from .base import BaseCollector
from .patent_discovery import Evidence, collect, index, publication_number


def report(ctx, name, leads, warnings, files, faculty=False):
    for warning in warnings:
        ctx.partial = True
        ctx.log("warning", warning)
    with closing(sqlite3.connect(ctx.db.path.as_uri() + "?mode=ro", uri=True)) as conn:
        conn.execute("BEGIN")
        classify = index(conn)
    message = f"识别 {len(leads)} 个不同号码"
    if not ctx.dry_run:
        folder, stats = write_report(ctx.db.path.parent / "patent-discovery" / name,
                                     leads, classify, warnings, faculty, files)
        message += f"，待查 {stats['counts']['candidate']} 个，输出 {folder}"
    ctx.log("info", message)


def read_grants(path, leads, warnings):
    if path.stat().st_size > 100 * 1024 * 1024:
        raise ValueError("单个公告清单不能超过 100 MB")
    with path.open(encoding="utf-8-sig", newline="") as stream:
        rows = csv.DictReader(stream)
        fields = rows.fieldnames or []
        owner = next((s for s in ("专利权人", "申请（专利权）人", "申请人") if s in fields), None)
        number = next((s for s in ("授权公告号", "公开（公告）号", "公告号") if s in fields), None)
        if not owner or not number or len(fields) != len(set(fields)):
            raise ValueError("需提供唯一的公告号和权利人列")
        invalid = 0
        for row in rows:
            names = re.split(r"[;；、\n]", row.get(owner) or "")
            if "华东师范大学" not in {n.strip() for n in names}:
                continue
            pub = publication_number(row.get(number) or "")
            if not re.fullmatch(r"CN\d{9}[BUS]", pub):
                invalid += 1
                continue
            title = row.get("专利名称") or row.get("发明名称") or ""
            proof = Evidence("grant_csv", path.as_uri(), excerpt=f"第 {rows.line_num} 行 {pub}",
                             title=title, inventors=row.get("发明人") or "")
            leads["publication", pub].add(proof)
        if invalid:
            warnings.append(f"{path.name} 学校记录中有 {invalid} 行不符合中国授权公告号格式")


class PatentPoolCollector(BaseCollector):
    def collect(self):
        root = getattr(self.ctx.db, "input_root", self.ctx.db.path.parent) / "patent-discovery"
        with closing(sqlite3.connect(self.ctx.db.path.as_uri() + "?mode=ro", uri=True)) as conn:
            leads, warnings = collect(conn, [], faculty=True)
        files = []
        for origin in ("ops", "library"):
            for folder in sorted((root / origin).glob("*")):
                self.ctx.heartbeat()
                if not (folder / "summary.json").is_file():
                    continue
                path = folder / "evidence.jsonl"
                try:
                    summary = json.loads((folder / "summary.json").read_text("utf8"))
                    if summary.get("warnings"):
                        self.ctx.log("warning", f"{folder} 存在采集警告，合并仅覆盖已识别号码")
                    with path.open(encoding="utf8") as stream:
                        for line in stream:
                            item = json.loads(line)
                            for proof in item["evidence"]:
                                leads[item["kind"], item["number"]].add(Evidence(**proof))
                    files.append(path)
                except (OSError, ValueError, KeyError, TypeError) as exc:
                    warnings.append(f"{path.name} 证据读取异常 {exc}")
        for path in sorted((root / "grant-inbox").glob("*.csv")):
            self.ctx.heartbeat()
            if path.is_symlink():
                continue
            try:
                read_grants(path, leads, warnings)
                files.append(path)
            except (OSError, ValueError, csv.Error) as exc:
                warnings.append(f"{path.name} 读取异常 {exc}")
        report(self.ctx, "pool", leads, warnings, files, faculty=True)
