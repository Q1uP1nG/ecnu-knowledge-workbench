from collections import Counter

from sqlalchemy import bindparam, select, update

from .collectors.faculty import clean_faculty_keywords
from .collectors.transfer import clean_transfer_amounts
from .db import now, records, request_refresh, research_refresh, runs
from .paper_cnki import CNKI, CNKI_KEY, cnki_first_author, cnki_originals
from .paper_text import first_cnki_author, paper_text_changes
from .store import research_inputs_changed


def find_changes(conn):
    changes, fields, locked_skipped = {}, {}, {}
    faculty_cases = []
    first_author_sources = Counter()
    refresh_needed = False
    originals = cnki_originals(conn)
    for kind in ("papers", "projects", "faculty"):
        table = records[kind]
        rows = select(table.c.id, table.c.record_code, table.c.unique_key, table.c.source_id,
                      table.c["values"], table.c.locked_fields).order_by(table.c.id)
        if kind == "projects":
            rows = rows.where(table.c.source_id == "ecnu_kjc_transfer")
        changes[kind] = []
        fields[kind] = Counter()
        locked_skipped[kind] = Counter()
        for row in conn.execute(rows).mappings():
            values = row["values"]
            first_source = None
            if kind == "papers":
                proposed = paper_text_changes(values)
                key = row["unique_key"]
                if row["source_id"] == CNKI or key.startswith(CNKI_KEY):
                    original = originals.get(key)
                    if first := cnki_first_author(values | proposed, original):
                        proposed["第一作者"] = first
                        first_source = "snapshot" if original and first_cnki_author(original[0]) else "author_field"
            elif kind == "projects":
                proposed = {field: clean_transfer_amounts(values[field]) for field in ("备注", "项目简介")
                            if isinstance(values.get(field), str)}
            else:
                proposed = {"研究方向关键词": clean_faculty_keywords(values.get("研究方向关键词"), values.get("姓名"))}
            patch = {}
            for field, new in proposed.items():
                if new == values.get(field):
                    continue
                if field in row["locked_fields"]:
                    locked_skipped[kind][field] += 1
                    continue
                fields[kind][field] += 1
                patch[field] = new
            if not patch:
                continue
            changes[kind].append({"record_id": row["id"], "new_values": values | patch})
            refresh_needed |= research_inputs_changed(kind, values, values | patch)
            if first_source and "第一作者" in patch:
                first_author_sources[first_source] += 1
            if kind == "faculty":
                field = "研究方向关键词"
                faculty_cases.append({"record_code": row["record_code"], "name": values.get("姓名"),
                                      "before": values.get(field), "after": patch[field]})
    return changes, {"updated": sum(map(len, changes.values())),
                     "updated_by_kind": {kind: len(rows) for kind, rows in changes.items()},
                     "fields": fields, "locked_skipped": locked_skipped,
                     "cnki_first_author_sources": first_author_sources, "faculty_cases": faculty_cases,
                     "research_refresh": {"status": "would_enqueue" if refresh_needed else "unchanged"}}


def ensure_idle(conn):
    if (conn.scalar(select(runs.c.id).where(runs.c.status == "running").limit(1)) is not None
            or conn.scalar(select(research_refresh.c.status).where(research_refresh.c.status == "running"))):
        raise ValueError("现用库有运行中的采集或科研关联刷新任务，请在任务结束后重试")


def backfill_school_data(db, *, dry_run=False):
    if dry_run:
        with db.preview_copy(require_existing=True) as preview, preview.engine.connect() as conn:
            _, report = find_changes(conn)
        return {"dry_run": True, "backup": None, **report}
    if not db.path.is_file():
        raise ValueError("数据库文件不存在")
    with db.engine.connect() as conn:
        conn.exec_driver_sql("BEGIN")
        version = conn.exec_driver_sql("PRAGMA data_version").scalar_one()
        ensure_idle(conn)
        changes, report = find_changes(conn)
        conn.rollback()
        if not report["updated"]:
            return {"dry_run": False, "backup": None, **report}
        backup = db.backup_existing("before-school-data-cleanup")
        conn.exec_driver_sql("BEGIN IMMEDIATE")
        if conn.exec_driver_sql("PRAGMA data_version").scalar_one() != version:
            raise ValueError("数据库在预检或备份期间已变动，请重试回填")
        ensure_idle(conn)
        stamp = now()
        for kind, rows in changes.items():
            if rows:
                table = records[kind]
                statement = update(table).where(table.c.id == bindparam("record_id")).values(
                    values=bindparam("new_values", type_=table.c["values"].type), updated_at=stamp)
                conn.execute(statement, rows)
        if report["research_refresh"]["status"] == "would_enqueue":
            request_refresh(conn, retry=True)
            report["research_refresh"] = {"status": "pending"}
        conn.commit()
    return {"dry_run": False, "backup": str(backup), **report}
