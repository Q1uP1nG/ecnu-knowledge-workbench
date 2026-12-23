import re
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from threading import Event, Lock
from zoneinfo import ZoneInfo

import httpx
from .network import GuardedClient
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.combining import OrTrigger
from apscheduler.triggers.cron import CronTrigger
from sqlalchemy import insert, select, update
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from .collectors import COLLECTORS
from .collectors.base import public_url
from .collectors.faculty import clean_faculty_keywords
from .attachments import register_original
from .db import finish_write, digest, faculty_keyword_states, faculty_profile_checks, logs, now, records, runs, sources
from .enrich import BaseEnricher, FACULTY_DETAIL, FACULTY_KEYWORDS
from .errors import Cancelled, NotFound
from .policy_identity import wechat_batch
from .faculty_keyword_model import KeywordModel, KeywordProviderError, TIMEOUT, deepseek_keyword_key, public_research_source
from .research_refresh import refresh_links, refresh_status, request_refresh
from .schema import SPECS
from .store import Conflict, upsert_entry
from .patent_text import patent_text, suspect_fields

STATUS_KEYS = ("inserted", "updated", "skipped", "failed")
OPTIONS = {
    "ecnu_library_patents": {},
    "ecnu_crossref": {"max_papers": (0, 200000)},
    "ecnu_ops_patents": {"from_date": ()},
    "ecnu_patent_pool": {},
    "ecnu_faculty": {"max_units": (0, 1000), "max_teachers_per_unit": (0, 10000),
                     "skip_recent_days": (0, 3650)},
    "ecnu_openalex_papers": {"max_papers": (0, 200000), "publication_year": (1600, 2200),
                             "sync_strategy": ("publication", "updated"), "sort_order": ("asc", "desc"),
                             "from_updated_date": None, "download_attachments": bool},
    "ecnu_science_park": {"max_news_pages": (0, 250), "max_news_items": (0, 25000), "download_attachments": bool},
    "ecnu_kjc_transfer": {"max_notices": (0, 1000), "download_attachments": bool},
    "shanghai_policies": {"max_policies": (0, 1000), "download_attachments": bool},
    "ecnu_lens_patents": {"max_patents": (0, 200000), "publication_year": (1900, 2200),
                          "from_date": None, "sort_order": ("asc", "desc")},
    "ecnu_lens_scholar": {"max_papers": (0, 200000), "publication_year": (1900, 2200)},
}

def options_for(source_id, raw, *, scoped=False):
    allowed = OPTIONS[source_id]
    if not isinstance(raw, dict):
        raise ValueError("采集参数格式无效")
    result = {}
    for key, value in raw.items():
        if key == "unit_ids" and scoped and source_id == "ecnu_faculty":
            if not isinstance(value, list) or any(type(v) is not int or v <= 0 for v in value):
                raise ValueError("unit_ids 必须是院系 ID 列表")
            result[key] = list(dict.fromkeys(value))
        elif key == "replay_cache" and scoped:
            result[key] = bool(value)
        elif key == "policy_page_limit" and scoped and source_id == "shanghai_policies":
            if type(value) is not int or not 1 <= value <= 100:
                raise ValueError("政策采集每个栏目页数须为 1–100 的整数")
            result[key] = value
        elif key == "download_cached_attachments" and scoped and source_id == "shanghai_policies":
            if type(value) is not bool:
                raise ValueError("快照附件补下载需要选择开启或关闭")
            result[key] = value
        elif key == "wechat_links" and scoped and source_id == "shanghai_policies":
            wechat_batch(value)
            result[key] = value
        elif key == "supplement_only" and scoped and source_id == "ecnu_faculty":
            result[key] = bool(value)
        elif key not in allowed:
            raise ValueError(f"未知采集参数：{key}")
        elif key in {"from_updated_date", "from_date"}:
            if value:
                result[key] = date.fromisoformat(str(value)).isoformat()
            else:
                result[key] = None
        elif key in {"sync_strategy", "sort_order"}:
            if value not in allowed[key]:
                raise ValueError("同步策略无效")
            result[key] = value
        elif key == "download_attachments":
            if type(value) is not bool:
                raise ValueError("原件下载需要选择开启或关闭")
            result[key] = value
        elif key == "publication_year" and value in (None, ""):
            result[key] = None
        elif key.startswith("max_") and value in (None, ""):
            result[key] = 0
        else:
            low, high = allowed[key]
            if type(value) is not int or not low <= value <= high:
                raise ValueError(f"{key} 需要填写 {low}–{high} 的整数")
            result[key] = value
    if "policy_page_limit" in result and (result.get("replay_cache") or "wechat_links" in result):
        raise ValueError("快照重解析和微信采集不支持设置页数")
    if result.get("download_cached_attachments") and not result.get("replay_cache"):
        raise ValueError("补下载快照附件须同时开启快照重解析")
    if "wechat_links" in result and result.get("replay_cache"):
        raise ValueError("微信链接导入与快照重解析须分别运行")
    return result


