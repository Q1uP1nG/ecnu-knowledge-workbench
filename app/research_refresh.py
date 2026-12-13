from datetime import datetime, timedelta, timezone
from sqlite3 import SQLITE_BUSY, SQLITE_LOCKED
from uuid import uuid4

from sqlalchemy import select, update
from sqlalchemy.exc import OperationalError

from .db import finish_write, now, request_refresh, research_refresh, runs
from .errors import ResearchInputsChanged
from .paper_faculty import link_faculty_papers
from .patent_faculty import link_faculty_patents

RESEARCH_SOURCES = {"ecnu_faculty", "ecnu_openalex_papers", "ecnu_lens_scholar",
                    "ecnu_lens_patents", "ecnu_kjc_transfer"}
INTERNAL_RESULT_KEYS = {"_retry_generation", "_retry_target", "_retry_at"}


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
    results = {key: value for key, value in row["results"].items() if key not in INTERNAL_RESULT_KEYS}
    return {key: row[key] for key in ("requested", "completed", "started_at", "finished_at")} | {
        "status": status, "results": results,
    }


def expired(row):
    cutoff = (datetime.now(timezone.utc) - timedelta(minutes=30)).isoformat(timespec="microseconds")
    return row["started_at"] is not None and row["started_at"] < cutoff


def refresh_links(db, *, force=False, stop=None):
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
                                          if key not in INTERNAL_RESULT_KEYS}}
        if conn.scalar(select(runs.c.id).where(runs.c.source_id.in_(RESEARCH_SOURCES),
                                               runs.c.status == "running").limit(1)) is not None:
            return {"status": "pending"}
        target = row["requested"]
        generation = row["results"].get("_retry_generation", 0)
        retrying = row["results"].get("_retry_target") == target
        if retrying and not force and row["results"].get("_retry_at", "") > now():
            return {"status": "pending"}
        conn.execute(update(table).where(table.c.id == 1).values(
            status="running", started_at=now(), finished_at=None, owner=owner,
            results={"_retry_generation": generation}))
    results = {}
    status = "succeeded"
    inputs_changed = False
    transient = False
    for label, refresh in (("paper_faculty", link_faculty_papers), ("patent_faculty", link_faculty_patents)):
        if stop is not None and stop.is_set():
            status = "cancelled"
            transient = True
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
            transient = inputs_changed = isinstance(exc, ResearchInputsChanged)
            if isinstance(exc, OperationalError):
                code = getattr(exc.orig, "sqlite_errorcode", 0) or 0
                transient = (code & 255) in {SQLITE_BUSY, SQLITE_LOCKED}
            results[label] = {"status": status, "error": str(exc) or type(exc).__name__}
    def finish():
        with db.write() as conn:
            current = conn.execute(select(table.c.results, table.c.requested).where(
                table.c.id == 1, table.c.owner == owner)).one_or_none()
            if current is None:
                return {"status": status, **results}
            latest = current.results.get("_retry_generation", 0)
            next_status = status
            extra = {"_retry_generation": latest}
            if status != "succeeded" and (current.requested > target or latest > generation):
                next_status = "pending"
            elif transient and (not retrying or inputs_changed):
                next_status = "pending"
                retry_at = datetime.now(timezone.utc) + timedelta(seconds=30)
                extra.update(_retry_target=target, _retry_at=retry_at.isoformat(timespec="microseconds"))
            finished = {"status": next_status, "finished_at": now(), "owner": None,
                         "results": results | extra}
            if status == "succeeded":
                finished["completed"] = target
            conn.execute(update(table).where(table.c.id == 1, table.c.owner == owner).values(**finished))
    finish_write(finish)
    return {"status": status, **results}
