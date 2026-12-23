from sqlalchemy import delete, func, select, update
from sqlalchemy.dialects.sqlite import insert

from .collectors.faculty import norm, person_name, profile_key
from .db import (attachments, faculty_profile_checks, now, org, paper_faculty, patent_faculty, records,
                 request_refresh, research_link_overrides, runs, tombstones)
from .faculty_identity import combine_memberships
from .paper_faculty import RANK as PAPER_EVIDENCE_RANK, write_manual_link
from .store import Conflict

PATENT_EVIDENCE_RANK = {"manual": 7, "profile_patent_number": 6, "profile_patent_title": 5, "ipc_peer": 1,
                         "patent_unit": 4, "coauthor": 3, "co_inventors": 3, "topic_match": 2, "ipc_match": 1}


def merge_research_links(conn, table, work_key, rank, keep, remove, dry_run):
    query = select(table).where(table.c.faculty_id.in_((keep, *remove))).order_by(
        table.c.faculty_id != keep, table.c.faculty_id)
    original, best = {}, {}
    for row in conn.execute(query).mappings():
        work = row[work_key]
        if row["faculty_id"] == keep:
            original[work] = row
        if work not in best or rank.get(row["evidence"], 0) > rank.get(best[work]["evidence"], 0):
            best[work] = row
    replacements = [dict(row) | {"faculty_id": keep} for work, row in best.items() if row != original.get(work)]
    if replacements and not dry_run:
        stmt = insert(table)
        conn.execute(stmt.on_conflict_do_update(index_elements=[work_key, "faculty_id"],
            set_={column.name: stmt.excluded[column.name] for column in table.c
                  if column.name not in {work_key, "faculty_id"}}), replacements)
    return len(replacements)


def merge_link_overrides(conn, keep, remove, name):
    table = research_link_overrides
    decisions = {}
    query = select(table).where(table.c.faculty_id.in_((keep, *remove))).order_by(
        table.c.updated_at.desc(), table.c.faculty_id != keep, table.c.faculty_id)
    for row in conn.execute(query).mappings():
        decisions.setdefault((row["target_kind"], row["record_id"]), row)
    for (kind, record_id), row in decisions.items():
        if row["faculty_id"] != keep:
            changes = {key: row[key] for key in ("action", "updated_at")}
            conn.execute(insert(table).values(target_kind=kind, record_id=record_id, faculty_id=keep, **changes)
                         .on_conflict_do_update(index_elements=["target_kind", "record_id", "faculty_id"], set_=changes))
        write_manual_link(conn, kind, record_id, keep, name if row["action"] == "include" else None)