class RunContext:
    def __init__(self, manager, source, run_id, started, mode, options, dry_run):
        self.db = manager.db
        self.stop = manager.stop
        self.enricher = manager.enricher
        self.keyword_model = None
        self.keyword_failures = 0
        self.source_id = source["id"]
        self.config = self.db.config["sources"][self.source_id]
        self.prior = source["cursor_json"]
        self.previous_cursor = dict(self.prior)
        self.run_id = run_id
        self.started_at = started
        self.mode = mode
        self.options = options
        self.dry_run = dry_run
        self.partial = False
        self.counts = dict.fromkeys(STATUS_KEYS, 0)
        self.messages = []
        self.last_asset_at = 0
        self.last_cancel_check = 0

    def active(self, conn):
        row = conn.execute(select(runs.c.status, runs.c.cancel_requested_at).where(runs.c.id == self.run_id)).one_or_none()
        if not row or row.status != "running" or row.cancel_requested_at or self.stop.is_set():
            raise Cancelled("任务已中止")

    def log(self, level, message, url=""):
        row = dict(created_at=now(), level=level, message=str(message)[:2000], url=public_url(url) if url else "")
        if self.dry_run:
            self.messages.append(row)
        else:
            with self.db.write() as conn:
                self.active(conn)
                conn.execute(insert(logs).values(run_id=self.run_id, **row))
                conn.execute(update(runs).where(runs.c.id == self.run_id).values(heartbeat_at=row["created_at"]))

    def heartbeat(self):
        if self.stop.is_set():
            raise Cancelled("工作台正在关闭")
        if not self.dry_run:
            with self.db.write() as conn:
                self.active(conn)
                conn.execute(update(runs).where(runs.c.id == self.run_id).values(heartbeat_at=now()))

    def check_cancelled(self):
        if self.stop.is_set():
            raise Cancelled("工作台正在关闭")
        checked_at = time.monotonic()
        if not self.dry_run and checked_at - self.last_cancel_check >= 0.25:
            with self.db.engine.connect() as conn:
                self.active(conn)
            self.last_cancel_check = checked_at

    def asset_wait(self):
        self.heartbeat()
        delay = self.db.config["http"]["interval_seconds"] - (time.monotonic() - self.last_asset_at)
        if delay > 0:
            self.wait(delay)
        self.last_asset_at = time.monotonic()

    def wait(self, seconds):
        deadline = time.monotonic() + seconds
        while (remaining := deadline - time.monotonic()) > 0:
            if self.stop.wait(min(remaining, 0.5)):
                raise Cancelled("工作台正在关闭")
            if not self.dry_run:
                with self.db.engine.connect() as conn:
                    self.active(conn)

    def checkpoint(self, strategy, value, **other):
        if not self.dry_run:
            with self.db.write() as conn:
                self.active(conn)
                prior = self.prior | {strategy: value} | other
                conn.execute(update(sources).where(sources.c.id == self.source_id).values(cursor_json=prior))
            self.prior = prior

    def count(self, key):
        if self.dry_run:
            self.counts[key] += 1
            return
        with self.db.write() as conn:
            self.active(conn)
            committed = self.counts.copy()
            committed[key] += 1
            conn.execute(update(runs).where(runs.c.id == self.run_id).values(**committed, heartbeat_at=now()))
        self.counts[key] = committed[key]

    def failure(self, message, url=""):
        self.count("failed")
        self.log("error", message, url)

    def emit(self, entry):
        if self.stop.is_set():
            raise Cancelled("工作台正在关闭")
        inactive = entry.kind == "patents" and entry.values.get("法律状态") == "无效"
        if (entry.kind == "patents" and entry.values.get("法律状态") != "授权"
                and (not inactive or self.dry_run or self.options.get("replay_cache"))):
            self.count("skipped")
            return "skipped"
        if entry.kind == "patents" and not inactive:
            bad = suspect_fields({k: patent_text(v) for k, v in entry.values.items()})
            if bad:
                self.log("warning", f"专利 {entry.values.get('专利号')} 疑似缺字、乱码或图片占位，"
                         f"跳过新记录或保留已有字段（{'、'.join(sorted(bad))}），请复核", entry.url)
                if self.dry_run:
                    self.count("skipped")
                    return "skipped"
        if self.enricher is not None and not inactive:
            additions = self.enricher.enrich(entry.kind, dict(entry.values), entry.url)
            entry = replace(entry, values=entry.values | {name: value for name, value in additions.items()
                                                        if entry.values.get(name) is None and
                                                        not (entry.kind == "faculty" and name == FACULTY_KEYWORDS)})
        if self.dry_run:
            self.count("inserted")
            self.log("info", f"试解析 {entry.kind} · {next(iter(entry.values.values()), '')}", entry.url)
            return "inserted"
        created_at = None
        prior_faculty = {} if entry.faculty_research_source and not self.options.get("replay_cache") else None
        with self.db.write() as conn:
            self.active(conn)
            result, record_id = upsert_entry(conn, self.source_id, entry, return_id=True, prior_faculty=prior_faculty,
                                             live_collection=not self.options.get("replay_cache"))
            if record_id and (entry.attachments or prior_faculty is not None):
                table = records[entry.kind]
                created_at = conn.scalar(select(table.c.created_at).where(table.c.id == record_id))
            if prior_faculty is not None and created_at is not None:
                self.mark_faculty_keyword_update(conn, entry, record_id, prior_faculty)
            if entry.kind in {"faculty", "papers", "patents"} and result in {"inserted", "updated"}:
                request_refresh(conn)
            committed = self.counts.copy()
            committed[result] += 1
            stamp = now()
            if entry.kind == "faculty" and record_id and entry.checked_profile_keys:
                for key in entry.checked_profile_keys:
                    stmt = sqlite_insert(faculty_profile_checks).values(
                        profile_key=key, faculty_id=record_id, checked_at=stamp)
                    conn.execute(stmt.on_conflict_do_update(index_elements=["profile_key"],
                        set_={"faculty_id": record_id, "checked_at": stamp}))
            conn.execute(update(runs).where(runs.c.id == self.run_id).values(**committed, heartbeat_at=stamp))
            if result != "skipped":
                conn.execute(insert(logs).values(run_id=self.run_id, level="info", created_at=stamp,
                    message=f'{"新增" if result == "inserted" else "更新"} {SPECS[entry.kind].label} · {entry.values.get(SPECS[entry.kind].title, "")}',
                    url=public_url(entry.url)))
        self.counts[result] = committed[result]
        if created_at is not None:
            for original in entry.attachments:
                register_original(self.db, entry.kind, record_id, original, self, created_at=created_at)
        if self.keyword_model and prior_faculty is not None and created_at is not None:
            self.extract_faculty_keywords(entry, record_id, created_at)
        return result

    def mark_faculty_keyword_update(self, conn, entry, record_id, prior):
        table = records["faculty"]
        states = faculty_keyword_states
        values, locks = conn.execute(select(table.c["values"], table.c.locked_fields)
                                     .where(table.c.id == record_id)).one()
        url, supplied = entry.faculty_research_source
        detail = supplied.strip()
        if ({FACULTY_DETAIL, FACULTY_KEYWORDS} & set(locks) or values.get(FACULTY_DETAIL) != detail
                or not public_research_source(values, url)):
            return
        state = conn.execute(select(states).where(states.c.faculty_id == record_id)).mappings().one_or_none()
        if state is None:
            pending = not values.get(FACULTY_KEYWORDS) or prior.get("detail", detail) != detail
            conn.execute(sqlite_insert(states).values(faculty_id=record_id, pending=pending,
                         completed_hash=None if pending else digest(detail)).on_conflict_do_nothing())
        elif state["completed_hash"] != digest(detail) or not values.get(FACULTY_KEYWORDS):
            conn.execute(update(states).where(states.c.faculty_id == record_id).values(pending=True))

    def extract_faculty_keywords(self, entry, record_id, created_at):
        url, detail = entry.faculty_research_source
        detail = detail.strip()
        table = records["faculty"]
        with self.db.engine.connect() as conn:
            row = conn.execute(select(table).where(table.c.id == record_id,
                                                   table.c.created_at == created_at)).mappings().one_or_none()
            pending = conn.scalar(select(faculty_keyword_states.c.pending)
                                  .where(faculty_keyword_states.c.faculty_id == record_id))
        if not row or {FACULTY_DETAIL, FACULTY_KEYWORDS} & set(row["locked_fields"]):
            return
        values = row["values"]
        if not pending or values.get(FACULTY_DETAIL) != detail:
            return
        source = public_research_source(values, url)
        if not source:
            return
        self.heartbeat()
        try:
            keywords = clean_faculty_keywords(self.keyword_model.extract(source), values.get("姓名"), model_output=True)
        except KeywordProviderError as exc:
            self.keyword_failures += 1
            if self.keyword_failures >= 3:
                self.keyword_model = None
                self.log("warning", f"{exc}，连续失败 3 次，本轮暂停关键词提取，采集继续")
            else:
                self.log("warning", f"{exc}，当前教师关键词保留原值，采集继续")
            return
        self.keyword_failures = 0
        if not keywords:
            return
        with self.db.write() as conn:
            self.active(conn)
            if keywords == values.get(FACULTY_KEYWORDS):
                unchanged = conn.scalar(select(table.c.id).where(
                    table.c.id == record_id, table.c.created_at == created_at, table.c.updated_at == row["updated_at"]))
                if unchanged:
                    conn.execute(update(faculty_keyword_states).where(faculty_keyword_states.c.faculty_id == record_id)
                                 .values(completed_hash=digest(detail), pending=False))
                return
            saved = conn.execute(update(table).where(
                table.c.id == record_id, table.c.created_at == row["created_at"],
                table.c.updated_at == row["updated_at"],
            ).values(values=values | {FACULTY_KEYWORDS: keywords}, updated_at=now()))
            if saved.rowcount:
                conn.execute(update(faculty_keyword_states).where(faculty_keyword_states.c.faculty_id == record_id)
                             .values(completed_hash=digest(detail), pending=False))
                request_refresh(conn)


