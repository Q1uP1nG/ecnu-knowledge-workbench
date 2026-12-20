"""Read-only patent health audit. Fetch public publication pages, never mutate workbench records."""
import argparse
import csv
import gzip
import json
import os
import re
import sqlite3
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from threading import Event, Lock
from urllib.parse import urlsplit

import httpx
from lxml.html import HTMLParser, fromstring

ROOT = Path(__file__).resolve().parents[1]
NUMBER = re.compile(r"CN\d{9}[BUS]|US\d{7,8}B[12]")


def read_records(db):
    with closing(sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
        conn.execute("PRAGMA query_only=ON")
        conn.execute("BEGIN")
        return [(code, json.loads(raw)) for code, raw in conn.execute(
            'SELECT record_code,"values" FROM kb_patents ORDER BY id')]


def url(n):
    return f"https://patents.google.com/patent/{n}/" + ("zh" if n.startswith("CN") else "en")


def parse(raw, n):
    page = fromstring(raw, parser=HTMLParser(encoding="utf-8"))

    def texts(key, tag="*"):
        values = [" ".join(el.text_content().split()) for el in page.xpath(f'//{tag}[@itemprop="{key}"]')]
        return list(dict.fromkeys(filter(None, values)))

    def first(key):
        return next(iter(texts(key)), "")

    if first("publicationNumber") != n:
        raise ValueError("公告号不匹配")
    return dict(number=n, application=first("applicationNumber"), status=first("status"),
                owners=texts("assigneeCurrent", "dd"), original=texts("assigneeOriginal", "dd"),
                events=texts("legalEvents", "tr"), date=first("publicationDate"))


def stamp(epoch):
    return datetime.fromtimestamp(epoch, timezone.utc).astimezone().isoformat(timespec="seconds")


def acquire(data, cache, numbers, days):
    stop = Event()
    lock = Lock()
    next_request = 0
    stats = Counter()

    def fetch(n):
        nonlocal next_request
        path = cache / (n + ".json")
        for file in (path, data / "patent-325" / (n + ".gz"),
                     data / "patent-verify-20261217" / (n + ".html.gz")):
            if not file.is_file() or time.time() - file.stat().st_mtime > days * 86400:
                continue
            try:
                if file == path:
                    doc = json.loads(file.read_text("utf8"))
                    if doc.get("number") == n and doc.get("checked") and not doc.get("error"):
                        return "cached"
                    continue
                doc = parse(gzip.decompress(file.read_bytes()), n)
                doc["checked"] = stamp(file.stat().st_mtime)
                path.write_text(json.dumps(doc, ensure_ascii=False), "utf8")
                os.utime(path, (file.stat().st_mtime, file.stat().st_mtime))
                return "local"
            except (ValueError, OSError, EOFError):
                continue
        error = ""
        for attempt in range(2):
            with lock:
                if stop.wait(max(0, next_request - time.monotonic())):
                    return "paused"
                next_request = time.monotonic() + .35
            try:
                r = client.get(url(n))
                error = f"HTTP {r.status_code}"
                if r.status_code in (403, 429) or urlsplit(r.headers.get("location", "")).path.startswith("/sorry"):
                    stop.set()
                    error = "来源限制访问"
                    break
                if r.status_code == 200:
                    doc = parse(r.content, n)
                    doc["checked"] = stamp(time.time())
                    path.write_text(json.dumps(doc, ensure_ascii=False), "utf8")
                    return "fresh"
                if r.status_code < 500:
                    break
            except httpx.HTTPError as exc:
                error = type(exc).__name__
            except ValueError as exc:
                error = str(exc)
                break
            if attempt == 0:
                stop.wait(2)
        path.write_text(json.dumps(dict(number=n, error=error, checked=stamp(time.time()))), "utf8")
        return "error"

    with httpx.Client(timeout=14, follow_redirects=False) as client, ThreadPoolExecutor(5) as pool:
        for i, result in enumerate(pool.map(fetch, numbers), 1):
            stats[result] += 1
            if i % 200 == 0 and not stop.is_set():
                print(i, stats, flush=True)
    print(stats, flush=True)


SCHOOL = {"华东师范大学", "East China Normal University", "EAST CHINA NORMAL UNIV"}
OK = "来源显示有效且学校持有"
TRANSFER = "有效但当前权利人未见学校"
INVALID = "疑似失效或撤回"
OLD = "仅历史快照，待复核"


def snapshots(db):
    result, notices = {}, []
    with closing(sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
        conn.execute("PRAGMA query_only=ON")
        for source, link, blob, seen in conn.execute(
            "SELECT source_id,url,content_gzip,last_seen_at FROM raw_snapshots WHERE http_status=200 "
            "AND source_id IN ('ecnu_lens_patents','ecnu_kjc_transfer') ORDER BY last_seen_at"):
            raw = gzip.decompress(blob)
            if source == "ecnu_kjc_transfer":
                if b"<html" in raw.lower():
                    html = fromstring(raw, parser=HTMLParser(encoding="utf-8"))
                    title = html.xpath("string(//title)")
                    if re.search("转让|赋权", title):
                        notices.append((re.sub(r"\s", "", html.text_content()), link))
                continue
            for p in json.loads(raw).get("data", []):
                n = "".join(str(p.get(k) or "") for k in ("jurisdiction", "doc_number", "kind"))
                result[n] = (p.get("legal_status", {}).get("patent_status", ""),
                             p.get("biblio", {}).get("application_number", ""), seen)
    return result, notices


def eureka(file, n):
    page = fromstring(gzip.decompress(file.read_bytes()), parser=HTMLParser(encoding="utf-8"))
    text = " ".join(" ".join(page.itertext()).split())
    state = re.search(r"\b" + n + r" (Active|Inactive) ", text)
    app = re.search(r"Application Number (CN\d{12}\.[\dX]) ", text)
    owner = re.search(r"Current Assignee / Owner (.+?) →", text)
    if state and app and owner:
        return dict(number=n, application=app[1], status=state[1], owners=[owner[1]],
                    checked=stamp(file.stat().st_mtime))


def same_application(a, b, n):
    if not a or not b:
        return False
    if n.startswith("US"):
        clean = lambda value: re.sub(r"[/,\s]", "", value.upper()).removeprefix("US")
        return bool(re.fullmatch(r"\d{8}", clean(a))) and clean(a) == clean(b)
    from scripts.patent_lookup import application_id
    return bool(application_id(a)) and application_id(a) == application_id(b)


def classify(doc, n, app):
    if not doc or doc.get("error"):
        return OLD
    if doc.get("number") != n or not same_application(doc.get("application"), app, n):
        return "号码不一致或缺失"
    status = doc.get("status", "")
    if status.startswith(("Expired", "Withdrawn", "Inactive", "Revoked", "Ceased", "Abandoned")):
        return INVALID
    if status != "Active" or any(re.search(r"\b(CF01|CX01|EXP|LAPS|MM4A|FPAYEX)\b", e[:25])
                                 for e in doc.get("events", [])):
        return "状态或法律事件待核"
    if not doc.get("owners"):
        return "缺少当前权利人"
    return OK if SCHOOL.intersection(doc["owners"]) else TRANSFER


def recent(file, days):
    return file.is_file() and 0 <= time.time() - file.stat().st_mtime <= days * 86400


def evidence(data, n, days):
    cache = data / "patent-health/cache" / (n + ".json")
    doc, secondary, error = {}, {}, ""
    if recent(cache, days):
        doc = json.loads(cache.read_text("utf8"))
        if datetime.fromisoformat(doc["checked"]).timestamp() < time.time() - days * 86400:
            doc = {}
        error = doc.get("error", "")
    if not doc or error:
        for path in sorted(data.glob("patent-discovery/*/publications/" + n + ".json"), reverse=True):
            if recent(path, days):
                old = json.loads(path.read_text("utf8"))
                if old.get("publication") == n and old.get("status"):
                    doc = dict(old, number=n, owners=old.get("current", []), checked=stamp(path.stat().st_mtime))
                    break
    file = data / "patent-325" / (n + ".eureka")
    if recent(file, days):
        secondary = eureka(file, n) or {}
    return doc, secondary, error


def assess(data, values, days, lens, notices):
    n, app = values.get("公开/公告号") or "", values.get("申请号") or ""
    title = re.sub(r"\s", "", values.get("专利名称") or "")
    hint = next((link for text, link in notices if len(title) >= 6 and title in text), "")
    old, old_app, seen = lens.get(n, ("", "", ""))
    row = {"核验结果": "", "核验依据": "", "证据时间": "", "来源状态": "", "当前权利人": "",
           "转让或终止事件": "", "文献链接": "", "Lens历史状态": old, "Lens快照时间": seen,
           "同名转让或赋权公示（仅线索）": hint, "查询异常": ""}
    if not NUMBER.fullmatch(n):
        if re.fullmatch(r"[A-Z]{2}\d+A\d?", n):
            row["核验结果"] = "申请已公开，待查授权"
        elif n:
            row["核验结果"] = "暂不支持该文献编号"
        else:
            row["核验结果"] = "缺公告号" if app or values.get("专利号") else "无可用编号"
        return row
    doc, extra, error = evidence(data, n, days)
    row["查询异常"] = error
    row["文献链接"] = url(n)
    if old and not same_application("CN" + str(old_app).removeprefix("CN"), app, n):
        row["Lens历史状态"] = "快照申请号待核"
    result = classify(doc, n, app)
    source = "Google Patents"
    if extra:
        other = classify(extra, n, app)
        if result in {OLD, "缺少当前权利人"} and other == OK:
            doc, source, result = extra, "智慧芽存档", OK
            row["文献链接"] = "https://eureka.patsnap.com/patent/" + n
        elif result == OK and other == TRANSFER and len(doc["owners"]) > 1:
            row["查询异常"] = "智慧芽仅列首位，Google列学校为共同权利人"
        elif result != other and other != "缺少当前权利人":
            result = "来源结论不一致"
    if result == OLD:
        row["核验结果"] = ("历史状态异常待核" if old and row["Lens历史状态"] != "ACTIVE"
                           else OLD if old else "无状态证据")
        row["核验依据"] = "Lens旧快照" if old else ""
        return row
    events = [e for e in doc.get("events", []) if re.search(r"\b(TR01|CF01|CX01|MM4A|EXP|LAPS)\b", e[:25])]
    row.update(核验结果=result, 核验依据=source, 证据时间=doc.get("checked", ""),
               来源状态=doc.get("status", ""), 当前权利人="、".join(doc.get("owners", [])),
               转让或终止事件=" | ".join(events))
    return row


def report(db, rows, days):
    from app.export import csv_value
    from scripts.patent_incopat import receipts
    verified = receipts(db.resolve().parent / "patent-health/incoPat")
    folder = db.resolve().parent / "patent-health" / datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    folder.mkdir(parents=True)
    lens, notices = snapshots(db)
    output = []
    for code, v in rows:
        row = {"编号": code, **{k: v.get(k) or "" for k in
               ("专利名称", "专利类型", "专利号", "申请号", "公开/公告号", "授权年份", "法律状态")}}
        row.update(assess(db.resolve().parent, v, days, lens, notices))
        proof = verified.get((row["公开/公告号"], row["申请号"]))
        if (proof and proof["原编号"] == code and proof["处理"] in ("保留", "补齐授权")
                and proof["专利有效性"] == "有效" and proof["当前法律状态"] == "授权"
                and "华东师范大学" in {s.strip() for s in re.split("[;,、；]", proof["当前权利人"])}
                and 0 <= (datetime.now().date() - datetime.fromisoformat(proof["导出日期"]).date()).days < days
                and row["核验依据"] in ("", "Lens旧快照")):
            row.update(核验结果=OK, 核验依据="incoPat", 证据时间=proof["导出日期"],
                       来源状态="有效 / 授权", 当前权利人=proof["当前权利人"],
                       转让或终止事件=proof["转移链"], 文献链接=proof["来源行"])
        output.append(row)
    counts = Counter(r["核验结果"] for r in output)
    for name, selected in [
        ("全库核验", output),
        ("状态与权属异常", [r for r in output if r["核验结果"] in (INVALID, TRANSFER)]),
        ("重点复核", [r for r in output if r["核验结果"] not in (OK, OLD, "缺公告号", "无可用编号")
                    or r["同名转让或赋权公示（仅线索）"]]),
        ("待补查", [r for r in output if r["核验依据"] in ("", "Lens旧快照")])]:
        with (folder / (name + ".csv")).open("w", newline="", encoding="utf-8-sig") as stream:
            writer = csv.writer(stream)
            if output:
                writer.writerow(output[0].keys())
            for r in selected:
                writer.writerow([csv_value(v) for v in r.values()])
    summary = {"total": len(rows), "days": days, "results": counts,
               "evidence": Counter(r["核验依据"] or "缺失" for r in output),
               "errors": Counter(r["查询异常"] for r in output if r["查询异常"])}
    (folder / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), "utf8")
    print(folder, summary)
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=Path(os.getenv("KB_DB_PATH") or ROOT / "data/workbench.sqlite3"))
    parser.add_argument("--cache-days", type=int, default=7)
    parser.add_argument("--offline", action="store_true", help="仅用已有核验记录，禁止发起网络请求")
    args = parser.parse_args()
    if args.cache_days < 0:
        parser.error("--cache-days 不能为负数")
    data = args.db.resolve().parent
    rows = read_records(args.db)
    out = data / "patent-health"
    cache = out / "cache"
    cache.mkdir(parents=True, exist_ok=True)
    numbers = sorted({v.get("公开/公告号") for _, v in rows if NUMBER.fullmatch(v.get("公开/公告号") or "")})
    print(len(rows), len(numbers), flush=True)
    if not args.offline:
        acquire(data, cache, numbers, args.cache_days)
    report(args.db, rows, args.cache_days)


if __name__ == "__main__":
    main()
