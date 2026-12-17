import logging
import re
from asyncio import to_thread
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from os import getenv
from typing import Literal
from urllib.parse import quote, urlsplit
from uuid import uuid4
from zoneinfo import ZoneInfo

from fastapi import FastAPI, File, Form, Query, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from sqlalchemy import distinct, func, insert, select, update
from starlette.background import BackgroundTask
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import Headers
from starlette.formparsers import MultiPartException
from starlette.middleware.trustedhost import TrustedHostMiddleware

from .attachments import IMAGE_TYPES, list_attachments, original_path, upload_original
from .collectors import COLLECTORS
from .collectors.faculty import is_campus_url
from .db import ROOT, Database, attachments, logs, org, records, request_refresh, runs, snapshots, sources
from .demo import seed
from .enrich import enrich_records
from .errors import NotFound
from .export import (EXCEL_NAMES, GROUPS, SCHOOL_KINDS, PreparedExports, bundle_file, excel_file, excel_filename,
                     jsonl_download, jsonl_file)
from .importer import (MAX_UPLOAD_BYTES, TEMPLATE_NAME, excel_import_write_enabled, import_xlsx,
                       require_excel_import_write_enabled, template_xlsx)
from .paper_faculty import (change_relation, clear_relation_override, mark_related_candidates, related_records,
                            relation_evidence)
from .paper_enrichment import PaperEnrichmentTask
from .patent_storage import patent_detail
from .policy_identity import WECHAT_PASTE_LIMIT
from .research_refresh import refresh_status
from .runner import RunManager, Scheduler, cron_trigger, options_for
from .schema import REVIEW, SPECS, catalog
from .store import (Conflict, batch_review, delete_record, descendants, list_records, list_tombstones, local_date,
                    paper_core_problem_conditions, policy_archive_status, record_view, research_platform_units, restore_tombstone, save_record, unit_links,
                    unit_record_counts, units)

STATIC = ROOT / "app" / "static"
UNIT_TYPES = ("学校", "学部", "书院", "学院", "系", "研究机构", "直属单位")
MULTIPART_OVERHEAD = 64 * 1024
ATTACHMENT_UPLOAD = re.compile(r"/api/records/[^/]+/[^/]+/attachments/?")
logger = logging.getLogger(__name__)


def delete_bundle(path):
    try:
        path.unlink(missing_ok=True)
    except PermissionError:
        logger.warning("临时 ZIP 仍被占用，无法删除 %s", path.name)


class BundleDownload(StreamingResponse):
    def __init__(self, path, headers):
        self.path = path
        super().__init__(self.read_zip(), media_type="application/zip",
                         headers=headers | {"Content-Length": str(path.stat().st_size)})

    async def read_zip(self):
        with self.path.open("rb") as stream:
            while chunk := await run_in_threadpool(stream.read, 1024 * 1024):
                yield chunk

    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        finally:
            await self.body_iterator.aclose()
            delete_bundle(self.path)


class UploadBodyLimit:
    def __init__(self, app, db_for):
        self.app = app
        self.db_for = db_for

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["method"] != "POST":
            return await self.app(scope, receive, send)
        path = scope["path"]
        root = scope.get("root_path", "")
        if root and path.startswith(root + "/"):
            path = path[len(root):]
        if path.rstrip("/") == "/api/import/xlsx":
            limit = MAX_UPLOAD_BYTES
        elif ATTACHMENT_UPLOAD.fullmatch(path):
            limit = self.db_for().config["attachments"]["max_bytes"]
        else:
            return await self.app(scope, receive, send)
        limit += MULTIPART_OVERHEAD
        response = JSONResponse(status_code=413, content={"detail": "上传请求超过大小上限"})
        length = Headers(scope=scope).get("content-length", "")
        if length.isascii() and length.isdecimal() and (len(length) > 20 or int(length) > limit):
            return await response(scope, receive, send)
        received = 0
        exceeded = False

        async def limited_receive():
            nonlocal received, exceeded
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > limit:
                    exceeded = True
                    # Starlette closes spooled files when the multipart parser receives this exception.
                    raise MultiPartException("上传请求超过大小上限")
            return message

        async def send_response(message):
            if not exceeded:
                await send(message)
            elif message["type"] == "http.response.start":
                await response(scope, receive, send)

        await self.app(scope, limited_receive, send_response)


class RecordForm(BaseModel):
    values: dict = Field(default_factory=dict)
    source_url: str | None = None
    review_status: str | None = None
    org_unit_id: int | None = None
    org_unit_ids: list[int] | None = None
    expected_updated_at: str | None = None


