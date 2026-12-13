"""Offline plan and reconciliation. Only the separate fetch command uses HTTP."""
import argparse
import os
from tempfile import NamedTemporaryFile
import csv
import hashlib
import json
import re
import sqlite3
import time
import unicodedata
from collections import Counter, defaultdict
from contextlib import closing
from pathlib import Path
import sys

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    sys.stdout.reconfigure(encoding="utf-8")
from urllib.parse import urlsplit

import httpx

from app.db import digest
from app.network import CheckedHTTPTransport, GuardedClient, checked_addresses, private_networks_for
from scripts.collect_faculty_publications import (
    HTTP_CONFIG, DOI, Discovery, doi_from, inventory_from_connection, normalize,
    split_citations,
)
from scripts.faculty_cn_preview import parse_citation, safe

from scripts.faculty_catalogues import rules, target, volume_conflict, parse_page


def cached(cache, url):
    return cache / (hashlib.sha256(url.encode()).hexdigest() + ".html")


def fetch(plan, cache, limit):
    """Reconstruct allowed URLs from the site configuration, never trust a CSV URL."""
    sites = rules()
    cache.mkdir(parents=True, exist_ok=True)
    stopped, log = set(), []
    with plan.open(encoding="utf-8-sig", newline="") as stream, GuardedClient(trust_env=False, transport=CheckedHTTPTransport(HTTP_CONFIG),
            timeout=12, follow_redirects=False, headers={"Accept-Encoding": "gzip"}) as client:
        discovery = Discovery(client)
        for row in csv.DictReader(stream):
            if len(log) >= limit:
                break
            venue = row["刊名"]
            year, issue, page = (int(row[k] or 0) for k in ("年份", "期号", "首页"))
            rule = sites.get(venue)
            url = target(rule, year, issue, page)
            if not url or url != row["网址"] or not 1900 <= year <= 2099 or not 0 <= page <= 99999:
                raise ValueError("任务与期刊配置不符")
            host = urlsplit(url).hostname
            file = cached(cache, url)
            if host in stopped or file.exists():
                continue
            if log:
                time.sleep(1)
            try:
                checked_addresses(host, 443, private_networks_for(host, HTTP_CONFIG))
                body = discovery.fetch(url, "cn_journal")
                if not parse_page(rule, venue, year, url, body):
                    raise ValueError("未识别目录或期刊元数据")
                with NamedTemporaryFile(dir=cache, delete=False) as dst:
                    dst.write(body)
                os.replace(dst.name, file)
                result = "已缓存"
            except (httpx.HTTPError, ValueError, OSError) as exc:
                if isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code in (401, 403, 429):
                    stopped.add(host)
                result = str(exc)
            log.append((url, result))
    return log


def load(db, source, ids):
    with closing(sqlite3.connect(db.resolve(strict=True).as_uri() + "?mode=ro", uri=True)) as conn:
        conn.execute("PRAGMA query_only=ON")
        conn.execute("BEGIN")
        if source:
            with source.open(encoding="utf-8-sig", newline="") as stream:
                rows = [r for r in csv.DictReader(stream) if r["状态"] == "no_candidate"]
            ids = sorted({int(r["教师档案"]) for r in rows})
        elif not ids:
            ids = [i for i, in conn.execute("SELECT id FROM kb_faculty ORDER BY id")]
        profiles, papers, keys = inventory_from_connection(conn, ids)
        blocked = {k for k, in conn.execute("SELECT key FROM record_tombstones WHERE kind='papers'")}
        blocked.update(k for k, in conn.execute("SELECT key FROM paper_doi_conflicts"))
    people = {i: (name, url, linked, excluded) for i, name, url, _, linked, excluded in profiles}
    if not source:
        rows = [{"教师档案": str(i), "教师": name, "序号": str(n), "引文": c}
                for i, name, _, text, _, _ in profiles for n, c in split_citations(text)]
    return people, papers, keys, blocked, rows


