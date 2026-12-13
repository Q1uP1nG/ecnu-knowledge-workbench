"""Preview or apply evidence-backed corrections to faculty sections, fully offline."""

import argparse
import hashlib
import json
import re
import sqlite3
import sys
from collections import defaultdict
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from bs4 import BeautifulSoup
from sqlalchemy import select, update
from sqlalchemy.dialects.sqlite import insert

from app.attachments import attachment_read_lease, original_path
from app.collectors.faculty import FacultyCollector, preferred
from app.db import Database, attachments, digest, faculty_keyword_states, now, records, request_refresh
from app.faculty_sections import bibliography_tail, classify_sections
from app.school_data_backfill import ensure_idle

DETAIL = "研究方向详述"
WORKS = "代表性成果"
FIELDS = (DETAIL, WORKS)


def compact(text):
    return re.sub(r"\s+", "", text)


def verified_page(db, attachment, name):
    path = original_path(db, attachment["relative_path"])
    if not path:
        return None
    raw = path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != attachment["sha256"]:
        return None
    try:
        html = raw.decode("utf-8")
    except UnicodeDecodeError:
        html = raw.decode("gb18030")
    page = BeautifulSoup(html, "lxml")
    text = compact(page.get_text())
    if not name or compact(name) not in text:
        return None
    return page, text


def corrections(db, row, pages):
    values = json.loads(row["values"])
    old = tuple(values.get(k) or "" for k in FIELDS)
    sections = classify_sections(*old)
    new = [sections.research, sections.results]
    if tuple(new) == old:
        return None
    locks = set(json.loads(row["locked_fields"]))
    if (row["source_id"] != "ecnu_faculty" or row["review_status"] != "pending"
            or row["is_manual_locked"] or locks.intersection(FIELDS)):
        return "人工保护"
    verified = {}
    selectors = db.config["sources"]["ecnu_faculty"]["selectors"]
    for att in pages:
        try:
            evidence = verified_page(db, att, values.get("姓名"))
        except (OSError, UnicodeError):
            continue
        if not evidence:
            continue
        page, text = evidence
        for index, field in enumerate(FIELDS):
            if new[index] == old[index] or field in verified:
                continue
            lines = old[index].splitlines()
            if not lines or not all(compact(line) in text for line in lines):
                continue
            recover_list = (field == WORKS and not bibliography_tail(lines)
                            and ("profile" in sections.reasons or lines[0].casefold().strip(":： ") == "news"))
            if not new[index] or recover_list:
                body = preferred(page, selectors["profile"]) or page
                parsed = FacultyCollector.section_values(SimpleNamespace(selectors=selectors), body)
                if not new[index]:
                    new[index] = parsed[index]
                elif parsed[index] and bibliography_tail(parsed[index].splitlines()):
                    # Only replace a truncated panel, never a different supplementary list.
                    prefix = all(line in parsed[index] for line in new[index].splitlines())
                    news = lines[0].casefold().strip(":： ") == "news" and not any(
                        re.match(r"^[（(\[]?\d+[.、）)\]]", line) for line in lines)
                    if prefix or news:
                        new[index] = parsed[index]
            if new[index] and all(compact(line) in text for line in new[index].splitlines()):
                verified[field] = (att["id"], att["sha256"])
    changes = {k: val for k, val, previous in zip(FIELDS, new, old) if val != previous}
    if not changes or verified.keys() != changes.keys():
        return "证据不足或会清空字段"
    again = classify_sections(*new)
    if (again.research, again.results) != tuple(new):
        return "重复执行结果不稳定"
    return dict(id=row["id"], created=row["created_at"], updated=row["updated_at"],
                before=digest(values), changes=changes, evidence=verified, reasons=sections.reasons)


def preview(db):
    pages = defaultdict(list)
    plan, skipped = [], {}
    with closing(sqlite3.connect(db.path.as_uri() + "?mode=ro", uri=True, timeout=30)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("BEGIN")
        for page in conn.execute("SELECT * FROM record_attachments WHERE kind='faculty' AND role='page_html' "
                                 "AND relative_path IS NOT NULL ORDER BY id DESC"):
            pages[page["record_id"]].append(page)
        rows = conn.execute("SELECT * FROM kb_faculty ORDER BY id").fetchall()
    for row in rows:
        change = corrections(db, row, pages[row["id"]])
        if isinstance(change, str):
            skipped[row["id"]] = change
        elif change:
            plan.append(change)
    return plan, dict(scanned=len(rows), changed=len(plan), skipped=skipped, token=digest(plan))


def apply_plan(db, plan):
    if not plan:
        return None
    table = records["faculty"]
    backup = db.backup_existing("before-faculty-sections")
    with db.write() as conn:
        ensure_idle(conn)
        stamp = now()
        for item in plan:
            key = item["id"]
            current = conn.execute(select(table).where(table.c.id == key)).mappings().one()
            if (current["created_at"] != item["created"] or current["updated_at"] != item["updated"]
                    or digest(current["values"]) != item["before"] or current["is_manual_locked"]
                    or current["review_status"] != "pending" or current["source_id"] != "ecnu_faculty"
                    or set(current["locked_fields"]).intersection(FIELDS)):
                raise ValueError(f"师资 {key} 在预检后变化，已取消整批修复")
            for aid, fingerprint in item["evidence"].values():
                att = conn.execute(select(attachments).where(
                    attachments.c.id == aid, attachments.c.kind == "faculty", attachments.c.record_id == key,
                    attachments.c.role == "page_html", attachments.c.sha256 == fingerprint)).mappings().one()
                path = original_path(db, att["relative_path"])
                if not path or hashlib.sha256(path.read_bytes()).hexdigest() != fingerprint:
                    raise ValueError(f"师资 {key} 的原件已变化")
            conn.execute(update(table).where(table.c.id == key).values(
                values=current["values"] | item["changes"], updated_at=stamp))
            if DETAIL in item["changes"] and "研究方向关键词" not in current["locked_fields"]:
                conn.execute(insert(faculty_keyword_states).values(faculty_id=key, pending=True)
                             .on_conflict_do_update(index_elements=["faculty_id"], set_={"pending": True}))
        request_refresh(conn, retry=True)
    return str(backup)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path)
    parser.add_argument("--apply", metavar="TOKEN", help="使用本次预览返回的 token 提交")
    args = parser.parse_args()
    db = Database(args.db)
    plan, summary = preview(db)
    if args.apply:
        if args.apply != summary["token"]:
            raise ValueError("预览版本已变化，请重新预检")
        with attachment_read_lease(db):
            summary["backup"] = apply_plan(db, plan)
    summary["applied"] = len(plan) if args.apply else 0
    summary["fields"] = {field: [p["id"] for p in plan if field in p["changes"]] for field in FIELDS}
    print(json.dumps(summary, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