class UnitForm(BaseModel):
    name: str | None = Field(default=None, max_length=150)
    type: str | None = None
    parent_id: int | None = None
    website_url: str | None = None
    faculty_url: str | None = None
    enabled: bool | None = None


class SourceForm(BaseModel):
    enabled: bool
    cron: str
    options: dict | None = None


class RunForm(BaseModel):
    policy_page_limit: int | None = Field(default=None, strict=True, ge=1, le=100)
    mode: str = "incremental"
    unlimited: bool = False
    unit_ids: list[int] = Field(default_factory=list)
    replay_cache: bool = False
    wechat_links: str | None = Field(default=None, max_length=WECHAT_PASTE_LIMIT)


LinkReview = Literal["all", "ambiguous", "legacy", "unlinked"]


class BulkTarget(BaseModel):
    id: int = Field(gt=0)
    created_at: str = Field(min_length=1, max_length=80)
    updated_at: str = Field(min_length=1, max_length=80)


class BulkReviewForm(BaseModel):
    target: str
    ids: list[int] | None = Field(default=None, max_length=5000)
    targets: list[BulkTarget] | None = Field(default=None, min_length=1, max_length=5000)
    filtered: bool = False
    q: str = ""
    review: str | None = None
    unit_scope: str = "all"
    profile_state: str = "all"
    core_problem_state: str = "all"
    unit_id: int | None = None
    year_from: int | None = None
    year_to: int | None = None
    link_review: LinkReview = "all"


class EnrichForm(BaseModel):
    mode: Literal["offline", "llm"] = "offline"
    dry_run: bool = True
    bare_only: bool = False
    ids: list[int] | None = Field(default=None, max_length=500)
    limit: int | None = Field(default=None, ge=1, le=5000)
    overwrite: bool = False


class PaperEnrichmentForm(BaseModel):
    ids: list[int] | None = Field(default=None, max_length=5000)
    targets: list[BulkTarget] | None = Field(default=None, min_length=1, max_length=5000)
    filtered: bool = False
    q: str = ""
    review: str | None = None
    core_problem_state: str = "all"
    unit_id: int | None = None
    year_from: int | None = None
    year_to: int | None = None
    link_review: Literal["all", "ambiguous"] = "all"


class ResearchRelationForm(BaseModel):
    target: str
    target_id: int
    source_created_at: str = Field(min_length=1, max_length=80)
    target_created_at: str = Field(min_length=1, max_length=80)


class RestoreTombstoneForm(BaseModel):
    kind: str
    key: str = Field(min_length=1)


def ensure_url(url):
    if url:
        target = urlsplit(url)
        if target.scheme not in {"http", "https"} or not target.hostname or target.username is not None or target.port == 0:
            raise ValueError("链接须为可公开访问的 HTTP 或 HTTPS 地址")


def ensure_kind(kind):
    if kind not in SPECS:
        raise NotFound("知识库类别不存在")


def filter_review(value):
    if value not in (*REVIEW, None, ""):
        raise ValueError("审核状态无效")
    return value or None


def school_scope(scope):
    if scope not in {"all", "school"}:
        raise ValueError("导出范围无效")
    return scope == "school"


def attachment(name):
    return {"Content-Disposition": "attachment; filename*=UTF-8''" + quote(name)}


def web_origin(url):
    try:
        parts = urlsplit(url)
        if parts.scheme in {"http", "https"} and parts.hostname and not (parts.username or parts.password):
            return parts.scheme, parts.hostname, parts.port or (443 if parts.scheme == "https" else 80)
    except ValueError:
        pass
    return None