class RunManager:
    def __init__(self, db, enricher: BaseEnricher | None = None):
        self.db = db
        self.stop = Event()
        self.enricher = enricher

    def _reap_stale_runs(self, conn, stamp, source_id=None):
        stale = (datetime.now(timezone.utc) - timedelta(minutes=15)).isoformat(timespec="microseconds")
        query = select(runs.c.id, runs.c.cancel_requested_at).where(
            runs.c.status == "running", runs.c.heartbeat_at < stale)
        if source_id is not None:
            query = query.where(runs.c.source_id == source_id)
        for run_id, request in conn.execute(query).all():
            conn.execute(update(runs).where(runs.c.id == run_id).values(
                status="cancelled" if request else "failed", finished_at=stamp,
                failed=runs.c.failed if request else runs.c.failed + 1))
            conn.execute(insert(logs).values(run_id=run_id, level="error", created_at=stamp,
                                             message="任务心跳超时，后续运行会从可恢复进度继续"))

    def reap_stale_runs(self):
        with self.db.write() as conn:
            self._reap_stale_runs(conn, now())

    def claim(self, source_id, mode, trigger):
        self.db.source(source_id)
        with self.db.write() as conn:
            stamp = now()
            if trigger == "schedule" and not conn.scalar(select(sources.c.enabled).where(sources.c.id == source_id)):
                raise Conflict("此来源未启用定时采集")
            self._reap_stale_runs(conn, stamp, source_id)
            if conn.scalar(select(runs.c.id).where(runs.c.source_id == source_id, runs.c.status == "running")):
                raise Conflict("此来源正在采集")
            return conn.execute(insert(runs).values(source_id=source_id, mode=mode, trigger=trigger,
                status="running", started_at=stamp, heartbeat_at=stamp)).inserted_primary_key[0], stamp

    def cancel(self, run_id):
        with self.db.write() as conn:
            row = conn.execute(select(runs).where(runs.c.id == run_id)).mappings().one_or_none()
            if not row:
                raise NotFound("任务不存在")
            if row["status"] not in {"running", "cancelled"}:
                raise Conflict("只可中止运行中的任务")
            if row["status"] == "running" and not row["cancel_requested_at"]:
                stamp = now()
                conn.execute(update(runs).where(runs.c.id == run_id).values(cancel_requested_at=stamp))
                conn.execute(insert(logs).values(run_id=run_id, level="info", created_at=stamp, message="已请求中止任务"))
            return {"id": run_id, "status": row["status"]}

    def execute(self, source_id, mode="incremental", *, overrides=None, unlimited=False, dry_run=False,
                trigger="cli", claim=None):
        source = self.db.source(source_id)
        scoped = options_for(source_id, overrides or {}, scoped=True)
        if "wechat_links" in scoped:
            mode = "wechat"
        run_id, started = (None, now()) if dry_run else (claim or self.claim(source_id, mode, trigger))
        if not dry_run and claim is None:
            source = self.db.source(source_id)
        options = source["options"] | scoped
        if "wechat_links" in options or options.get("download_cached_attachments"):
            options["download_attachments"] = True
        if unlimited:
            options = {key: 0 if key.startswith("max_") else value for key, value in options.items()}
        ctx = RunContext(self, source, run_id, started, mode, options, dry_run)
        start = time.monotonic()
        fatal_error = None
        interrupted = False
        try:
            label = "批量导入微信文章" if mode == "wechat" else "增量采集" if mode == "incremental" else "全量采集"
            ctx.log("info", f"开始{label}" + (" · dry-run" if dry_run else ""))
            try:
                keyword_key = (deepseek_keyword_key() if source_id == "ecnu_faculty" and not (
                    dry_run or options.get("replay_cache")) else "")
                keyword_client = nullcontext()
                if keyword_key:
                    try:
                        keyword_client = GuardedClient(timeout=TIMEOUT, trust_env=False,
                                                      limits=httpx.Limits(max_keepalive_connections=0))
                    except (OSError, ValueError):
                        ctx.log("warning", "DeepSeek 关键词连接初始化失败，本次采集继续，关键词保留原值")
                with keyword_client as client, COLLECTORS[source_id](ctx) as collector:
                    if client is not None:
                        ctx.keyword_model = KeywordModel(client, keyword_key, cancel=ctx.check_cancelled, wait=ctx.wait)
                    collector.collect()
            except Cancelled:
                raise
            except Exception as exc:
                fatal_error = (str(exc) or type(exc).__name__)[:2000]
                ctx.failure(fatal_error)
        except (Cancelled, KeyboardInterrupt):
            interrupted = True
        status = ("cancelled" if interrupted else "failed" if fatal_error else
                  "partial" if ctx.counts["failed"] or ctx.partial else "succeeded")
        elapsed = round((time.monotonic() - start) * 1000)
        summary = (f'新增 {ctx.counts["inserted"]} · 更新 {ctx.counts["updated"]} · '
                   f'跳过 {ctx.counts["skipped"]} · 失败 {ctx.counts["failed"]}')
        if dry_run:
            ctx.log("info", summary)
        else:
            def finish():
                nonlocal status
                stamp = now()
                with self.db.write() as conn:
                    run = conn.execute(select(runs.c.status, runs.c.cancel_requested_at).where(runs.c.id == run_id)).one()
                    if run.status != "running":
                        return {"id": run_id, "status": run.status, "elapsed_ms": elapsed, **ctx.counts}
                    if run.cancel_requested_at or self.stop.is_set():
                        status = "cancelled"
                    end_message = "任务已中止，后续可从已保存进度继续" if status == "cancelled" else "采集结束"
                    conn.execute(insert(logs).values(run_id=run_id, level="info", created_at=stamp,
                        message=f"{end_message} · {summary}"))
                    conn.execute(update(runs).where(runs.c.id == run_id).values(
                        **ctx.counts, status=status, elapsed_ms=elapsed, heartbeat_at=stamp, finished_at=stamp))
                    if status in {"succeeded", "partial"} and not ctx.counts["failed"] and not options.get("replay_cache") and "wechat_links" not in options:
                        timestamps = {"last_batch_at": stamp}
                        if status == "succeeded" and not options.get("unit_ids"):
                            timestamps["last_synced_at"] = stamp
                        conn.execute(update(sources).where(sources.c.id == source_id).values(**timestamps))
            early = finish_write(finish)
            if early is not None:
                return early
        return {"id": run_id, "status": status, "elapsed_ms": elapsed, **ctx.counts,
                **({"error": fatal_error} if fatal_error else {}),
                **({"logs": ctx.messages} if dry_run else {})}


