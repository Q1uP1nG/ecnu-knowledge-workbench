"""Read-only audit of existing grants. python -m scripts.patent_quality [--online 5]."""
import argparse
import csv
import gzip
import json
import re
import sqlite3
import time
from collections import Counter, defaultdict
from contextlib import closing
from datetime import date, datetime
from pathlib import Path

import httpx
from lxml.etree import ParserError
from lxml.html import HTMLParser, fromstring

from app.export import csv_value
from app.patent_identity import cn_grant_number, patent_key, patent_lookup_keys
from app.patent_text import patent_text, suspect_fields
from app.patent_inventors import analyze_inventors
from scripts.patent_health import parse, same_application, url
from scripts.patent_incopat import clean
from scripts.patent_text_check import key, references

PUB = re.compile(r"CN[0-9]{9}[BUS]|US[0-9]{7,8}B[12]")
TYPES = {"B": "发明专利", "U": "实用新型", "S": "外观设计"}
REQUIRED = "专利名称 专利号 申请号 公开/公告号 申请日 公开/公告日 授权年份 专利类型 发明人 技术摘要 法律状态".split()


def snapshot(path):
    aliases = defaultdict(set)
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        for rid, alias in db.execute("SELECT record_id,key FROM patent_keys"):
            aliases[rid].add(alias)
        return [(code, json.loads(raw), primary, aliases[rid]) for rid, code, raw, primary in
                db.execute('SELECT id,record_code,"values",number_key FROM kb_patents ORDER BY id')]


def iso(value):
    try:
        return date.fromisoformat(clean(value)[:10]).isoformat()
    except ValueError:
        return ""


def local(code, v, primary, aliases):
    errors = [f + "缺失" for f in REQUIRED if not clean(v.get(f))]
    errors.extend(f + "文本异常" for f in sorted(suspect_fields(v)))
    names, uncertain = analyze_inventors(v.get("发明人"))
    if names != v.get("发明人"):
        errors.append("发明人中英文重复列名")
    if uncertain:
        errors.append("发明人拼音相同待核")
    pub, app, number = (str(v.get(f) or "") for f in ("公开/公告号", "申请号", "专利号"))
    start, end = iso(v.get("申请日")), iso(v.get("公开/公告日"))
    if (not start or not end or start > end or end > date.today().isoformat()
            or start != v.get("申请日") or end != v.get("公开/公告日")):
        errors.append("日期无效或顺序异常")
    if end and end[:4] != str(v.get("授权年份")):
        errors.append("授权年份不符")
    if v.get("成果编号") != code or not code:
        errors.append("成果编号不符")
    if v.get("法律状态") != "授权":
        errors.append("库内状态非授权")
    if not PUB.fullmatch(pub):
        errors.append("非支持的授权公告号")
    elif pub.startswith("CN"):
        expected = cn_grant_number(app, start)
        if not expected or app != "CN" + expected[2:] or number != expected:
            errors.append("申请号或专利号格式、校验位或主体不符")
        digits = {"B": {"1", "8"}, "U": {"2", "9"}, "S": {"3"}}
        if v.get("专利类型") != TYPES[pub[-1]] or app[6:7] not in digits[pub[-1]]:
            errors.append("专利类型与号码不符")
    elif (not re.fullmatch(r"US[0-9]{2}/[0-9]{3},[0-9]{3}", app)
          or number != pub[:-2] or v.get("专利类型") != "发明专利"):
        errors.append("美国专利编号或类型不符")
    required = set(patent_lookup_keys([patent_key("", number), patent_key("", app)]))
    if pub.startswith("CN"):
        required.add(patent_key("", pub))
    if primary != patent_key("", number) or not required <= aliases:
        errors.append("检索索引不完整")
    return errors


def norm(field, value):
    if field.endswith("日"):
        return iso(value)
    text = clean(patent_text(value))
    if field == "发明人":
        text = re.sub("[;、]", "|", text.casefold()).strip("|")
    return re.sub(r"\s+", "", text)


