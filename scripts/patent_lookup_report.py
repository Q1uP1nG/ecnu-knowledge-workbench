"""Join cached publication pages to the original queue without changing the workbench."""
import argparse
import csv
import json
import re
import sqlite3
from collections import Counter, defaultdict
from contextlib import closing
from pathlib import Path

from app.collectors.patent_discovery import index
from app.db import ROOT
from app.export import csv_value
from scripts.patent_lookup import application_id


SCHOOL = {"East China Normal University", "华东师范大学"}


def classify(doc, lookup, us_apps):
    pub = doc["publication"]
    app = application_id(doc["application"])
    status = doc["status"]
    if status.startswith(("Expired", "Withdrawn", "Ceased", "Abandoned", "Revoked")):
        return "失效或撤回"
    if status == "Pending":
        return "申请中"
    if status != "Active" or not re.fullmatch(r"(?:CN\d+[BCSUY]|US\d+B[12]|EP\d+B\d)", pub):
        return "状态待核"
    if not doc["current"]:
        return "当前权属待核"
    if not SCHOOL.intersection(doc["current"]):
        return "当前权利人未匹配学校"
    if pub.startswith("CN") and not app:
        return "号码待核"
    states = [lookup("publication", pub)[0]]
    if app:
        states.append(lookup("application", app)[0])
    if pub.startswith("US") and doc["application"].removeprefix("US") in us_apps:
        states.append("existing")
    if "blocked" in states:
        return "本地已拦截"
    if "existing" in states:
        return "本地已收录"
    if "review" in states:
        return "号码待核"
    return "待复核新增"


def report(folder, db):
    tasks = [json.loads(line) for line in (folder / "queue.jsonl").read_text(encoding="utf8").splitlines()]
    evidence = {r["number"]: r["evidence"] for r in
                map(json.loads, (folder / "evidence.jsonl").read_text(encoding="utf8").splitlines())}
    documents, by_app = {}, defaultdict(list)
    for path in sorted((folder / "publications").glob("*.json")):
        doc = json.loads(path.read_text(encoding="utf8"))
        if doc.get("publication") != path.stem:
            continue
        documents[path.stem] = doc
        if app := application_id(doc["application"]):
            by_app[app].append(doc)
    with closing(sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
        conn.execute("BEGIN")
        lookup = index(conn)
        us_apps = {str(json.loads(row[0]).get(k) or "").removeprefix("US")
                   for row in conn.execute('SELECT "values" FROM kb_patents') for k in ("申请号", "专利号")}

    counts, results, unique, candidates, unresolved = defaultdict(Counter), [], {}, {}, []
    for task in tasks:
        num, kind = task["number"], task["kind"]
        proof = evidence[num]
        labels = {"bulletin": "简报", "faculty": "教师主页", "ops": "EPO OPS", "grant_csv": "授权公告清单"}
        origin = "、".join(sorted({labels.get(item["source"], item["source"]) for item in proof}))
        record = documents.get(num)
        if kind == "application":
            matches = by_app.get(num, [])
            record = max(matches, key=lambda r: (not r["publication"].endswith("A"), r["date"]), default=None)
        if record:
            state = classify(record, lookup, us_apps)
            pub = record["publication"]
            unique[pub] = state
        else:
            state = "未取得精确匹配"
            record, pub = {}, ""
            if num.endswith("B") and (alt := documents.get(num[:-1] + "C")):
                if alt["title"] and any(alt["title"] in p["excerpt"] for p in proof):
                    state, record, pub = "后缀不符待核", alt, alt["publication"]
        counts[kind][state] += 1
        if state == "未取得精确匹配":
            unresolved.append(task)
        row = [num, origin, state, pub, record.get("application"), record.get("title"),
               record.get("status"), "、".join(record.get("current", [])), "、".join(record.get("original", [])),
               record.get("date"), record.get("url")]
        results.append(row)
        if state == "待复核新增":
            candidates[pub] = row
    for filename, rows in (("lookup.csv", results), ("candidates.csv", candidates.values())):
        with (folder / filename).open("w", encoding="utf-8-sig", newline="") as stream:
            writer = csv.writer(stream)
            writer.writerow(["查询号", "来源", "判定", "公告或公开号", "源申请号", "标题", "页面状态",
                             "当前权利人", "原始权利人", "文献日期", "原页"])
            writer.writerows([csv_value(value) for value in row] for row in rows)
    with (folder / "unresolved.jsonl").open("w", encoding="utf8") as file:
        for task in unresolved:
            print(json.dumps(task), file=file)
    summary = {"tasks": counts, "exact_publications": Counter(unique.values()),
               "candidate_regions": Counter(p[:2] for p in candidates)}
    payload = json.dumps(summary, ensure_ascii=False, indent=2)
    (folder / "lookup.json").write_text(payload, encoding="utf8")
    print(payload)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path)
    parser.add_argument("--db", type=Path, default=ROOT / "data/workbench.sqlite3")
    args = parser.parse_args()
    report(args.folder, args.db)