def cron_trigger(value, tz):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9*/,\-]+(?:\s+[0-9*/,\-]+){4}", value.strip()):
        raise ValueError("Cron 需要填写 5 段数字表达式")
    minute, hour, day, month, dow = value.split()
    # APScheduler numbers weekdays Monday–Sunday, while crontab uses Sunday–Saturday.
    if dow != "*":
        supported = set()
        for piece in dow.split(","):
            base, _, step = piece.partition("/")
            if step and int(step) < 1:
                raise ValueError("Cron 步长须大于零")
            start, end = (0, 6) if base == "*" else (
                tuple(map(int, base.split("-"))) if "-" in base else (int(base), 6 if step else int(base)))
            if not 0 <= start <= end <= 7:
                raise ValueError("Cron 星期须在 0–7")
            supported.update((number - 1) % 7 for number in range(start, end + 1, int(step or 1)))
        dow = ",".join(map(str, sorted(supported)))
    common = dict(minute=minute, hour=hour, month=month, timezone=tz)
    if day != "*" and dow != "*":
        return OrTrigger([CronTrigger(day=day, **common), CronTrigger(day_of_week=dow, **common)])
    return CronTrigger(day=day, day_of_week=dow, **common)


class Scheduler:
    def __init__(self, manager):
        self.manager = manager
        self.timezone = ZoneInfo(manager.db.config["timezone"])
        self.cron = BackgroundScheduler(timezone=self.timezone)
        self.pool = ThreadPoolExecutor(max_workers=len(COLLECTORS), thread_name_prefix="collector")
        self.config_lock = Lock()

    def start(self):
        self.manager.reap_stale_runs()
        self.cron.add_job(self.manager.reap_stale_runs, "interval", seconds=30, coalesce=True)
        self.cron.add_job(self.run_research, "interval", seconds=15, coalesce=True)
        self.cron.start()
        for key in COLLECTORS:
            self.configure(self.manager.db.source(key))

    def close(self):
        self.manager.stop.set()
        if self.cron.running:
            self.cron.shutdown(wait=True)
        self.pool.shutdown(wait=True)

    def configure(self, source):
        key = source["id"]
        if source["enabled"]:
            self.cron.add_job(self.scheduled_run, cron_trigger(source["cron"], self.timezone), id=key,
                              args=(key,), replace_existing=True, coalesce=True, misfire_grace_time=300)
        elif self.cron.get_job(key):
            self.cron.remove_job(key)

    def save_source(self, key, changes):
        db = self.manager.db
        with self.config_lock:
            with db.write() as conn:
                conn.execute(update(sources).where(sources.c.id == key).values(**changes))
            source = db.source(key)
            self.configure(source)
            return source | {"next_run": self.next_run(key)}

    def scheduled_run(self, key):
        try:
            self.enqueue(key, "incremental", trigger="schedule")
        except Conflict:
            pass

    def enqueue(self, source_id, mode, *, overrides=None, unlimited=False, trigger="web"):
        options_for(source_id, overrides or {}, scoped=True)
        claim = self.manager.claim(source_id, mode, trigger)
        try:
            self.pool.submit(self.manager.execute, source_id, mode, overrides=overrides, unlimited=unlimited,
                             trigger=trigger, claim=claim)
        except BaseException:
            with self.manager.db.write() as conn:
                conn.execute(update(runs).where(runs.c.id == claim[0], runs.c.status == "running").values(
                    status="failed", finished_at=now(), heartbeat_at=now()))
            raise
        return claim[0]

    def run_research(self):
        if not self.manager.stop.is_set() and refresh_status(self.manager.db)["status"] == "pending":
            refresh_links(self.manager.db, stop=self.manager.stop)

    def retry_research(self):
        with self.manager.db.write() as conn:
            request_refresh(conn, retry=True)
        return self.pool.submit(refresh_links, self.manager.db, stop=self.manager.stop)

    def next_run(self, key):
        job = self.cron.get_job(key)
        return job.next_run_time.isoformat() if job and job.next_run_time else None
