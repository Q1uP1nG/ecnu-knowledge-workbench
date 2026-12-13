import logging
from threading import Event, Lock, Thread
from uuid import uuid4

import httpx
from .network import GuardedClient
from sqlalchemy import select

from . import enrich
from .db import records
from .errors import Cancelled, NotFound
from .store import Conflict, check_bulk_targets, record_filters, unit_record_filter


logger = logging.getLogger(__name__)
BATCH_SIZE = 5
ACTIVE = {"running", "cancelling"}
MAX_PROVIDER_FAILURES = 3
MAX_RATE_LIMIT_WAIT = 60


class PaperEnrichmentTask:
    def __init__(self, db):
        self.db = db
        self.lock = Lock()
        self.stop = Event()
        self.start_lock = Lock()
        self.closed = False
        self.thread = None
        self.job = None

    def snapshot(self):
        with self.lock:
            return self.job.copy() if self.job else None

    def start(self, *, ids=None, targets=None, query="", review=None, core_problem_state="all", unit_id=None,
              year_from=None, year_to=None, link_review="all"):
        if not self.start_lock.acquire(blocking=False):
            raise Conflict("已有论文整理任务正在启动")
        try:
            if self.closed or self.job and self.job["status"] in ACTIVE:
                raise Conflict("已有论文核心问题整理任务运行中，请等待完成或停止后再启动")
            table = records["papers"]
            if targets is not None:
                ids = [row["id"] for row in targets]
            if ids is not None:
                filters = [table.c.id.in_(ids), *record_filters(table, "", None, year_from=year_from,
                                                              year_to=year_to, link_review=link_review)]
            else:
                filters = record_filters(table, query, review, core_problem_state=core_problem_state,
                                         year_from=year_from, year_to=year_to, link_review=link_review)
            with self.db.engine.connect() as conn:
                conn.exec_driver_sql("BEGIN")
                if unit_id is not None:
                    match, _ = unit_record_filter(conn, "papers", unit_id)
                    filters.append(match)
                rows = conn.execute(select(table.c.id, table.c.created_at, table.c.updated_at)
                                    .where(*filters).order_by(table.c.id)).all()
                if targets is not None:
                    check_bulk_targets(targets, rows)
            if ids is not None and len(rows) != len(set(ids)):
                raise NotFound("选中的论文已有变动，请刷新列表后重试")
            if not rows:
                raise ValueError("当前范围内没有论文")

            client = GuardedClient(timeout=30, trust_env=False, limits=httpx.Limits(max_keepalive_connections=0))
            with self.lock:
                previous = self.job
                try:
                    model = enrich.LLMEnricher(client)
                    model.cancel = self.check_cancelled
                    self.stop.clear()
                    self.job = {"id": uuid4().hex, "status": "running", "total": len(rows), "processed": 0,
                                "updated": 0, "skipped": 0, "failed": 0, "error": "", "samples": ()}
                    planned = [(ident, created, updated if targets is not None else None) for ident, created, updated in rows]
                    thread = Thread(target=self._run, args=(planned, client, model), name="paper-enrichment", daemon=True)
                    thread.start()
                    self.thread = thread
                except Exception:
                    self.job = previous
                    client.close()
                    raise
                return self.job.copy()
        finally:
            self.start_lock.release()

    def cancel(self, job_id):
        with self.lock:
            if self.job is None or self.job["id"] != job_id:
                raise NotFound("论文核心问题整理任务不存在")
            if self.job["status"] in ACTIVE:
                self.stop.set()
                self.job["status"] = "cancelling"
            return self.job.copy()

    def check_cancelled(self):
        if self.stop.is_set():
            raise Cancelled("论文整理任务已取消")

    def close(self):
        with self.start_lock, self.lock:
            self.closed = True
            self.stop.set()
            thread = self.thread
        if thread:
            thread.join()

    def _run(self, targets, client, model):
        status = "succeeded"
        provider_state = {"consecutive": 0, "halt": ""}
        try:
            for offset in range(0, len(targets), BATCH_SIZE):
                if self.stop.is_set():
                    break
                applied, skipped, failed, error = self._batch(targets[offset:offset + BATCH_SIZE], model, provider_state)
                with self.lock:
                    remaining = 3 - len(self.job["samples"])
                    self.job["samples"] += tuple({
                        "id": row["id"], "title": row["values"].get("论文标题", ""),
                        "abstract": enrich.paper_evidence(row["values"])["技术摘要"],
                        "core_problem": proposed[enrich.PAPER_FIELD],
                    } for row, proposed in applied[:remaining] if enrich.PAPER_FIELD in proposed)
                    self.job["updated"] += len(applied)
                    self.job["skipped"] += skipped
                    self.job["failed"] += failed
                    self.job["processed"] += len(applied) + skipped + failed
                    if error:
                        self.job["error"] = error
                if provider_state["halt"]:
                    status = "provider_failed"
                    break
        except Exception:
            logger.exception("论文核心问题任务意外中断")
            status = "failed"
        finally:
            try:
                client.close()
            finally:
                with self.lock:
                    if status == "provider_failed":
                        status = "partial" if self.job["updated"] else "failed"
                        self.job["error"] = provider_state["halt"]
                    elif status == "failed":
                        self.job["error"] = "整理任务意外中断，已写入的结果保留"
                    elif self.job["processed"] < self.job["total"]:
                        status = "cancelled"
                    elif self.job["failed"]:
                        status = "failed" if self.job["failed"] == self.job["total"] else "partial"
                    self.job["status"] = status

    def _request_result(self, model, evidence, state):
        for attempt in range(3):
            try:
                result = model.enrich("papers", evidence)
            except enrich.ModelProviderError as exc:
                if exc.status in (401, 403):
                    state["halt"] = f"{exc}，请核对模型凭据和权限"
                    raise
                if not exc.transient:
                    state["consecutive"] = 0
                    raise
                state["consecutive"] += 1
                if state["consecutive"] >= MAX_PROVIDER_FAILURES:
                    state["halt"] = f"{exc}，连续响应故障，任务已停止"
                    raise
                wait = exc.retry_after if exc.status == 429 and exc.retry_after is not None else 2 ** attempt
                if wait > MAX_RATE_LIMIT_WAIT:
                    state["halt"] = f"{exc}，限流等待超过任务预算，请稍后重试"
                    raise
                if self.stop.wait(wait):
                    raise Cancelled("论文整理任务已取消") from None
            except ValueError:
                state["consecutive"] += 1
                if state["consecutive"] >= MAX_PROVIDER_FAILURES:
                    state["halt"] = "连续响应格式无效，任务已停止"
                raise
            else:
                state["consecutive"] = 0
                return result

    def _batch(self, targets, model, provider_state):
        table = records["papers"]
        ids = [record_id for record_id, _, _ in targets]
        try:
            with self.db.engine.connect() as conn:
                rows = {row["id"]: row for row in conn.execute(select(table).where(
                    table.c.id.in_(ids), ~enrich.enrichment_blocked("papers", table))).mappings()}
        except Exception:
            logger.exception("读取本批待整理论文失败")
            return [], 0, len(ids), "读取本批论文失败"
        skipped = failed = 0
        changes, error = [], ""
        for record_id, created_at, expected in targets:
            if self.stop.is_set():
                break
            row = rows.get(record_id)
            if row is None or row["created_at"] != created_at or expected is not None and row["updated_at"] != expected:
                failed += 1
                error = "部分论文在整理时已变动，保留了最新记录"
                continue
            evidence = enrich.paper_evidence(row["values"]) if row is not None else {}
            if not evidence:
                skipped += 1
                continue
            try:
                proposed = self._request_result(model, evidence, provider_state)
            except Cancelled:
                break
            except ValueError as exc:
                failed += 1
                error = str(exc)
                if provider_state["halt"]:
                    break
                continue
            except Exception:
                logger.exception("生成论文 %s 的核心问题失败", record_id)
                failed += 1
                error = "模型整理失败"
                continue
            if proposed:
                changes.append((row, proposed))
            else:
                skipped += 1
        try:
            applied, conflicts = enrich.save_enrichment(self.db, "papers", changes, overwrite=True)
        except Exception:
            logger.exception("写入本批论文核心问题失败")
            return [], skipped, failed + len(changes), "写入本批论文失败"
        if conflicts:
            error = "部分论文在整理时已变动，保留了最新记录"
        return applied, skipped, failed + len(conflicts), error