def write_csv(folder, name, header, rows):
    with (folder / name).open("x", encoding="utf-8-sig", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow(header.split())
        for row in rows:
            writer.writerow(safe(str(v)) for v in row)


def plan(db, folder, cache, source=None, ids=None):
    people, papers, keys, blocked, rows = load(db, source, ids)
    sites = rules()
    titles, groups, identities = defaultdict(set), defaultdict(list), defaultdict(set)
    for ident, work in papers.items():
        titles[normalize(work.title)].add(ident)
    details, suggestions, manual = [], [], []
    pending_dois = defaultdict(list)
    tasks, pages = {}, {}

    def detail(row, status, evidence="", relation=""):
        fid = int(row["教师档案"])
        details.append((row["序号"], fid, row["教师"], status, evidence, relation, people[fid][1], row["引文"]))

    for row in rows:
        raw = row["引文"]
        if people[int(row["教师档案"])][0] != row["教师"]:
            detail(row, "档案姓名不一致")
            continue
        dois = {doi_from(v) for v in DOI.findall(raw)} - {None}
        parsed = parse_citation(raw)
        if not parsed:
            if not dois:
                detail(row, "未解析或非期刊")
            elif len(dois) > 1 or dois & blocked:
                detail(row, "删除或标识冲突", " ".join(sorted(dois)))
            else:
                doi = next(iter(dois))
                if keys.get(doi):
                    detail(row, "库内标识待核", ",".join(map(str, sorted(keys[doi]))))
                else:
                    pending_dois[doi].append(row)
                    detail(row, "标识待核", doi)
            continue
        title, venue, year, issue, span, authors, _ = parsed
        key = normalize(title), venue, int(year), int(issue)
        for doi in dois:
            identities[doi].add(key)
        groups[key].append((row, title, span, authors, dois))

    for (title, venue, year, issue), group in sorted(groups.items()):
        spans = {e[2] for e in group if e[2]}
        dois = set().union(*(e[4] for e in group))
        candidates = set(titles.get(title, ()))
        for doi in dois:
            candidates.update(keys.get(doi, ()))
        rule = sites.get(venue)
        page = int(next(iter(spans)).split("-")[0]) if spans and rule and rule["type"] == "article" else 0
        url = target(rule, year, issue, page)
        work, reason = None, ""
        if volume_conflict(rule, year, group):
            reason = "卷年冲突"
        elif blocked.intersection(dois | {"cnki:title:" + digest(title)}):
            reason = "删除或标识冲突"
        elif len(spans) > 1 or len(dois) > 1 or any(len(identities[d]) > 1 for d in dois):
            reason = "页码或标识冲突"
        elif candidates:
            if len(candidates) == 1:
                w = papers[next(iter(candidates))]
                if (normalize(w.title) == title and w.year == year and normalize(w.venue) == normalize(venue)
                        and (not dois or w.doi in dois) and w.doi not in blocked):
                    work = w
            if not work:
                reason = "库内候选待核"
        elif url:
            file = cached(cache, url)
            if not file.exists():
                tasks.setdefault(url, [venue, year, issue, page or "", url, 0])[-1] += 1
                reason = "待查官网"
            else:
                if url not in pages:
                    pages[url] = parse_page(rule, venue, year, url, file.read_bytes())
                hits = [w for w in pages[url] if normalize(w.title) == title]
                if len(hits) == 1:
                    w = hits[0]
                    if (not dois or w.doi in dois) and w.doi not in blocked and not keys.get(w.doi):
                        work = w
                    else:
                        reason = "官网标识待核"
                elif not pages[url]:
                    reason = "缓存解析失败"
                else:
                    reason = "官网同题冲突" if hits else "目录未命中"
        else:
            reason = "缺少官网定位规则"
        if reason in ("缺少官网定位规则", "目录未命中") and dois:
            pending_dois[next(iter(dois))].extend(e[0] for e in group)
            reason = "标识待核"
        elif reason in ("缺少官网定位规则", "目录未命中"):
            manual.append((venue, year, issue, group[0][1], next(iter(dois), ""), reason, len(group)))
        if work and not work.local_id:
            suggestions.append((venue, year, issue, work.title, "、".join(work.authors), work.doi or "", work.url))
        for row, _, _, authors, _ in group:
            if not work:
                detail(row, reason, url)
                continue
            name, _, linked, excluded = people[int(row["教师档案"])]
            if work.local_id in excluded:
                relation = "人工排除"
            elif work.local_id in linked:
                relation = "已有关系"
            elif name in authors and name in work.authors:
                relation = "双侧署名待确认"
            else:
                relation = "待核署名"
            detail(row, "库内题录" if work.local_id else "官网候选", work.local_id or work.url, relation)

    folder.mkdir(parents=True, exist_ok=False)
    write_csv(folder, "引文明细.csv", "序号 档案 教师 状态 依据 关联判断 主页 原文", details)
    write_csv(folder, "官网任务.csv", "刊名 年份 期号 首页 网址 涉及题名数", sorted(tasks.values(), key=lambda t: -t[-1]))
    write_csv(folder, "待核题录.csv", "刊名 年份 期号 题名 作者 DOI 来源", suggestions)
    write_csv(folder, "知网备查.csv", "刊名 年份 期号 题名 DOI 原因 引文数", sorted(manual))
    write_csv(folder, "DOI待核.csv", "DOI 引文数 档案及序号",
              [(doi, len(items), "、".join(f"{r['教师档案']}/{r['序号']}" for r in items))
               for doi, items in sorted(pending_dois.items())])
    return {"引文": len(details), "分组": len(groups), "官网请求计划": len(tasks), "官网候选": len(suggestions),
            "知网备查": len(manual), "DOI待核": len(pending_dois), "状态": Counter(row[3] for row in details)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    preview = commands.add_parser("plan", help="离线规划或用本地缓存复核")
    preview.add_argument("--db", required=True, type=Path)
    preview.add_argument("--out", required=True, type=Path)
    selection = preview.add_mutually_exclusive_group()
    selection.add_argument("--source", type=Path, help="第二轮 full.csv，仅处理 no_candidate")
    selection.add_argument("--faculty-id", type=int, action="append")
    download = commands.add_parser("fetch", help="显式联网，仅缓存指定批次的期刊页面")
    download.add_argument("--tasks", required=True, type=Path)
    download.add_argument("--limit", required=True, type=int)
    for command in (preview, download):
        command.add_argument("--cache", type=Path, required=True)
    args = parser.parse_args()
    if args.command == "plan":
        result = plan(args.db, args.out, args.cache, args.source, args.faculty_id)
    elif args.limit > 0:
        result = fetch(args.tasks, args.cache, args.limit)
    else:
        parser.error("--limit 必须是正整数")
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