def merge_faculty(db, groups, *, dry_run=False, prefer_first=False):
    groups = [tuple(group) for group in groups]
    ids = [record_id for group in groups for record_id in group]
    if not ids or len(ids) != len(set(ids)) or any(len(group) < 2 for group in groups):
        raise ValueError("每组至少需要两个不同的师资 ID，各组不能重复")
    table = records["faculty"]
    with db.write() as conn:
        if conn.scalar(select(runs.c.id).where(runs.c.source_id == "ecnu_faculty", runs.c.status == "running").limit(1)):
            raise Conflict("师资采集正在运行，请等待结束后再合并")
        rows = {row["id"]: row for row in conn.execute(select(table).where(table.c.id.in_(ids))).mappings()}
        if set(rows) != set(ids):
            raise ValueError("有师资 ID 不存在")
        hints = db.config["sources"]["ecnu_faculty"].get("directory_hints", {})
        unit_names = dict(conn.execute(select(org.c.id, org.c.name).where(~org.c.archived)).all()) if prefer_first else {}
        sizes = dict(conn.execute(select(attachments.c.record_id, func.max(attachments.c.size_bytes)).where(
            attachments.c.kind == "faculty", attachments.c.role == "page_html", attachments.c.record_id.in_(ids))
            .group_by(attachments.c.record_id)).all())
        changes = []
        for group in groups:
            ranked = [rows[i] for i in group]
            if not prefer_first:
                ranked.sort(key=lambda row: keeper_score(row, sizes), reverse=True)
            main, *duplicates = ranked
            distinct_names = {norm(person_name(row["values"].get("姓名"))) for row in ranked}
            owner = main["org_unit_id"]
            shared = hints.get(unit_names.get(owner))
            if (len(distinct_names) != 1 or "" in distinct_names or not owner or any(
                    row["org_unit_id"] != owner and not (shared and unit_names.get(row["org_unit_id"]) == shared)
                    for row in duplicates)):
                raise Conflict(f"同组记录姓名或院系不一致：{group}")
            values, locks, review = merged_fields(main, duplicates)
            keep = main["id"]
            remove = [row["id"] for row in duplicates]
            originals = list(conn.execute(select(attachments).where(
                attachments.c.kind == "faculty", attachments.c.record_id.in_(group))
                .order_by(attachments.c.record_id != keep, attachments.c.id)).mappings())
            winners, redundant = {}, []
            for item in originals:
                previous = winners.get(item["identity"])
                if previous and item["sha256"] and previous["sha256"] and item["sha256"] != previous["sha256"]:
                    raise Conflict(f"同一来源原件内容冲突：{group}")
                if previous and (previous["relative_path"] or not item["relative_path"]):
                    redundant.append(item["id"])
                else:
                    if previous:
                        redundant.append(previous["id"])
                    winners[item["identity"]] = item
            moved = [item["id"] for item in winners.values() if item["record_id"] != keep]
            keys = {row["unique_key"] for row in duplicates}
            keys.update(profile_key(row["source_url"]) for row in duplicates if row["source_url"])
            keys.discard(main["unique_key"])
            if main["source_url"]:
                keys.discard(profile_key(main["source_url"]))
            if conn.scalar(select(table.c.id).where(table.c.unique_key.in_(keys), table.c.id.not_in(remove)).limit(1)):
                raise Conflict(f"旧主页仍属于其他师资记录：{group}")
            paper_links = merge_research_links(conn, paper_faculty, "paper_id", PAPER_EVIDENCE_RANK, keep, remove, dry_run)
            patent_links = merge_research_links(conn, patent_faculty, "patent_id", PATENT_EVIDENCE_RANK, keep, remove, dry_run)
            changes.append({"name": values["姓名"], "org_unit_id": main["org_unit_id"], "kept": keep,
                            "removed": remove, "attachments_moved": len(moved), "tombstones": sorted(keys),
                            "paper_links_migrated": paper_links, "patent_links_migrated": patent_links})
            if dry_run:
                continue
            merge_link_overrides(conn, keep, remove, values["姓名"])
            combine_memberships(conn, group, create=False)
            conn.execute(delete(attachments).where(attachments.c.id.in_(redundant)))
            conn.execute(update(attachments).where(attachments.c.id.in_(moved)).values(record_id=keep))
            conn.execute(update(faculty_profile_checks).where(faculty_profile_checks.c.faculty_id.in_(remove))
                         .values(faculty_id=keep))
            conn.execute(update(tombstones).where(tombstones.c.kind == "faculty",
                tombstones.c.record_key.in_([row["unique_key"] for row in duplicates]))
                .values(record_key=main["unique_key"]))
            if keys:
                conn.execute(insert(tombstones).on_conflict_do_nothing(),
                             [{"kind": "faculty", "key": key, "record_key": main["unique_key"]} for key in sorted(keys)])
            conn.execute(update(table).where(table.c.id == keep).values(
                values=values, locked_fields=locks, is_manual_locked=bool(locks) or any(row["is_manual_locked"] for row in ranked),
                review_status=review, updated_at=now()))
            conn.execute(delete(table).where(table.c.id.in_(remove)))
        if not dry_run:
            request_refresh(conn, retry=True)
    return {"dry_run": dry_run, "groups": changes, "records_removed": sum(len(group) - 1 for group in groups)}


def keeper_score(row, sizes):
    values = row["values"]
    return (bool(row["is_manual_locked"] or row["locked_fields"]), len(row["locked_fields"]),
            sum(bool(values.get(field)) for field in ("职称", "研究方向详述", "代表性成果", "联系邮箱")),
            sum(bool(value) for value in values.values()), sizes.get(row["id"]) or 0, -row["id"])


def merged_fields(main, duplicates):
    values = dict(main["values"])
    locks = set(main["locked_fields"])
    reviewed = {row["review_status"] for row in [main, *duplicates]} - {"pending"}
    if len(reviewed) > 1:
        raise Conflict("重复教师的人工审核状态冲突")
    for row in duplicates:
        for field in row["locked_fields"]:
            if field == "所属学院/系" and row["org_unit_id"] != main["org_unit_id"] and row["values"].get(field) != values.get(field):
                raise Conflict(f"重复教师的人工锁定字段冲突：{field}")
            if field in {"@source_url", "@org_unit_id", "师资编号"}:
                key = {"@source_url": "source_url", "@org_unit_id": "org_unit_id", "师资编号": "record_code"}[field]
                if row[key] != main[key]:
                    raise Conflict(f"重复教师的人工锁定字段冲突：{field}")
            else:
                value = row["values"].get(field)
                if field in locks and values.get(field) != value:
                    raise Conflict(f"重复教师的人工锁定字段冲突：{field}")
                values[field] = value
            locks.add(field)
        for field, value in row["values"].items():
            if (field != "师资编号" and field not in locks and value and not values.get(field)
                    and (field != "所属学院/系" or row["org_unit_id"] == main["org_unit_id"])):
                values[field] = value
    return values, sorted(locks), next(iter(reviewed), "pending")