def create_app(db_path=None):
    @asynccontextmanager
    async def lifespan(application):
        db = Database(db_path)
        db.initialize()
        app.state.db = db
        app.state.paper_enrichment = PaperEnrichmentTask(db)
        app.state.prepared_exports = PreparedExports()
        scheduler = Scheduler(RunManager(db))
        app.state.scheduler = scheduler
        try:
            scheduler.cron.add_job(app.state.prepared_exports.expire, "interval", seconds=60)
            scheduler.start()
            yield
        finally:
            await to_thread(app.state.paper_enrichment.close)
            await to_thread(scheduler.close)
            app.state.prepared_exports.close()
            db.engine.dispose()

    app = FastAPI(title="华东师范大学 & 科技园 AI 知识库工作台", version="1.2.0", lifespan=lifespan)
    hosts = ["127.0.0.1", "localhost", "[::1]", "testserver"]
    hosts.extend(host.strip().lower() for host in getenv("KB_ALLOWED_HOSTS", "").split(",") if host.strip())
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=hosts, www_redirect=False)
    app.add_middleware(UploadBodyLimit, db_for=lambda: app.state.db)
    app.mount("/static", StaticFiles(directory=STATIC), name="static")

    @app.middleware("http")
    async def protect_browser_writes(request: Request, call_next):
        if request.url.path.startswith("/api/") and request.method not in {"GET", "HEAD", "OPTIONS"}:
            origin = request.headers.get("origin", request.headers.get("referer"))
            expected = web_origin(str(request.url))
            if request.headers.get("sec-fetch-site") == "cross-site" or (
                    origin is not None and (expected is None or web_origin(origin) != expected)):
                return JSONResponse(status_code=403, content={"detail": "请从工作台页面发起此操作"})
        return await call_next(request)

    @app.exception_handler(ValueError)
    @app.exception_handler(NotFound)
    async def input_error(_: Request, exc: Exception):
        status = 409 if isinstance(exc, Conflict) else 404 if isinstance(exc, NotFound) else 422
        return JSONResponse(status_code=status, content={"detail": str(exc)})

    @app.get("/", include_in_schema=False)
    def index():
        return FileResponse(STATIC / "index.html", headers={"Cache-Control": "no-cache"})

    @app.get("/api/schema")
    def schema():
        return catalog()

    @app.get("/api/dashboard")
    def dashboard():
        db = app.state.db
        tz = ZoneInfo(db.config["timezone"])
        today = datetime.now(tz).date()
        trend = {(today - timedelta(days=i)).isoformat(): {"inserted": 0, "updated": 0, "failed": 0}
                 for i in reversed(range(7))}
        nodes = units(db)
        active = set().union(*(descendants(nodes, row["id"], respect_enabled=True)
                               for row in nodes if row["parent_id"] is None))
        eligible = {row["id"] for row in nodes if row["id"] in active and row["faculty_url"]}
        with db.engine.connect() as conn:
            conn.exec_driver_sql("BEGIN")
            count = {}
            research_review = {}
            for kind, table in records.items():
                total = func.count().label("total")
                if kind in SCHOOL_KINDS:
                    states = [func.count().filter(table.c.review_status == status).label(status) for status in REVIEW]
                    summary = dict(conn.execute(select(total, *states).select_from(table)).mappings().one())
                    research_review[kind] = summary
                    count[kind] = summary["total"]
                else:
                    count[kind] = conn.scalar(select(total).select_from(table))
            core_counts = [func.count().filter(condition).label(state)
                           for state, condition in paper_core_problem_conditions().items()]
            paper_core_problem = dict(conn.execute(select(*core_counts)).mappings().one())
            faculty = records["faculty"]
            covered = conn.scalar(select(func.count(distinct(faculty.c.org_unit_id))).where(faculty.c.org_unit_id.in_(eligible)))
            recent = [dict(row) for row in conn.execute(select(runs).order_by(runs.c.id.desc()).limit(6)).mappings()]
            running_runs = conn.scalar(select(func.count()).select_from(runs).where(runs.c.status == "running"))
            source_labels = {source_id: label for source_id, label in conn.execute(select(sources.c.id, sources.c.label))}
            schedule_enabled = conn.scalar(select(func.count()).select_from(sources).where(
                sources.c.id.in_(COLLECTORS), sources.c.enabled))
            lower_bound = (today - timedelta(days=8)).isoformat()
            for row in conn.execute(select(runs).where(runs.c.finished_at >= lower_bound)).mappings():
                key = datetime.fromisoformat(row["finished_at"]).astimezone(tz).date().isoformat()
                if key in trend:
                    for metric in trend[key]:
                        trend[key][metric] += row[metric]
            cache_count = conn.scalar(select(func.count()).select_from(snapshots))
        task = app.state.paper_enrichment.snapshot()
        return {"groups": {name: sum(count[kind] for kind in kinds) for name, kinds in GROUPS.items()},
                "research_review": research_review, "paper_core_problem": paper_core_problem,
                "source_labels": source_labels, "schedule_enabled": schedule_enabled, "schedule_total": len(COLLECTORS),
                "running_runs": running_runs, "recent_failed": [row["id"] for row in recent
                    if row["status"] == "failed" or row["failed"]],
                "research_refresh": refresh_status(db)["status"],
                "paper_task": {key: task[key] for key in ("status", "total", "processed", "failed")} if task else None,
                "units": sum(row["type"] != "学校" for row in nodes), "eligible": len(eligible), "covered": covered,
                "snapshots": cache_count,
                "recent": recent, "trend": [{"date": day, **values} for day, values in trend.items()]}

    @app.get("/api/units")
    def get_units():
        db = app.state.db
        entries = units(db)
        directories = [row for row in entries if row["faculty_url"] and row["enabled"]]
        directory_ids = {row["id"] for row in directories}
        directory_by_name = {row["name"]: row["id"] for row in directories}
        hints = db.config["sources"]["ecnu_faculty"].get("directory_hints", {})
        platforms = research_platform_units(db)

        def directory_hint(row):
            target_id = directory_by_name.get(hints.get(row["name"]))
            if target_id is None or row["faculty_url"]:
                return None
            if descendants(entries, row["id"], respect_enabled=True) & directory_ids:
                return None
            return target_id

        return [row | {"directory_hint": directory_hint(row),
                       "research_platform": row["id"] in platforms} for row in entries]

    @app.get("/api/units/{unit_id}/counts")
    def get_unit_counts(unit_id: int):
        return unit_record_counts(app.state.db, unit_id)

    @app.post("/api/units", status_code=201)
    @app.patch("/api/units/{unit_id}")
    def edit_unit(form: UnitForm, unit_id: int | None = None):
        db = app.state.db
        changes = form.model_dump(exclude_unset=True)
        with db.write() as conn:
            rows = [dict(row) for row in conn.execute(select(org).where(org.c.archived.is_(False))).mappings()]
            known = {row["id"]: row for row in rows}
            if unit_id is not None and unit_id not in known:
                raise NotFound("院系不存在")
            old = known.get(unit_id, {})
            candidate = old | changes
            name = (candidate.get("name") or "").strip()
            kind = candidate.get("type")
            parent = candidate.get("parent_id")
            if not name or kind not in UNIT_TYPES:
                raise ValueError("请填写院系名称及有效类型")
            if parent is not None and (parent not in known or unit_id and parent in descendants(rows, unit_id)):
                raise ValueError("上级单位无效或会形成循环")
            if old.get("unit_key") == "ecnu" and (kind != "学校" or parent is not None):
                raise ValueError("学校根节点须保留在顶层")
            ensure_url(candidate.get("website_url"))
            if candidate.get("faculty_url") and not is_campus_url(candidate["faculty_url"]):
                raise ValueError("教师目录须使用华东师范大学校内公开 HTTP 或 HTTPS 地址")
            if any(row["name"] == name and row["parent_id"] == parent and row["id"] != unit_id for row in rows):
                raise Conflict("同一上级已有同名院系")
            values = {key: candidate.get(key) or "" for key in ("website_url", "faculty_url")}
            values.update(name=name, type=kind, parent_id=parent, enabled=candidate.get("enabled") is not False)
            values["manual"] = not old or old["manual"] or any(old[key] != values[key] for key in values if key != "enabled")
            if unit_id is not None:
                conn.execute(update(org).where(org.c.id == unit_id).values(**values))
            else:
                unit_id = conn.execute(insert(org).values(**values, unit_key=f"manual:{uuid4().hex}")).inserted_primary_key[0]
            if any(old.get(key) != values[key] for key in ("name", "type", "parent_id", "faculty_url", "enabled")):
                request_refresh(conn, retry=True)
            return dict(conn.execute(select(org).where(org.c.id == unit_id)).mappings().one())

    @app.delete("/api/units/{unit_id}", status_code=204)
    def remove_unit(unit_id: int):
        with app.state.db.write() as conn:
            row = conn.execute(select(org).where(org.c.id == unit_id, org.c.archived.is_(False))).mappings().one_or_none()
            if not row:
                raise NotFound("院系不存在")
            if row["unit_key"] == "ecnu":
                raise Conflict("学校根节点不能删除")
            if conn.scalar(select(org.c.id).where(org.c.parent_id == unit_id, org.c.archived.is_(False)).limit(1)):
                raise Conflict("请先移走子节点")
            conn.execute(update(org).where(org.c.id == unit_id).values(archived=True, enabled=False))
            request_refresh(conn, retry=True)
        return Response(status_code=204)

    @app.get("/api/sources")
    def get_sources():
        scheduler = app.state.scheduler
        with app.state.db.engine.connect() as conn:
            latest_ids = select(func.max(runs.c.id)).group_by(runs.c.source_id)
            latest = {row["source_id"]: dict(row) for row in conn.execute(
                select(runs).where(runs.c.id.in_(latest_ids))).mappings()}
            active = set(conn.scalars(select(runs.c.source_id).where(runs.c.status == "running")))
        return [app.state.db.source(key) | {"next_run": scheduler.next_run(key), "running": key in active,
                                          "latest_run": latest.get(key)}
                for key in COLLECTORS]

    @app.patch("/api/sources/{source_id}")
    def edit_source(source_id: str, form: SourceForm):
        db, scheduler = app.state.db, app.state.scheduler
        if source_id not in COLLECTORS:
            raise NotFound("采集源不存在")
        cron_trigger(form.cron, scheduler.timezone)
        changes = {"cron": form.cron.strip(), "enabled": form.enabled}
        if form.options is not None:
            defaults = db.config["sources"][source_id].get("options", {})
            changes["options"] = {key: value for key, value in options_for(source_id, form.options).items()
                                  if key not in defaults or defaults[key] != value}
        return scheduler.save_source(source_id, changes)

    @app.post("/api/sources/{source_id}/run", status_code=202)
    def run_source(source_id: str, form: RunForm):
        if source_id not in COLLECTORS:
            raise NotFound("采集源不存在")
        if form.mode not in {"incremental", "full"}:
            raise ValueError("采集模式无效")
        if form.policy_page_limit is not None and (source_id != "shanghai_policies" or form.mode != "full"
                                                   or form.wechat_links is not None or form.replay_cache):
            raise ValueError("仅扶持政策全量采集可设置栏目页数")
        if form.wechat_links is not None:
            if source_id != "shanghai_policies" or form.replay_cache or form.unit_ids or form.unlimited or form.mode != "incremental":
                raise ValueError("微信链接须通过扶持政策的批量导入单独提交")
            return {"id": app.state.scheduler.enqueue(source_id, "wechat", overrides={"wechat_links": form.wechat_links})}
        options = {"unit_ids": form.unit_ids} if form.unit_ids else {}
        nodes = units(app.state.db)
        known = {row["id"] for row in nodes}
        if form.unit_ids and not set(form.unit_ids) <= known:
            raise NotFound("院系不存在")
        if form.unit_ids:
            reachable = set().union(*(descendants(nodes, unit_id, respect_enabled=True) for unit_id in form.unit_ids))
            if source_id != "ecnu_faculty" or not any(row["id"] in reachable and row["faculty_url"] for row in nodes):
                raise ValueError("所选院系没有启用的教师目录")
        if form.policy_page_limit is not None:
            options["policy_page_limit"] = form.policy_page_limit
        if form.replay_cache:
            options["replay_cache"] = True
        return {"id": app.state.scheduler.enqueue(source_id, form.mode, overrides=options, unlimited=form.unlimited)}

    @app.get("/api/runs")
    def history(limit: int = Query(30, ge=1, le=100)):
        with app.state.db.engine.connect() as conn:
            return [dict(row) for row in conn.execute(select(runs).order_by(runs.c.id.desc()).limit(limit)).mappings()]

    @app.get("/api/research-refresh")
    def research_refresh_status():
        return refresh_status(app.state.db)

    @app.post("/api/research-refresh", status_code=202)
    def retry_research_refresh():
        app.state.scheduler.retry_research()
        return {"status": "pending"}

    @app.get("/api/runs/{run_id}/logs")
    def run_logs(run_id: int, after: int = 0, before: int | None = Query(None, gt=0), latest: bool = False,
                 level: Literal["info", "warning", "error"] | None = None,
                 limit: int = Query(200, ge=1, le=200)):
        with app.state.db.engine.connect() as conn:
            conn.exec_driver_sql("BEGIN")
            run = conn.execute(select(runs).where(runs.c.id == run_id)).mappings().one_or_none()
            if not run:
                raise NotFound("任务不存在")
            filters = [logs.c.run_id == run_id]
            if level is not None:
                filters.append(logs.c.level == level)
            query = select(logs).where(*filters)
            descending = latest or before is not None
            if before is not None:
                query = query.where(logs.c.id < before)
            elif not latest:
                query = query.where(logs.c.id > after)
            order = logs.c.id.desc() if descending else logs.c.id
            items = [dict(row) for row in conn.execute(query.order_by(order).limit(limit)).mappings()]
            if descending:
                items.reverse()
            has_older = bool(items and conn.scalar(select(1).where(*filters, logs.c.id < items[0]["id"]).limit(1)))
            return {"run": dict(run), "logs": items, "has_older": has_older}

    @app.post("/api/runs/{run_id}/cancel", status_code=202)
    def cancel_run(run_id: int):
        return app.state.scheduler.manager.cancel(run_id)

    @app.get("/api/records/{kind}")
    def get_records(kind: str, q: str = "", review: str | None = None, unit_id: int | None = None,
                    limit: int = Query(25, ge=1, le=100), offset: int = Query(0, ge=0),
                    unit_scope: str = "all", profile_state: str = "all", core_problem_state: str = "all",
                    after_id: int | None = Query(None, gt=0), year_from: int | None = None,
                    year_to: int | None = None, sort: str = "updated_desc", related_kind: str | None = None,
                    related_id: int | None = None, link_review: LinkReview = "all"):
        ensure_kind(kind)
        if (related_kind is None) != (related_id is None):
            raise ValueError("同时提供关联来源类别和记录 ID")
        result = list_records(app.state.db, kind, query=q.strip(), review=filter_review(review), unit_id=unit_id,
                            limit=limit, offset=offset, unit_scope=unit_scope, profile_state=profile_state,
                            core_problem_state=core_problem_state, after_id=after_id,
                            year_from=year_from, year_to=year_to, sort=sort, link_review=link_review)
        if related_kind is not None:
            result["source_created_at"] = mark_related_candidates(app.state.db, kind, result["items"], related_kind, related_id)
        return result

    @app.post("/api/records/{kind}", status_code=201)
    @app.patch("/api/records/{kind}/{record_id}")
    def edit_record(kind: str, form: RecordForm, record_id: int | None = None):
        ensure_kind(kind)
        ensure_url(form.source_url)
        return record_view(kind, save_record(app.state.db, kind, record_id, form))

    @app.get("/api/records/{kind}/{record_id}")
    def record_detail(kind: str, record_id: int):
        ensure_kind(kind)
        table = records[kind]
        with app.state.db.engine.connect() as conn:
            if kind == "patents":
                conn.exec_driver_sql("BEGIN")
            query = select(table).where(table.c.id == record_id)
            if kind == "policies":
                query = policy_archive_status(query)
            row = conn.execute(query).mappings().one_or_none()
            if row is None:
                raise NotFound("记录不存在")
            if kind == "patents":
                return patent_detail(conn, row)
            return unit_links(conn, [dict(row)])[0] if kind == "papers" else record_view(kind, row)

    @app.get("/api/records/{kind}/{record_id}/related")
    def record_relations(kind: str, record_id: int, limit: int = Query(10, ge=1, le=100),
                         offset: int = Query(0, ge=0), target: str | None = None, excluded: bool = False):
        if kind not in {"faculty", "papers", "patents"}:
            raise NotFound("此类记录没有作者关联")
        if target is not None and (kind != "faculty" or target not in {"papers", "patents"}):
            raise ValueError("教师关联目标须为论文或专利")
        return related_records(app.state.db, kind, record_id, limit, offset, target, excluded=excluded)

    @app.get("/api/records/{kind}/{record_id}/related/{target}/{target_id}/evidence")
    def record_relation_evidence(kind: str, record_id: int, target: str, target_id: int):
        return relation_evidence(app.state.db, kind, record_id, target, target_id)

    @app.post("/api/records/{kind}/{record_id}/related")
    def add_record_relation(kind: str, record_id: int, form: ResearchRelationForm):
        return change_relation(app.state.db, kind, record_id, form.target, form.target_id, include=True,
                               source_created_at=form.source_created_at, target_created_at=form.target_created_at)

    @app.delete("/api/records/{kind}/{record_id}/related/{target}/{target_id}", status_code=204)
    def remove_record_relation(kind: str, record_id: int, target: str, target_id: int,
                               source_created_at: str = Query(min_length=1, max_length=80),
                               target_created_at: str = Query(min_length=1, max_length=80)):
        change_relation(app.state.db, kind, record_id, target, target_id, include=False,
                        source_created_at=source_created_at, target_created_at=target_created_at)
        return Response(status_code=204)

    @app.delete("/api/records/{kind}/{record_id}/related-overrides/{target}/{target_id}", status_code=204)
    def restore_automatic_relation(kind: str, record_id: int, target: str, target_id: int,
                                   source_created_at: str = Query(min_length=1, max_length=80),
                                   target_created_at: str = Query(min_length=1, max_length=80)):
        with app.state.db.write() as conn:
            clear_relation_override(conn, kind, record_id, target, target_id,
                                    source_created_at=source_created_at, target_created_at=target_created_at)
        return Response(status_code=204)

    @app.post("/api/records/{kind}/batch-review")
    def bulk_review(kind: str, form: BulkReviewForm):
        ensure_kind(kind)
        if form.target not in {"approved", "ignored"}:
            raise ValueError("批量操作支持通过或忽略")
        if form.ids is not None or form.filtered == bool(form.targets):
            raise ValueError("请选择记录或明确使用当前筛选条件")
        return {"updated": batch_review(app.state.db, kind, form.target,
                    targets=[target.model_dump() for target in form.targets] if form.targets else None,
                    query=form.q.strip(), review=filter_review(form.review), unit_scope=form.unit_scope,
                    profile_state=form.profile_state, core_problem_state=form.core_problem_state, unit_id=form.unit_id,
                    year_from=form.year_from, year_to=form.year_to, link_review=form.link_review)}

    @app.post("/api/enrich/{kind}")
    def enrich_data(kind: str, form: EnrichForm):
        return enrich_records(app.state.db, kind=kind, **form.model_dump())

    @app.post("/api/enrich/papers/jobs", status_code=202)
    def start_paper_enrichment(form: PaperEnrichmentForm):
        if form.ids is not None or form.filtered == bool(form.targets):
            raise ValueError("请选择论文或明确使用当前筛选条件")
        return app.state.paper_enrichment.start(
                                                targets=[target.model_dump() for target in form.targets] if form.targets else None,
                                                query=form.q.strip(), review=filter_review(form.review),
                                                core_problem_state=form.core_problem_state, unit_id=form.unit_id,
                                                year_from=form.year_from, year_to=form.year_to,
                                                link_review=form.link_review)

    @app.get("/api/enrich/papers/jobs/current")
    def get_paper_enrichment():
        return app.state.paper_enrichment.snapshot()

    @app.post("/api/enrich/papers/jobs/{job_id}/stop", status_code=202)
    def stop_paper_enrichment(job_id: str):
        return app.state.paper_enrichment.cancel(job_id)

    @app.delete("/api/records/{kind}/{record_id}", status_code=204)
    def remove_record(kind: str, record_id: int, expected_updated_at: str | None = None, block_recrawl: bool = True):
        ensure_kind(kind)
        delete_record(app.state.db, kind, record_id, expected_updated_at, block_recrawl=block_recrawl)
        return Response(status_code=204)

    @app.get("/api/tombstones")
    def get_tombstones(kind: str | None = None):
        if kind is not None:
            ensure_kind(kind)
        return list_tombstones(app.state.db, kind)

    @app.post("/api/tombstones/restore")
    def restore_blocked_record(form: RestoreTombstoneForm):
        ensure_kind(form.kind)
        return {"restored": restore_tombstone(app.state.db, form.kind, form.key)}

    @app.get("/api/records/{kind}/{record_id}/attachments")
    def record_attachments(kind: str, record_id: int):
        ensure_kind(kind)
        return list_attachments(app.state.db, kind, record_id)

    @app.post("/api/records/{kind}/{record_id}/attachments", status_code=201)
    def attach_file(kind: str, record_id: int, file: UploadFile = File(...),
                    expected_updated_at: str | None = Form(default=None)):
        ensure_kind(kind)
        try:
            duplicate = upload_original(app.state.db, kind, record_id, file, expected_updated_at)
        finally:
            file.file.close()
        return {"duplicate": duplicate, "attachment_list": list_attachments(app.state.db, kind, record_id),
                "record": record_detail(kind, record_id)}

    @app.get("/api/attachments/{attachment_id}")
    def fetch_attachment(attachment_id: int, inline: bool = False):
        db = app.state.db
        with db.engine.connect() as conn:
            file = conn.execute(select(attachments).where(attachments.c.id == attachment_id)).mappings().one_or_none()
        path = original_path(db, file["relative_path"]) if file else None
        if path is None or file["fetch_status"] not in {"manual", "downloaded"}:
            raise NotFound("本地原件不存在")
        preview = inline and file["mime_type"] in IMAGE_TYPES
        return FileResponse(path, filename=file["filename"], media_type=file["mime_type"] if preview else "application/octet-stream",
                            content_disposition_type="inline" if preview else "attachment",
                            headers={"X-Content-Type-Options": "nosniff"})

    @app.get("/api/import/status")
    def import_status():
        return {"can_preview": True, "can_write": excel_import_write_enabled()}

    @app.get("/api/import/template")
    def import_template():
        return Response(template_xlsx(),
                        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                        headers=attachment(TEMPLATE_NAME))

    @app.post("/api/import/xlsx")
    def import_workbook(file: UploadFile = File(...), dry_run: bool = Form(True),
                         review_status: str = Form("pending"), overwrite_review: bool = Form(False),
                         expected_plan: str | None = Form(None)):
        try:
            if not (file.filename or "").lower().endswith(".xlsx"):
                raise ValueError("请选择 .xlsx 工作簿")
            db = app.state.db
            if dry_run:
                with db.preview_copy(require_existing=True) as preview:
                    return import_xlsx(preview, file.file, review_status=review_status, overwrite_review=overwrite_review)
            require_excel_import_write_enabled()
            if not expected_plan:
                raise Conflict("请先预检工作簿，再确认导入")
            return import_xlsx(db, file.file, dry_run=False, review_status=review_status,
                               overwrite_review=overwrite_review, expected_plan=expected_plan)
        finally:
            file.file.close()

    @app.get("/api/export/xlsx")
    def export_xlsx(review: str | None = None, strict: bool = False, scope: str = "all", kind: str | None = None,
                    q: str = "", unit_scope: str = "all", profile_state: str = "all", core_problem_state: str = "all",
                    unit_id: int | None = None, year_from: int | None = None, year_to: int | None = None,
                    link_review: LinkReview = "all"):
        school = school_scope(scope)
        if kind is not None and kind not in EXCEL_NAMES:
            raise ValueError("无法识别 Excel 导出类别")
        payload, count = excel_file(app.state.db, filter_review(review), strict=strict, with_count=True,
                                    school=school, kind=kind, query=q.strip(), unit_scope=unit_scope,
                                    profile_state=profile_state, core_problem_state=core_problem_state, unit_id=unit_id,
                                    year_from=year_from, year_to=year_to, link_review=link_review)
        filename = excel_filename(kind or ("research" if school else "all"))
        return Response(payload, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                        headers=attachment(filename) | {"X-Truncated-Records": str(count)})

    @app.post("/api/export/bundle")
    @app.get("/api/export/bundle")
    def export_bundle(request: Request, review: str | None = None, strict: bool = False, scope: str = "all", include_originals: bool = True,
                      prepare: bool = False):
        if prepare and request.method != "POST":
            return JSONResponse({"detail": "预生成下载需使用 POST"}, status_code=405)
        if prepare:
            with app.state.prepared_exports.reserve():
                info = build_bundle(review, strict, scope, include_originals, True)
                return JSONResponse(info, headers={"Cache-Control": "no-store"})
        return build_bundle(review, strict, scope, include_originals, False)

    def build_bundle(review, strict, scope, include_originals, prepare):
        school = school_scope(scope) if scope != "policies" else False
        as_of = local_date()
        path, count = bundle_file(app.state.db, filter_review(review), strict, scope=scope, as_of=as_of,
                                  include_originals=include_originals)
        label = "华东师大扶持政策" if scope == "policies" else "华东师大学校侧知识库" if school else "华东师大科技园知识库"
        filename = f"{label}交付包_{as_of.replace('-', '')}.zip"

        if prepare:
            return app.state.prepared_exports.register(path, filename, "application/zip", count)
        return BundleDownload(path, attachment(filename) | {"X-Truncated-Records": str(count)})

    @app.post("/api/export/bundle/prepare")
    def prepare_bundle(review: str | None = None, strict: bool = False, scope: str = "all", include_originals: bool = True):
        with app.state.prepared_exports.reserve():
            info = build_bundle(review, strict, scope, include_originals, True)
            return JSONResponse({"download_url": info["url"], "truncated": info["truncated"]},
                                headers={"Cache-Control": "no-store"})

    @app.post("/api/export/jsonl/{kind}")
    @app.get("/api/export/jsonl/{kind}")
    def export_jsonl(request: Request, kind: str, review: str | None = None, prepare: bool = False):
        choices = {"research": ("科研成果库", tuple(SCHOOL_KINDS)), "all": ("全库", tuple(SPECS))}
        if kind in choices:
            name, targets = choices[kind]
        else:
            ensure_kind(kind)
            name, targets = SPECS[kind].label, (kind,)
        review = filter_review(review)
        filename = f"{name}.jsonl"
        if prepare:
            if request.method != "POST":
                return JSONResponse({"detail": "预生成下载需使用 POST"}, status_code=405)
            with app.state.prepared_exports.reserve():
                path = jsonl_file(app.state.db, targets, review)
                return JSONResponse(app.state.prepared_exports.register(path, filename, "application/x-ndjson"),
                                    headers={"Cache-Control": "no-store"})
        return StreamingResponse(jsonl_download(app.state.db, targets, review), media_type="application/x-ndjson",
                                 headers=attachment(filename))

    @app.get("/api/export/download/{token}")
    def prepared_download(token: str):
        path, filename, media_type, truncated = app.state.prepared_exports.take(token)
        def chunks():
            try:
                with path.open("rb") as stream:
                    yield from iter(lambda: stream.read(1024 * 1024), b"")
            finally:
                path.unlink(missing_ok=True)

        return StreamingResponse(chunks(), media_type=media_type, headers=attachment(filename) | {
            "Cache-Control": "no-store", "Content-Length": str(path.stat().st_size),
            "X-Truncated-Records": str(truncated)},
            background=BackgroundTask(path.unlink, missing_ok=True))

    @app.post("/api/demo/seed")
    def seed_example(form: dict):
        return seed(app.state.db)

    @app.get("/api/health")
    def health():
        return {"status": "ok"}

    return app


app = create_app()
