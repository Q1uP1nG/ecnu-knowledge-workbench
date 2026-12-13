import json
import sqlite3
from collections import defaultdict
from contextlib import closing

from sqlalchemy import select, update

from .collectors.lens_scholar import work_doi
from .collectors.openalex import abstract_text
from .db import Database, detached_sqlite, now, paper_keys, records, request_refresh, snapshots
from .paper_evidence import AUTHORSHIP_SOURCES, OPENALEX, works_in_snapshot
from .paper_text import PAPER_TEXT_FIELDS, clean_paper_text
from .school_data_backfill import ensure_idle
from .store import doi_key, research_inputs_changed


def restored_notation(raw, current, render):
    corrected = render(raw)
    if current == corrected:
        return None
    if current in (render(raw, preserve_mathml=False), render(raw, preserve_scripts=False)):
        return corrected
    return None


def recovery_plan(conn, evidence):
    table = records["papers"]
    rows = {row["id"]: row for row in conn.execute(select(table)).mappings()}
    pending, locked = {}, set()
    for ident, created, key, values in evidence.execute(
            'SELECT id, created_at, unique_key, "values" FROM kb_papers'):
        row = rows.get(ident)
        if not row or (row["created_at"], row["unique_key"]) != (created, key):
            continue
        values = json.loads(values)
        for field in PAPER_TEXT_FIELDS[:2]:
            raw = values.get(field)
            current = row["values"].get(field)
            if raw != current and (new := restored_notation(raw, current, clean_paper_text)) is not None:
                if field in row["locked_fields"]:
                    locked.add((ident, field))
                else:
                    pending[ident, field] = (new, "backup")

    owners = defaultdict(set)
    for key, ident in conn.execute(select(paper_keys.c.key, paper_keys.c.record_id)):
        owners[key].add(ident)
    for ident, row in rows.items():
        owners[row["unique_key"]].add(ident)
    alternatives = defaultdict(set)
    query = select(snapshots.c.source_id, snapshots.c.content_gzip).where(
        snapshots.c.source_id.in_(AUTHORSHIP_SOURCES), snapshots.c.http_status == 200,
        snapshots.c.content_type.startswith("application/json"))
    for source, compressed in conn.execute(query):
        for work in works_in_snapshot(source, compressed):
            if source == OPENALEX:
                key = str(work.get("id") or "").rstrip("/").rsplit("/", 1)[-1].upper()
                candidates = owners["openalex:" + key] if key else set()
                if not candidates:
                    candidates = owners.get(doi_key(work.get("doi")), set())
            else:
                candidates = owners.get(work_doi(work), set())
            if len(candidates) != 1:
                continue
            ident = next(iter(candidates))
            row = rows[ident]
            raw = work.get("title") or work.get("display_name")
            for field in PAPER_TEXT_FIELDS[:2]:
                if (ident, field) in pending:
                    continue
                if field == "技术摘要" and source == OPENALEX:
                    value, render = work.get("abstract_inverted_index"), abstract_text
                else:
                    value = raw if field == "论文标题" else work.get("abstract")
                    render = clean_paper_text
                if (new := restored_notation(value, row["values"].get(field), render)) is not None:
                    if field in row["locked_fields"]:
                        locked.add((ident, field))
                    else:
                        alternatives[ident, field].add(new)
    for key, candidates in alternatives.items():
        if len(candidates) == 1:
            pending[key] = (next(iter(candidates)), "snapshot")
    deltas = [{"id": ident, "record_code": rows[ident]["record_code"], "field": field,
               "before": rows[ident]["values"][field], "after": new, "evidence": source}
              for (ident, field), (new, source) in sorted(pending.items())]
    return rows, deltas, len(locked), sum(len(items) > 1 for items in alternatives.values())


def recover_paper_notation(db, evidence_path, *, apply=False):
    if db.path == evidence_path.resolve():
        raise ValueError("目标库和证据备份必须是不同文件")
    with detached_sqlite(evidence_path) as backup, closing(sqlite3.connect(backup.as_uri() + "?mode=ro", uri=True)) as evidence:
        if apply:
            with db.write() as conn:
                ensure_idle(conn)
                return execute_recovery(db, conn, evidence, apply=True)
        with detached_sqlite(db.path) as target:
            copy = Database(target, db.config_path)
            try:
                with copy.engine.connect() as conn:
                    return execute_recovery(copy, conn, evidence, apply=False)
            finally:
                copy.engine.dispose()


def execute_recovery(db, conn, evidence, *, apply):
    rows, deltas, locked, ambiguous = recovery_plan(conn, evidence)
    changes = {}
    for entry in deltas:
        changes.setdefault(entry["id"], {})[entry["field"]] = entry["after"]
    queue = any(research_inputs_changed("papers", rows[ident]["values"], rows[ident]["values"] | patch)
                for ident, patch in changes.items())
    backup = None
    if apply and changes:
        backup = db.backup_existing("before-paper-notation")
        table = records["papers"]
        for ident, patch in changes.items():
            conn.execute(update(table).where(table.c.id == ident).values(
                values=rows[ident]["values"] | patch, updated_at=now()))
        if queue:
            request_refresh(conn, retry=True)
    return {"dry_run": not apply, "backup": str(backup) if backup else None, "updated": len(changes),
            "locked_skipped": locked, "ambiguous_skipped": ambiguous, "differences": deltas,
            "research_refresh": {"status": ("pending" if apply else "would_enqueue") if queue else "unchanged"}}
