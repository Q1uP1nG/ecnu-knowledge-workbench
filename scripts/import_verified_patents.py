"""Verify the saved public grant pages against a candidate list before insert-only import."""
import argparse
import csv
import gzip
import json
import re
from pathlib import Path

from bs4 import BeautifulSoup
from sqlalchemy import select
from sqlalchemy.dialects.sqlite import insert

from app.db import Database, records, sources, request_refresh
from app.patent_documents import publication_document, patent_date
from app.patent_identity import patent_key, cn_grant_number
from app.patent_inventors import clean_inventors
from app.store import Entry, upsert_entry
from scripts.patent_lookup import application_id, bibliography_text, parse_publication
from scripts.patent_lookup_report import SCHOOL

SOURCE = "ecnu_verified_patents"
NUMBER = re.compile(r"CN\d{9}[BUS]|US\d{7,8}B[12]")


def verified_entry(row, html, cover, excerpts):
    number = row["公告或公开号"]
    country = number[:2]
    doc = parse_publication(html, number)
    if doc.get("error") or doc["application"] != row["源申请号"] or doc["title"] != row["标题"]:
        raise ValueError("文献号码、申请号或题名不一致")
    if doc["status"] != "Active" or not SCHOOL.intersection(doc["current"]):
        raise ValueError("状态或权属不符：" + doc["status"] + " / " + "、".join(doc["current"]))
    page = BeautifulSoup(html, "lxml")
    events = [t.get_text(" ", strip=True) for t in page.select("tr[itemprop=legalEvents]")]
    filing = page.select_one("time[itemprop=filingDate]")
    applied = patent_date(filing.text) if filing else ""
    published = patent_date(doc["date"])
    if not applied or not published or applied > published or not doc["inventors"]:
        raise ValueError("缺少日期或署名")
    if not any("Application granted" in tag.text for tag in page.select('dd[itemprop=events]')):
        raise ValueError("未见授权事件")
    if any(re.search(r"\b(?:CF01|CX01|EXP|LAPS|FPAYEX|FP|MM4A)\b", t[:22]) for t in events):
        raise ValueError("需复核终止事件")
    transfers = [t for t in events if " TR01 " in t and "Patentee after" in t]
    if transfers and not re.search(r"Patentee after\s*:\s*East China Normal University\b", max(transfers), re.I):
        raise ValueError("最新转让事件不匹配学校")
    compact = re.sub(r"[\s,]", "", cover.upper())
    if cover:
        if number not in compact and "US0" + number[2:] not in compact:
            raise ValueError("公报首页未识别到公告号")
    elif not any(number in text and sum(name in text for name in doc["inventors"]) >= 2 for text in excerpts):
        raise ValueError("缺少公报或教师主页佐证")
    if country == "CN":
        application = application_id(doc["application"])
        patent = cn_grant_number(application)
        if (not patent or application[6] != {"B": "1", "U": "2", "S": "3"}[number[-1]]
                or not any(" GR01 " in t for t in events) or (cover and "华东师范大学" not in compact)):
            raise ValueError("国内授权或申请号校验失败")
    else:
        application, patent = doc["application"], number.removesuffix("B2").removesuffix("B1")
        if (not re.fullmatch(r"US\d{2}/\d{3},\d{3}", application)
                or not any(" STCF " in t for t in events)
                or not any(re.search(r"Owner name\s*:\s*East China Normal University\b", t, re.I) for t in events)):
            raise ValueError("美国授权或权属事件待核")
    publication = publication_document(number, pub_date=published)
    abstract = page.select_one("[itemprop=abstract]")
    codes = dict.fromkeys(t.text.strip() for t in page.select("[itemprop=Code]") if "/" in t.text)
    values = {"专利名称": doc["title"], "专利号": patent, "申请号": application,
              "专利类型": {"U": "实用新型", "S": "外观设计"}.get(number[-1], "发明专利"),
              "发明人": clean_inventors("、".join(doc["inventors"])), "申请日": applied, "公开/公告号": number,
              "公开/公告日": published, "授权年份": int(published[:4]), "法律状态": "授权",
              "技术摘要": bibliography_text(abstract).removeprefix("Abstract").strip() if abstract else "",
              "技术领域关键词": "、".join(list(codes)[:8])}
    url = f"https://patents.google.com/patent/{number}/" + ("zh" if country == "CN" else "en")
    return Entry("patents", patent_key("", patent), values, url, evidence_date=published,
                 patent_documents=(publication,), patent_application_jurisdiction=country)


def verify(folder, archive):
    evidence = {r["number"]: r["evidence"] for r in
                map(json.loads, (folder / "evidence.jsonl").read_text(encoding="utf8").splitlines())}
    entries, rejected = {}, {}
    with (folder / "candidates.csv").open(encoding="utf-8-sig") as stream:
        for row in csv.DictReader(stream):
            n = row["公告或公开号"]
            if not NUMBER.fullmatch(n) or n in entries or n in rejected:
                raise ValueError("公告号异常或重复")
            html = gzip.decompress((archive / (n + ".html.gz")).read_bytes())
            text = archive / (n + ".txt")
            excerpts = [item["excerpt"] for item in evidence[row["查询号"]] if item["source"] == "faculty"]
            try:
                entries[n] = verified_entry(row, html, text.read_text("utf8") if text.exists() else "", excerpts)
            except ValueError as exc:
                rejected[n] = str(exc)
    return entries, rejected


def ingest(db, entries, expected=None):
    table = records["patents"]
    result = {}
    with db.write() as conn:
        conn.execute(insert(sources).values(id=SOURCE, label="华东师大专利 · 公开文献核验",
                                           cron="0 0 1 1 *", enabled=False).on_conflict_do_nothing())
        for n, entry in entries.items():
            with conn.begin_nested() as savepoint:
                action, rid = upsert_entry(conn, SOURCE, entry, return_id=True)
                if action != "inserted":
                    savepoint.rollback()
                    continue
                stored = conn.execute(select(table).where(table.c.id == rid)).mappings().one()
                if any(stored["values"].get(k) != entry.values[k] for k in ("申请号", "专利号", "公开/公告号")):
                    raise ValueError("写入号码不完整，已回滚")
                result[n] = stored["record_code"]
        if expected is not None and expected != result:
            raise ValueError("正式库与副本预览不一致，已回滚")
        if conn.exec_driver_sql("PRAGMA foreign_key_check").first():
            raise ValueError("外键异常，已回滚")
        if result:
            request_refresh(conn, retry=True)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path)
    parser.add_argument("archive", type=Path)
    parser.add_argument("--db", type=Path)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    db = Database(args.db)
    entries, rejected = verify(args.folder, args.archive)
    print("核查通过", len(entries), "暂缓", rejected)
    with db.preview_copy(require_existing=True) as copy:
        plan = ingest(copy, entries)
        ingest(copy, entries, {})
        print("副本新增", len(plan), "重复新增 0")
    if args.apply and plan:
        print("备份", db.backup_existing("before-verified-patents"), flush=True)
        inserted = ingest(db, entries, plan)
        print("正式新增", len(inserted))
        (args.archive / "import.json").write_text(json.dumps(
            {"inserted": inserted, "rejected": rejected}, ensure_ascii=False, indent=2), encoding="utf8")


if __name__ == "__main__":
    main()
