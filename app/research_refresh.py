from datetime import datetime, timedelta, timezone
from uuid import uuid4

from sqlalchemy import case, select, update
from sqlalchemy.dialects.sqlite import insert

from .db import now, research_refresh, runs
from .paper_faculty import link_faculty_papers
from .patent_faculty import link_faculty_patents

RESEARCH_SOURCES = {"ecnu_faculty", "ecnu_openalex_papers", "ecnu_lens_scholar",
                    "ecnu_lens_patents", "ecnu_kjc_transfer"}


def request_refresh(conn, *, retry=False):
    table = research_refresh
    stmt = insert(table).values(id=1, requested=1, status="pending")
    changes = {"requested": table.c.requested + 1}
    if retry:
        changes["status"] = case((table.c.status == "running", "running"), else_="pending")
    conn.execute(stmt.on_conflict_do_update(index_elements=["id"], set_=changes))


def refresh_status(db):
    with db.engine.connect() as conn:
        row = conn.execute(select(research_refresh).where(research_refresh.c.id == 1)).mappings().one_or_none()
    if not row:
        return {"status": "idle", "requested": 0, "completed": 0}
    status = row["status"]
    if status == "running" and expired(row):
        status = "pending"
    if status != "running" and row["requested"] > row["completed"] and status != "failed":
        status = "pending"
    return {key: row[key] for key in ("requested", "completed", "started_at", "finished_at", "results")} | {"status": status}


def expired(row):
    cutoff = (datetime.now(timezone.utc) - timedelta(minutes=30)).isoformat(timespec="microseconds")
    return row["started_at"] is not None and row["started_at"] < cutoff


def refresh_links(db, *, force=False):
    table = research_refresh
    owner = uuid4().hex
    with db.write() as conn:
        if force:
            request_refresh(conn)
        row = conn.execute(select(table).where(table.c.id == 1)).mappings().one_or_none()
        if not row or row["requested"] <= row["completed"]:
            return {"status": "idle"}
        if row["status"] == "running" and not expired(row):
            return {"status": "running"}
        if row["status"] == "failed" and not force:
            return {"status": "failed", **row["results"]}
        if conn.scalar(select(runs.c.id).where(runs.c.source_id.in_(RESEARCH_SOURCES),
                                               runs.c.status == "running").limit(1)) is not None:
            return {"status": "pending"}
        target = row["requested"]
        conn.execute(update(table).where(table.c.id == 1).values(
            status="running", started_at=now(), finished_at=None, owner=owner, results={}))
    results = {}
    status = "succeeded"
    for label, refresh in (("paper_faculty", link_faculty_papers), ("patent_faculty", link_faculty_patents)):
        if status != "succeeded":
            results[label] = {"status": "skipped", "reason": "前置关联刷新未完成"}
            continue
        try:
            results[label] = {"status": "succeeded", **refresh(db)}
        except KeyboardInterrupt:
            status = "cancelled"
            results[label] = {"status": status}
        except Exception as exc:
            status = "failed"
            results[label] = {"status": status, "error": str(exc) or type(exc).__name__}
    with db.write() as conn:
        finished = {"status": status, "finished_at": now(), "owner": None, "results": results}
        if status == "succeeded":
            finished["completed"] = target
        conn.execute(update(table).where(table.c.id == 1, table.c.owner == owner).values(**finished))
    return {"status": status, **results}
