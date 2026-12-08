from datetime import datetime, timedelta, timezone
from uuid import uuid4

from sqlalchemy import select, update

from .db import now, request_refresh, research_refresh, runs
from .paper_faculty import link_faculty_papers
from .patent_faculty import link_faculty_patents

RESEARCH_SOURCES = {"ecnu_faculty", "ecnu_openalex_papers", "ecnu_lens_scholar",
                    "ecnu_lens_patents", "ecnu_kjc_transfer"}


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
    results = {key: value for key, value in row["results"].items() if key != "_retry_generation"}
    return {key: row[key] for key in ("requested", "completed", "started_at", "finished_at")} | {
        "status": status, "results": results,
    }


def expired(row):
    cutoff = (datetime.now(timezone.utc) - timedelta(minutes=30)).isoformat(timespec="microseconds")
    return row["started_at"] is not None and row["started_at"] < cutoff


def refresh_links(db, *, force=False):
    table = research_refresh
    owner = uuid4().hex
    with db.write() as conn:
        if force:
            request_refresh(conn, retry=True)
        row = conn.execute(select(table).where(table.c.id == 1)).mappings().one_or_none()
        if not row or row["requested"] <= row["completed"]:
            return {"status": "idle"}
        if row["status"] == "running" and not expired(row):
            return {"status": "running"}
        if row["status"] == "failed" and not force:
            return {"status": "failed", **{key: value for key, value in row["results"].items()
                                          if key != "_retry_generation"}}
        if conn.scalar(select(runs.c.id).where(runs.c.source_id.in_(RESEARCH_SOURCES),
                                               runs.c.status == "running").limit(1)) is not None:
            return {"status": "pending"}
        target = row["requested"]
        generation = row["results"].get("_retry_generation", 0)
        conn.execute(update(table).where(table.c.id == 1).values(
            status="running", started_at=now(), finished_at=None, owner=owner,
            results={"_retry_generation": generation}))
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
        current = conn.scalar(select(table.c.results).where(table.c.id == 1, table.c.owner == owner))
        if current is None:
            return {"status": status, **results}
        latest = current.get("_retry_generation", 0)
        next_status = "pending" if status in {"failed", "cancelled"} and latest > generation else status
        finished = {"status": next_status, "finished_at": now(), "owner": None,
                    "results": results | {"_retry_generation": latest}}
        if status == "succeeded":
            finished["completed"] = target
        conn.execute(update(table).where(table.c.id == 1, table.c.owner == owner).values(**finished))
    return {"status": status, **results}
