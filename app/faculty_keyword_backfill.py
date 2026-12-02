from collections import defaultdict

from sqlalchemy import select, update

from .collectors.faculty import is_generated_research_detail, join_keywords, keyword_key, research_keywords, split_keyword_terms
from .db import now, records
from .enrich import FACULTY_DETAIL, FACULTY_KEYWORDS, teacher_works, useful_tags


SAMPLE_LIMITS = {"rewritten": 10, "empty_kept": 4, "filled": 4, "normalized": 2}


def sample_order(item):
    old = {keyword_key(term) for term in split_keyword_terms(str(item["old"] or "")) if term.strip()}
    new = {keyword_key(term) for term in split_keyword_terms(str(item["new"] or "")) if term.strip()}
    return (-(len(old ^ new) / max(1, len(old | new))), item["id"])


def plan_keyword_backfill(conn, *, from_linked_works):
    table = records["faculty"]
    rows = conn.execute(select(table.c.id, table.c.record_code, table.c["values"], table.c.locked_fields)
                        .order_by(table.c.id)).mappings().all()
    unlocked = [row for row in rows if FACULTY_KEYWORDS not in row["locked_fields"]]
    linked_candidates = [row["id"] for row in unlocked if
                         not any(str(row["values"].get(field) or "").strip() for field in (FACULTY_KEYWORDS, FACULTY_DETAIL))]
    works = teacher_works(conn, linked_candidates) if from_linked_works and linked_candidates else {}
    stats = dict.fromkeys((*SAMPLE_LIMITS, "linked_filled", "unchanged"), 0)
    changes = []
    examples = defaultdict(list)
    for row in unlocked:
        values = row["values"]
        old = values.get(FACULTY_KEYWORDS)
        existing = str(old or "").strip()
        detail = str(values.get(FACULTY_DETAIL) or "").strip()
        if detail and not is_generated_research_detail(detail):
            candidate = research_keywords(detail)
            category = ("rewritten" if existing else "filled") if candidate else ("empty_kept" if existing else "unchanged")
        elif existing:
            candidate = join_keywords(split_keyword_terms(str(old)))
            category = "normalized" if candidate else "unchanged"
        else:
            candidate = join_keywords(useful_tags(works.get(row["id"], ()))) if row["id"] in works else None
            category = "filled" if candidate else "unchanged"

        if candidate and candidate == old:
            category = "unchanged"
        stats[category] += 1
        if category in SAMPLE_LIMITS:
            examples[category].append({"id": row["id"], "record_code": row["record_code"], "reason": category,
                                       "old": old, "new": old if category == "empty_kept" else candidate})
        if category in {"filled", "rewritten", "normalized"}:
            changes.append((row["id"], values | {FACULTY_KEYWORDS: candidate}))
            if category == "filled" and not detail:
                stats["linked_filled"] += 1

    for category in ("rewritten", "empty_kept"):
        examples[category].sort(key=sample_order)
    samples = [item for category, limit in SAMPLE_LIMITS.items() for item in examples[category][:limit]]
    remaining = [item for category, limit in SAMPLE_LIMITS.items() for item in examples[category][limit:]]
    samples.extend(remaining[:sum(SAMPLE_LIMITS.values()) - len(samples)])
    return changes, dict(total=len(rows), updated=len(changes), locked_skipped=len(rows) - len(unlocked),
                         **stats, samples=samples)


def backfill_faculty_keywords(db, *, dry_run=False, from_linked_works=False):
    if dry_run:
        with db.preview_copy(require_existing=True) as preview, preview.engine.connect() as conn:
            _, result = plan_keyword_backfill(conn, from_linked_works=from_linked_works)
        return {"dry_run": True, "backup": None, **result}

    if not db.path.is_file():
        raise ValueError("数据库文件不存在")
    table = records["faculty"]
    with db.write() as conn:
        changes, result = plan_keyword_backfill(conn, from_linked_works=from_linked_works)
        backup = None
        if changes:
            # BEGIN IMMEDIATE keeps the backup and the data used to plan the writes at one version.
            backup = db.backup_existing("before-faculty-keywords")
            stamp = now()
            for record_id, values in changes:
                conn.execute(update(table).where(table.c.id == record_id).values(values=values, updated_at=stamp))
    return {"dry_run": False, "backup": str(backup) if backup else None, **result}
