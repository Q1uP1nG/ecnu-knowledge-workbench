import csv
import json
from collections import Counter, defaultdict
from dataclasses import asdict, astuple
from datetime import datetime

from .export import csv_value


def write_report(out, sources, classify, warnings, faculty, bulletins, expected=None):
    publications = sum(kind == "publication" and any(p.source == "bulletin" for p in items)
                       for (kind, _), items in sources.items())
    if expected is not None and publications != expected:
        warnings.append(f"简报预计 {expected} 个授权公告号，实际识别 {publications} 个，需核对原件")
    folder = out / datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    folder.mkdir(parents=True)
    totals, breakdown = Counter(), defaultdict(Counter)
    with (folder / "review.csv").open("x", encoding="utf-8-sig", newline="") as report, \
            (folder / "queue.jsonl").open("x", encoding="utf-8") as queue, \
            (folder / "evidence.jsonl").open("x", encoding="utf-8") as evidence:
        writer = csv.writer(report)
        writer.writerow(["处理结果", "号码类别", "号码", "匹配成果编号", "来源", "证据条数", "师资编号",
                         "首条出处", "页码", "原文片段", "标题线索", "发明人线索", "院系线索"])
        for (kind, number), proof in sorted(sources.items()):
            state, codes = classify(kind, number)
            totals[state] += 1
            origins = sorted({item.source for item in proof})
            for origin in origins:
                breakdown[f"{origin}.{kind}"][state] += 1
            items = sorted(proof, key=astuple)
            first = next((item for item in items if item.unit), items[0])
            faculty_codes = sorted({item.faculty_code for item in items if item.faculty_code})
            row = [state, kind, number, ",".join(codes), ",".join(origins), len(items),
                   ",".join(faculty_codes), first.location, first.page or "", first.excerpt,
                   first.title, first.inventors, first.unit]
            writer.writerow([csv_value(value) for value in row])
            lookup = {"kind": kind, "number": number, "jurisdiction": number[:2]}
            details = dict(lookup, state=state, records=codes, evidence=[asdict(item) for item in items])
            print(json.dumps(details, ensure_ascii=False), file=evidence)
            if state == "candidate":
                print(json.dumps(lookup), file=queue)
    summary = {"faculty": faculty, "bulletins": [str(p) for p in bulletins], "unique": len(sources),
               "counts": totals, "by_source": breakdown, "expected_publications": expected,
               "bulletin_publications": publications, "warnings": warnings}
    (folder / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    return folder, summary
