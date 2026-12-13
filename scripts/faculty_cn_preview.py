"""Prepare a review queue from a faculty trial CSV, without writing to SQLite."""
import argparse
import csv
import json
import re
import unicodedata
from collections import Counter, defaultdict
from pathlib import Path
import sys

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    sys.stdout.reconfigure(encoding="utf-8")

from scripts.collect_faculty_publications import normalize, read_inventory

YEAR = r"((?:19|20)\d{2})"
BLOCK = re.compile(r"出版社|专著|教材编写|译者|译文|论文集|复印报刊资料|转载于|摘编于|专利号")
VENUE = r"([\u4e00-\u9fff][\u4e00-\u9fffA-Za-z·:()]{1,27})"


def parse_citation(raw):
    prefix, sep, rest = raw.partition(".")
    if sep and "[J]" in rest and re.fullmatch(r"[\s一-龥、，,;；*]+", prefix):
        prefix = re.sub(r"(?<=[一-龥]{2})\s+(?=[一-龥]{2,4}(?:\s|[，,、]|$))", "、", prefix.strip())
        raw = prefix + sep + rest
    text = re.sub(r"\s+", "", unicodedata.normalize("NFKC", raw)).replace("‚", ",")
    if BLOCK.search(text) or len(text) > 600:
        return
    text = re.sub(r"^(?:[Ø•◆※★]+|\(\d+\)|\[\d+\]|\d+[、.])", "", text)
    match = re.search(r"\[J\][.,。:]*《?" + VENUE + r"》?[,。.:]*" + YEAR, text, re.I)
    if match:
        before = text[:match.start()]
        authors, sep, title = re.match(r"^([^。.]*)([。.]?)(.*)$", before).groups()
        if not sep:
            title, authors = before, ""
        kind = "[J]"
    else:
        match = re.search(r"《([^《》]{6,140})》[.,。:—]*(?:发表于|刊于|载于|载)?《" + VENUE + r"》[.,。:]*" + YEAR, text)
        if not match:
            return
        authors, title = text[:match.start()], match[1]
        kind = "书名号"
    venue, year = match.groups()[-2:]
    tail = text[match.end():]
    issue = re.match(r"年?[,.:]?(?:\d{1,3}卷?[,.:]?)?(?:第([0-9]{1,2})期|\(([0-9]{1,2})\))", tail)
    number = str(int(issue[1] or issue[2])) if issue else ""
    if not number or not 1 <= int(number) <= 60:
        return
    if len(normalize(title)) < 7 or not re.search("[一-龥]{3}", title) or re.search("日报|周报|文摘|年鉴", venue):
        return
    authors = re.sub(r"[*#]", "", authors).strip(",:。、")
    names = [n.removesuffix("等") for n in re.split(r"[,、;&]", authors) if n != "等"]
    if not all(re.fullmatch(r"[一-龥]{2,4}|等", n) for n in names):
        names = []
    pages = re.match(r"[,.:](\d{1,5})[-–—](\d{1,5})", tail[issue.end():])
    page = "-".join(pages.groups()) if pages and int(pages[1]) <= int(pages[2]) else ""
    return title, venue, year, number, page, names, kind


def safe(value):
    return "'" + value if value.lstrip().startswith(("=", "+", "-", "@")) else value


def export(source, database, output):
    _, papers, _ = read_inventory(database, [])
    local = {normalize(w.title) for w in papers.values()}
    queue = defaultdict(list)
    with source.open(encoding="utf-8-sig", newline="") as stream:
        for row in csv.DictReader(stream):
            if row["状态"] != "no_candidate":
                continue
            parsed = parse_citation(row["引文"])
            if not parsed:
                continue
            title, venue, year, issue, page, names, kind = parsed
            key = normalize(title), venue, year, issue
            queue[key].append((row, title, page, names, kind))
    counts = Counter()
    with output.open("x", encoding="utf-8-sig", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow(["复核分组", "刊名", "年", "期", "题名", "页码", "原文署名", "明确署名教师",
                         "涉及档案", "序号", "原始引文"])
        for (title_key, venue, year, issue), entries in sorted(queue.items(), key=lambda p: p[0][1:]):
            signed = {row["教师"] for row, _, _, names, _ in entries if row["教师"] in names}
            pages = {e[2] for e in entries if e[2]}
            if title_key in local:
                label = "库内同题"
            elif len(pages) > 1:
                label = "页码冲突"
            elif len(signed) >= 2:
                label = "多名署名教师主页同题"
            elif signed:
                label = "有教师署名"
            else:
                label = "待核署名"
            counts[label] += 1
            writer.writerow([safe(s) for s in [
                label, venue, year, issue, entries[0][1], "/".join(sorted(pages)),
                " | ".join(sorted({", ".join(e[3]) for e in entries if e[3]})),
                "、".join(sorted(signed)), "、".join(sorted({e[0]["教师档案"] for e in entries})),
                "、".join(e[0]["序号"] for e in entries), "\n".join(e[0]["引文"] for e in entries)]])
    print(json.dumps(dict(lines=sum(map(len, queue.values())), groups=counts), ensure_ascii=False))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for arg in ("source", "database", "output"):
        parser.add_argument(arg, type=Path)
    args = parser.parse_args()
    export(args.source, args.database, args.output)