def compare(v, ref, missing, differences):
    for field, external in ref.items():
        if not clean(external):
            missing.add(field)
        elif field == "当前权利人":
            owners = {name.strip().casefold() for name in clean(external).split(";")}
            if not owners.intersection({"华东师范大学", "east china normal university"}):
                differences.append((field, "华东师范大学", external))
        else:
            value = "有效" if field == "专利有效性" else v.get(field)
            if norm(field, value) != norm(field, external):
                differences.append((field, value, external))


def incopat(row, pub):
    lang = "中文" if pub.startswith("CN") else "英文"
    return {"专利名称": row.get(f"标题({lang})"), "技术摘要": row.get(f"摘要({lang})"),
            "发明人": row.get("发明人"), "申请日": row.get("申请日"), "公开/公告日": row.get("公开(公告)日"),
            "专利类型": {"发明授权": "发明专利"}.get(row.get("专利类型"), row.get("专利类型")),
            "法律状态": row.get("当前法律状态"), "专利有效性": row.get("专利有效性"),
            "当前权利人": row.get("当前权利人")}


def google(raw, pub, app):
    doc = parse(raw, pub)
    if not same_application(doc["application"], app, pub):
        raise ValueError("申请号不一致或缺失")
    page = fromstring(raw, parser=HTMLParser(encoding="utf-8"))

    def texts(prop):
        return list(dict.fromkeys(node.text_content().strip()
                                  for node in page.xpath(f'//*[@itemprop="{prop}"]') if node.text_content().strip()))

    return {"专利名称": next(iter(texts("title")), ""), "公开/公告日": doc["date"],
            "发明人": "、".join(texts("inventor")),
            "技术摘要": re.sub("^Abstract", "", next(iter(texts("abstract")), "")).strip()}


def pages(data, numbers, limit, folder):
    result = {}
    for pub in numbers:
        for path in [data / "patent-325" / (pub + ".gz"), data / "patent-verify-20261217" / (pub + ".html.gz")]:
            if path.is_file():
                try:
                    result[pub] = (str(path), gzip.decompress(path.read_bytes()))
                except (OSError, EOFError):
                    result[pub] = ("存档损坏", None)
                break
    if limit:
        with httpx.Client(timeout=15, follow_redirects=False) as client:
            for i, pub in enumerate(numbers[:limit]):
                if i:
                    time.sleep(2)
                try:
                    response = client.get(url(pub))
                    if response.status_code != 200:
                        result[pub] = (f"HTTP {response.status_code}", None)
                        if response.status_code in (403, 429) or response.is_redirect:
                            break
                        continue
                    result[pub] = (url(pub), response.content)
                    (folder / (pub + ".html.gz")).write_bytes(gzip.compress(response.content))
                except httpx.HTTPError as exc:
                    result[pub] = (type(exc).__name__, None)
                    break
    return result


def difference_kind(field, local_value, external):
    a, b = norm(field, local_value), norm(field, external)
    if field == "发明人" and a != b and norm(field, analyze_inventors(external)[0]) == a:
        return "来源重复列出中英文姓名"
    if field == "专利名称" and a.casefold() == b.casefold():
        return "题名大小写差异"
    if "�" in b and b.replace("�", "") == a:
        return "来源含乱码"
    if field == "技术摘要" and re.sub(r"(?<=SEQ)\?ID\?NO|(?<=CCTCC)\?No", lambda m: m[0].replace("?", ""), b) == a:
        return "来源编号含问号"
    return "需核对原文"


