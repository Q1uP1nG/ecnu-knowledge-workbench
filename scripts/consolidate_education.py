"""Fold the former education subunits into the school-level Faculty of Education."""

import argparse
import json
import sqlite3
import sys
from collections import defaultdict
from contextlib import closing
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import yaml

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.db import CONFIG
from app.store import append_notes, norm


def consolidate(conn, aliases, subjects):
    faculty = conn.execute("SELECT id, parent_id FROM org_units WHERE unit_key='ecnu:教育学部' AND archived=0").fetchone()
    if faculty is None:
        raise ValueError("未找到教育学部")
    unit_id, school_id = faculty
    independent = ("ecnu:教师教育学院", "ecnu:教育部中学校长培训中心")
    children = dict(conn.execute("SELECT id,name FROM org_units WHERE parent_id=? AND unit_key NOT IN (?,?) "
                                 "AND archived=0", (unit_id, *independent)))
    if any(norm(name) not in aliases for name in children.values()):
        raise ValueError("教育学部下有未列入迁移范围的节点")
    if conn.execute("SELECT 1 FROM crawl_runs WHERE status='running' LIMIT 1").fetchone():
        raise ValueError("仍有采集任务运行")
    if conn.execute("SELECT 1 FROM research_refresh WHERE status='running' LIMIT 1").fetchone():
        raise ValueError("仍有科研关联刷新运行")

    roster_exists = conn.execute("SELECT 1 FROM sqlite_master WHERE name='faculty_roster_memberships'").fetchone()
    groups = defaultdict(set)
    unmatched = 0
    if roster_exists:
        if conn.execute("SELECT 1 FROM faculty_roster_memberships WHERE unit_id<>? LIMIT 1", (unit_id,)).fetchone():
            raise ValueError("旧名录表还有其他单位的数据")
        for record_id, group in conn.execute(
                "SELECT faculty_id,group_name FROM faculty_roster_memberships WHERE unit_id=?", (unit_id,)):
            if record_id is None:
                unmatched += 1
            elif group in subjects:
                groups[record_id].add(group)

    note_count = 0
    moved = 0
    ids = (unit_id, *children)
    arguments = ",".join("?" for _ in ids)
    people = ",".join("?" for _ in groups) or "NULL"
    query = (f'SELECT id,org_unit_id,"values",locked_fields FROM kb_faculty '
             f'WHERE org_unit_id IN ({arguments}) OR id IN ({people})')
    for record_id, owner, raw_values, raw_locks in conn.execute(query, (*ids, *groups)).fetchall():
        values, locks = json.loads(raw_values), set(json.loads(raw_locks))
        revised = values.copy()
        if owner in children and "所属学院/系" not in locks and norm(values.get("所属学院/系")) in aliases:
            revised["所属学院/系"] = "教育学部"
        if "备注" not in locks:
            notes = []
            if owner in children:
                notes.append(f"学部内系所/学科：{children[owner]}")
            notes.extend(f"学部学科：{group}" for group in sorted(groups[record_id]))
            if notes:
                revised["备注"] = append_notes(values.get("备注"), "\n".join(notes))
        if revised != values or owner in children:
            conn.execute('UPDATE kb_faculty SET org_unit_id=?,"values"=? WHERE id=?',
                         (unit_id if owner in children else owner, json.dumps(revised, ensure_ascii=False), record_id))
            moved += owner in children
            note_count += revised.get("备注") != values.get("备注")

    paper_links = 0
    precedence = {"inferred": 0, "legacy": 1, "source": 2, "manual": 3}
    has_sources = conn.execute("SELECT 1 FROM sqlite_master WHERE name='paper_org_source_units'").fetchone()
    for child in children:
        if has_sources:
            conn.execute("INSERT INTO paper_org_source_units(paper_id,source_id,unit_id) "
                         "SELECT paper_id,source_id,? FROM paper_org_source_units WHERE unit_id=? "
                         "ON CONFLICT DO NOTHING", (unit_id, child))
            conn.execute("DELETE FROM paper_org_source_units WHERE unit_id=?", (child,))
        for paper_id, basis in conn.execute("SELECT paper_id,basis FROM paper_org_units WHERE unit_id=?", (child,)).fetchall():
            existing = conn.execute("SELECT basis FROM paper_org_units WHERE paper_id=? AND unit_id=?",
                                    (paper_id, unit_id)).fetchone()
            # Preserve a legacy association in the combined scope when later inference is inconclusive.
            basis = "legacy" if basis == "inferred" else basis
            if not existing or precedence[basis] > precedence[existing[0]]:
                conn.execute("INSERT INTO paper_org_units(paper_id,unit_id,basis) VALUES(?,?,?) "
                             "ON CONFLICT(paper_id,unit_id) DO UPDATE SET basis=excluded.basis", (paper_id, unit_id, basis))
            paper_links += 1
        conn.execute("DELETE FROM paper_org_units WHERE unit_id=?", (child,))
        for table in ("kb_papers", "kb_patents", "kb_projects"):
            conn.execute(f"UPDATE {table} SET org_unit_id=? WHERE org_unit_id=?", (unit_id, child))
        conn.execute("UPDATE org_units SET archived=1,enabled=0 WHERE id=?", (child,))
    conn.execute("UPDATE org_units SET parent_id=? WHERE unit_key IN (?,?)", (school_id, *independent))
    if roster_exists:
        conn.execute("DROP TABLE faculty_roster_memberships")

    for (table,) in conn.execute("SELECT name FROM sqlite_master WHERE type='table'"):
        for fk in conn.execute("SELECT * FROM pragma_foreign_key_list(?)", (table,)):
            if fk[2] == "org_units":
                table_sql, field = (value.replace('"', '""') for value in (table, fk[3]))
                sql = f'SELECT 1 FROM "{table_sql}" WHERE "{field}"=? LIMIT 1'
                if any(conn.execute(sql, (child,)).fetchone() for child in children):
                    raise ValueError(f"{table}.{fk[3]} 仍引用已归档节点")
    if conn.execute("PRAGMA foreign_key_check").fetchone():
        raise ValueError("外键检查失败")
    return {"archived": len(children), "faculty_moved": moved, "faculty_notes": note_count,
            "paper_links_folded": paper_links, "unmatched_roster_rows": unmatched}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, required=True)
    args = parser.parse_args()
    path = args.db.resolve(strict=True)
    stamp = datetime.now(ZoneInfo("Asia/Shanghai")).strftime("%Y%m%d-%H%M%S-%f")
    backup = path.parent / "backups" / f"before-education-{path.stem}-{stamp}.sqlite3"
    backup.parent.mkdir(exist_ok=True)
    config = yaml.safe_load(CONFIG.read_text(encoding="utf-8"))["sources"]["ecnu_faculty"]
    aliases = {norm("教育学部"), *map(norm, config["affiliation_aliases"]["教育学部"])}
    subjects = set(config["supplement_sources"]["教育学部"]["active_roster"]["subjects"])
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=30)) as source, \
         closing(sqlite3.connect(backup)) as target:
        source.backup(target)
        if (target.execute("PRAGMA integrity_check").fetchone() != ("ok",) or
                target.execute("PRAGMA foreign_key_check").fetchone()):
            raise ValueError("备份完整性或外键检查失败")
    with closing(sqlite3.connect(path, timeout=30)) as conn, conn:
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("BEGIN IMMEDIATE")
        summary = consolidate(conn, aliases, subjects)
    print(json.dumps(summary | {"backup": str(backup)}, ensure_ascii=False))


if __name__ == "__main__":
    main()