def audit(records, refs, web):
    index = defaultdict(list)
    for pair, row, source in refs:
        index[pair].append((row, source))
    counts = {f: Counter(clean(v.get(f)) for _, v, _, _ in records)
              for f in ("专利号", "申请号", "公开/公告号")}
    for code, v, primary, aliases in records:
        pub, app = key(v.get("公开/公告号"), v.get("申请号"))
        errors = local(code, v, primary, aliases)
        errors.extend(f + "重复" for f, count in counts.items() if count[clean(v.get(f))] > 1)
        matches = index.get((pub, app), []) if pub and app else []
        missing, details = set(), []
        if not matches:
            missing.add("无双号匹配")
        for row, source in matches:
            changes = []
            compare(v, incopat(row, pub), missing, changes)
            details.extend((source, *change) for change in changes)
        web_source, raw = web.get(pub, ("未查询", None))
        status = "未查询" if pub not in web else "查询失败"
        if raw is not None:
            try:
                fields = google(raw, pub, app)
            except (ValueError, TypeError, SyntaxError, ParserError) as exc:
                status = "页面待核"
                details.append((web_source, "页面或双号", app, str(exc)))
            else:
                gaps, changes = set(), []
                compare(v, fields, gaps, changes)
                details.extend((web_source, *change) for change in changes)
                status = "差异" if changes else "部分可核" if gaps else "一致"
                if gaps:
                    status += "（缺" + "、".join(sorted(gaps)) + "）"
        verdict = "待复核" if errors or details else "导出证据不足" if missing else "导出比对通过"
        reasons = sorted({difference_kind(f, a, b) for _, f, a, b in details})
        yield [code, pub, app, v.get("专利号"), verdict, "、".join(errors), "、".join(sorted(missing)),
               "、".join(sorted({x[1] for x in details})), "；".join(s for _, s in matches), status, web_source,
               "、".join(reasons), "有" if clean(v.get("技术领域关键词")) else "缺"], details


def save(path, header, rows):
    with path.open("w", encoding="utf-8-sig", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow(header.split())
        for row in rows:
            writer.writerow([csv_value(x) for x in row])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=Path("data/workbench.sqlite3"))
    parser.add_argument("--folder", type=Path, help="incoPat 本地导出目录")
    parser.add_argument("--online", type=int, default=0, help="最多在线查询多少件，默认仅用已有材料")
    parser.add_argument("--code", action="append", help="只报告指定成果编号，可重复指定")
    args = parser.parse_args()
    if args.online < 0:
        parser.error("--online 必须非负")
    data = args.db.parent
    records = snapshot(args.db)
    wanted = set(args.code or [r[0] for r in records])
    if not wanted or wanted.difference(r[0] for r in records):
        parser.error("没有在库记录或指定编号不存在")
    folder = data / "reports" / datetime.now().strftime("专利质量_%Y%m%d_%H%M%S_%f")
    folder.mkdir(parents=True)
    numbers = list(dict.fromkeys(clean(v.get("公开/公告号")) for code, v, _, _ in records
                                 if code in wanted and PUB.fullmatch(clean(v.get("公开/公告号")))))
    refs = list(references(args.folder or data / "patent-health/incoPat"))
    results = audit(records, refs, pages(data, numbers, args.online, folder))
    rows, details = [], []
    for row, differences in results:
        if row[0] in wanted:
            rows.append(row)
            details.extend([*row[:3], *d] for d in differences)
    header = "编号 公告号 申请号 专利号 结论 库内问题 导出缺证 差异字段 incoPat来源 Google文本核对 Google来源 差异说明 技术关键词"
    save(folder / "逐件核验.csv", header, rows)
    save(folder / "待复核.csv", header, [r for r in rows if r[4] != "导出比对通过" or r[9] == "查询失败"])
    save(folder / "字段差异.csv", "编号 公告号 申请号 来源 字段 库中或期望值 来源值 分类",
         [r + [difference_kind(*r[-3:])] for r in details])
    save(folder / "优先核对.csv", header, [r for r in rows if r[5] or "需核对原文" in r[11]])
    summary = {"核验件数": len(rows), "库内异常件数": sum(bool(r[5]) for r in rows),
               "核验结论": Counter(r[4] for r in rows), "Google文本核对": Counter(r[9] for r in rows),
               "导出缺证": Counter(r[6] for r in rows if r[6]), "缺技术关键词": sum(r[-1] == "缺" for r in rows),
               "差异分类": Counter(difference_kind(*r[-3:]) for r in details),
               "说明": "按公告号和申请号对照本地导出快照。Google 只辅助核对著录文本。未实时认定法律状态。"}
    report = json.dumps(summary, ensure_ascii=False, indent=2)
    (folder / "摘要.json").write_text(report, encoding="utf-8")
    print(folder, report)


if __name__ == "__main__":
    main()
