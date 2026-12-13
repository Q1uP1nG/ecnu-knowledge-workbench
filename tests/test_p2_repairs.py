import gzip
import json
import os
import sys
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO, StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from unittest import TestCase
from unittest.mock import Mock, patch
from zipfile import ZipFile

import httpx
from fastapi.testclient import TestClient
from openpyxl import Workbook
from sqlalchemy import select, update

import cli
from app.collectors.base import FetchError
from app.collectors.openalex import OpenAlexCollector
from app.db import Database, logs, now, paper_authorship_evidence, paper_authorship_latest, records, snapshots
from app.errors import Cancelled
from app.export import EXCEL_SHEETS, excel_file
from app.faculty_keyword_model import KeywordModel, KeywordProviderError, public_research_source
from app.importer import import_xlsx
from app.main import RecordForm, create_app
from app.network import CheckedHTTPTransport, ReadBudget
from app.paper_evidence import works_in_snapshot
from app.paper_faculty import find_source_work
from app.patent_documents import publication_document
from app.research_refresh import refresh_links, refresh_status
from app.runner import RunContext, RunManager
from app.schema import SPECS
from app.store import Entry, batch_review, list_records, save_record, upsert_entry


PAPERS = "ecnu_openalex_papers"


class P2Repairs(TestCase):
    def setUp(self):
        folder = self.enterContext(TemporaryDirectory())
        self.db = Database(Path(folder) / "fixture.sqlite3")
        self.addCleanup(self.db.engine.dispose)
        self.db.initialize()

    def collector(self, *, dry_run=False):
        manager = RunManager(self.db)
        ident, started = (None, now()) if dry_run else manager.claim(PAPERS, "incremental", "fixture")
        context = RunContext(manager, self.db.source(PAPERS), ident, started, "incremental", {}, dry_run)
        return OpenAlexCollector(context)

    def test_patent_preview_includes_computed_date_and_document_changes(self):
        old_number, new_number = "CN123456789A", "CN123456780A"
        document = publication_document(old_number, pub_date="2026-10-30")
        with self.db.write() as conn:
            _, ident = upsert_entry(conn, "ecnu_lens_patents", Entry("patents", "fixture:patent", {
                "专利名称": "换号测试", "专利号": "ZL202410000001.2", "公开/公告号": old_number,
                "公开/公告日": "2026-10-30"}, "", patent_documents=(document,)), return_id=True)
            code = conn.scalar(select(records["patents"].c.record_code).where(records["patents"].c.id == ident))
        book = Workbook()
        book.active.title = EXCEL_SHEETS["patents"]
        book.active.append([SPECS["patents"].code, "专利名称", "公开/公告号"])
        book.active.append([code, "换号测试", new_number])
        file = BytesIO()
        book.save(file)
        book.close()
        preview = import_xlsx(self.db, BytesIO(file.getvalue()))
        self.assertFalse(preview["errors"], preview)
        change, = preview["match_details"]
        self.assertIn("公开/公告日", change["cleared_fields"])
        documents = {(row["key"], row["operation"]) for row in change["related_changes"] if row["kind"] == "文献"}
        self.assertEqual(documents, {(old_number, "移除"), (new_number, "新增")})
        self.assertTrue(any(row["kind"] == "撤销编号" for row in change["related_changes"]))
        with patch.dict(os.environ, {"KB_ENABLE_EXCEL_IMPORT_WRITES": "1"}):
            applied = import_xlsx(self.db, BytesIO(file.getvalue()), dry_run=False, expected_plan=preview["plan"])
        self.assertTrue(applied["committed"])
        self.assertEqual(applied["match_details"], preview["match_details"])

    def test_legacy_research_preview_and_apply_both_initialize(self):
        with self.db.write() as conn:
            conn.exec_driver_sql("DROP TABLE research_refresh")
        for mode in ("--dry-run", "--apply"):
            args = ["cli.py", "--db", str(self.db.path), "refresh-research", mode]
            with patch.object(sys, "argv", args), patch.object(sys, "stdout", new_callable=StringIO) as output:
                self.assertEqual(cli.main(), 0)
                self.assertEqual(json.loads(output.getvalue())["status"], "succeeded")
        backups = list((self.db.path.parent / "backups").glob("before-schema-*.sqlite3"))
        self.assertEqual(len(backups), 1)

    def test_unchanged_collection_stays_idle_and_changed_evidence_queues(self):
        manager = RunManager(self.db)
        with patch.object(OpenAlexCollector, "collect", lambda self: None):
            self.assertEqual(manager.execute(PAPERS)["status"], "succeeded")
        self.assertEqual(refresh_status(self.db)["status"], "idle")
        collector = self.collector()
        body = self.authorship_body("甲学院")
        collector.snapshot("https://api.openalex.org/works", "window-a", body, "application/json", 200)
        first = refresh_status(self.db)["requested"]
        self.assertGreater(first, 0)
        collector.snapshot("https://api.openalex.org/works", "window-b", body, "application/json", 200)
        self.assertEqual(refresh_status(self.db)["requested"], first)
        collector.snapshot("https://api.openalex.org/works", "window-b", self.authorship_body("乙学院"),
                           "application/json", 200)
        self.assertEqual(refresh_status(self.db)["requested"], first + 1)

    def test_derived_plan_retries_if_a_writer_commits_during_calculation(self):
        table = records["papers"]
        row = save_record(self.db, "papers", None, RecordForm(values={"论文标题": "原题名"}))
        entered, release = Event(), Event()
        observations = []

        def plan(conn):
            values = conn.scalar(select(table.c["values"]).where(table.c.id == row["id"]))
            observations.append(values["论文标题"])
            if len(observations) == 1:
                entered.set()
                if not release.wait(5):
                    raise TimeoutError("等待并发写入")
            statement = update(table).where(table.c.id == row["id"]).values(values=values | {"技术摘要": values["论文标题"]})
            return values["论文标题"], [(statement, {})]

        with ThreadPoolExecutor(max_workers=2) as workers:
            pending = workers.submit(self.db.apply_research_plan, plan, dry_run=False)
            try:
                self.assertTrue(entered.wait(3))
                written = workers.submit(save_record, self.db, "papers", row["id"], RecordForm(values={"论文标题": "新题名"}))
                written.result(timeout=3)
            finally:
                release.set()
            self.assertEqual(pending.result(timeout=5), "新题名")
        self.assertEqual(observations, ["原题名", "新题名"])
        self.assertEqual(list_records(self.db, "papers")["items"][0]["values"]["技术摘要"], "新题名")

    @staticmethod
    def authorship_body(unit):
        return json.dumps({"results": [{"id": "https://openalex.org/W123", "doi": "https://doi.org/10.1000/index",
                          "authorships": [{"raw_author_name": "测试教师", "affiliations": [{
                              "raw_affiliation_string": unit}]}]}], "meta": {"count": 1}}).encode()

    def test_evidence_uses_newest_indexed_work_and_then_newer_unindexed_snapshot(self):
        with self.db.write() as conn:
            conn.execute(paper_authorship_evidence.insert().values(source_id=PAPERS, work_key="W123",
                observed_at="2000-01-01", snapshot_id=1, content_gzip=gzip.compress(self.authorship_body("旧院系"))))
        collector = self.collector()
        collector.snapshot("https://api.openalex.org/works", "page", self.authorship_body("新院系"), "application/json", 200)
        args = ({"openalex:W123"}, "doi:10.1000/index", PAPERS)
        with self.db.engine.connect() as conn, patch("app.paper_faculty.works_in_snapshot",
                wraps=works_in_snapshot) as read:
            self.assertIn("新院系", str(find_source_work(conn, *args)))
            self.assertEqual(read.call_count, 1)
            self.assertEqual(conn.scalar(select(paper_authorship_latest.c.doi)), "doi:10.1000/index")
        with self.db.write() as conn:
            conn.execute(snapshots.insert().values(source_id=PAPERS, url="https://api.openalex.org/works",
                request_url="", request_key="unindexed", content_hash="fixture", content_type="application/json",
                http_status=200, fetched_at="2099-01-01", last_seen_at="2099-01-01",
                content_gzip=gzip.compress(self.authorship_body("更新的院系"))))
        with self.db.engine.connect() as conn:
            self.assertIn("更新的院系", str(find_source_work(conn, *args)))

    def test_paper_indexes_cover_default_and_review_order_with_ties(self):
        table = records["papers"]
        for i in range(4):
            save_record(self.db, "papers", None, RecordForm(values={"论文标题": f"题名 {i}"}, review_status="approved"))
        with self.db.write() as conn:
            conn.execute(update(table).values(updated_at="2026-01-01"))
        with self.db.engine.connect() as conn:
            for suffix, expected in (("", "ix_kb_papers_updated_order"),
                                     ("WHERE review_status='approved'", "ix_kb_papers_review_updated_order")):
                plan = conn.exec_driver_sql(f"EXPLAIN QUERY PLAN SELECT * FROM kb_papers {suffix} "
                                            "ORDER BY updated_at DESC, id DESC LIMIT 2").all()
                self.assertIn(expected, str(plan))
                self.assertNotIn("TEMP B-TREE", str(plan))
        first = list_records(self.db, "papers", limit=2)["items"]
        second = list_records(self.db, "papers", review="approved", limit=2, offset=2)["items"]
        self.assertEqual([row["id"] for row in first + second], [4, 3, 2, 1])

    def test_search_uses_decoded_values_across_list_export_and_review(self):
        title = 'A Study of "Fine Detail"'
        save_record(self.db, "papers", None, RecordForm(values={"论文标题": title, "发表年份": 2026}))
        self.assertEqual(list_records(self.db, "papers", query=title)["total"], 1)
        self.assertEqual(list_records(self.db, "papers", query="发表年份")["total"], 0)
        with TestClient(create_app(self.db.path)) as client:
            response = client.get("/api/export/xlsx", params={"kind": "papers", "q": title})
            self.assertEqual(response.status_code, 200)
            self.assertEqual(import_xlsx(self.db, BytesIO(response.content))["tables"]["papers"]["will_skip"], 1)
        self.assertEqual(batch_review(self.db, "papers", "approved", query="发表年份"), 0)
        self.assertEqual(batch_review(self.db, "papers", "approved", query=title), 1)

    def test_deadline_covers_header_open_and_dns_and_honors_cancel(self):
        release, started, finished = Event(), Event(), Event()

        def stalled(*args, **kwargs):
            started.set()
            release.wait(2)
            finished.set()
            return httpx.Response(200, text="fixture")

        with httpx.Client(transport=httpx.MockTransport(stalled)) as client:
            try:
                with self.assertRaises(httpx.ReadTimeout):
                    ReadBudget(0.1, 1024).send(client, client.build_request("GET", "https://example.org"))
                self.assertTrue(started.is_set())
                self.assertFalse(finished.is_set())
            finally:
                release.set()
            self.assertTrue(finished.wait(1))

        resolve_started, release_dns = Event(), Event()

        def resolve(*_args, **_kwargs):
            resolve_started.set()
            release_dns.wait(2)
            return []

        def cancel():
            if resolve_started.is_set():
                raise Cancelled("fixture cancelled")

        with httpx.Client(transport=CheckedHTTPTransport({})) as client, patch("app.network.socket.getaddrinfo", resolve):
            try:
                with self.assertRaises(Cancelled):
                    ReadBudget(1, 1024, cancel).send(client, client.build_request("GET", "https://example.org"))
            finally:
                release_dns.set()

    def test_keyword_provider_distinguishes_malformed_and_empty_response(self):
        contents = iter([{}, {"topics": [3]}, {"topics": []}])

        def respond(_request):
            return httpx.Response(200, json={"choices": [{"finish_reason": "stop", "message": {
                "content": json.dumps(next(contents))}}]})

        with httpx.Client(transport=httpx.MockTransport(respond)) as client:
            model = KeywordModel(client, "fixture")
            for _ in range(2):
                with self.assertRaisesRegex(KeywordProviderError, "未按约定"):
                    model.extract("海洋生态学")
            self.assertIsNone(model.extract("海洋生态学"))

    def test_daily_sync_denied_falls_back_to_publication(self):
        collector = self.collector()
        collector.options["from_updated_date"] = "2025-01-01"
        calls = []

        def serve(request):
            calls.append(request.url.params["filter"])
            if len(calls) == 1:
                return httpx.Response(403, json={"message": "Daily sync requires key " + str(request.url)})
            return httpx.Response(200, json={"results": [], "meta": {"count": 0, "next_cursor": None}})

        with patch.dict("os.environ", OPENALEX_API_KEY="fake-test-secret"), httpx.Client(
                transport=httpx.MockTransport(serve)) as collector.client:
            collector.collect()
        self.assertEqual(len(calls), 2)
        self.assertIn("from_updated_date:", calls[0])
        self.assertIn("to_publication_date:", calls[1])
        with self.db.engine.connect() as conn:
            messages = " ".join(conn.scalars(select(logs.c.message)))
            self.assertIn("Daily Sync", messages)
            self.assertNotIn("fake-test-secret", messages)
            for raw in conn.scalars(select(snapshots.c.content_gzip)):
                self.assertNotIn(b"fake-test-secret", gzip.decompress(raw))

    def test_openalex_failure_snapshot_and_logs_keep_only_safe_diagnostics(self):
        collector = self.collector()
        url = "https://api.openalex.org/works"
        dummy_key, dummy_email = "credential-fixture", "fixture@example.org"
        collector.client = httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(403, json={
            "message": "Daily Sync unavailable " + str(request.url), "email": dummy_email})))
        self.addCleanup(collector.client.close)
        with self.assertRaisesRegex(FetchError, "Daily Sync") as caught:
            collector.fetch(url, params={"api_key": dummy_key, "mailto": dummy_email})
        collector.ctx.failure(str(caught.exception))
        with self.db.engine.connect() as conn:
            cached, request_url = conn.execute(select(snapshots.c.content_gzip, snapshots.c.request_url)).one()
            log = conn.scalar(select(logs.c.message))
        for output in (gzip.decompress(cached).decode(), request_url, log):
            self.assertNotIn(dummy_key, output)
            self.assertNotIn(dummy_email, output)
        self.assertIn("Daily Sync", log)

    def test_fullwidth_inline_redaction_preserves_research_text(self):
        source = {"姓名": "测试教师", "研究方向详述": "研究ＣＯ₂与海岸生态，邮件 ｔｅｓｔ＠ｅｘａｍｐｌｅ．ｏｒｇ，"
                  "电话＋８６－１３８１２３４５６７８；主页 ｈｔｔｐｓ：／／ｅｘａｍｐｌｅ．ｏｒｇ／ａ，方向是海洋生态学。"}
        output = public_research_source(source, "https://faculty.ecnu.edu.cn/fixture")
        self.assertIn("ＣＯ₂与海岸生态", output)
        self.assertIn("方向是海洋生态学", output)
        self.assertEqual(output.count("[已隐去]"), 3)
        self.assertNotIn("＠", output)

    def test_prepared_zip_and_jsonl_downloads_issue_native_single_use_urls(self):
        save_record(self.db, "papers", None, RecordForm(values={"论文标题": "交付样本"}))
        with TestClient(create_app(self.db.path)) as client:
            for path, mime in (("/api/export/bundle?include_originals=false&prepare=true", "application/zip"),
                               ("/api/export/jsonl/papers?prepare=true", "application/x-ndjson")):
                self.assertEqual(client.get(path).status_code, 405)
                self.assertEqual(client.post(path, headers={"Origin": "https://other.invalid"}).status_code, 403)
                prepare = client.post(path)
                self.assertEqual(prepare.status_code, 200, prepare.text)
                result = prepare.json()
                asset = client.get(result["url"], headers={"Range": "bytes=9999999999-"})
                self.assertEqual(asset.status_code, 200)
                self.assertTrue(asset.headers["content-type"].startswith(mime))
                self.assertEqual(int(asset.headers["content-length"]), len(asset.content))
                self.assertEqual(int(asset.headers["x-truncated-records"]), result["truncated"])
                self.assertIn("attachment", asset.headers["content-disposition"])
                if mime == "application/zip":
                    with ZipFile(BytesIO(asset.content)) as archive:
                        self.assertIsNone(archive.testzip())
                else:
                    self.assertEqual(json.loads(asset.text)["论文标题"], "交付样本")
                self.assertEqual(client.get(result["url"]).status_code, 404)
            self.assertEqual(client.get("/api/export/jsonl/unknown?prepare=true").status_code, 404)

    def test_single_source_cli_exits_nonzero_after_failed_research_refresh(self):
        manager = Mock(db=self.db)
        manager.execute.return_value = {"status": "succeeded", "inserted": 1, "failed": 0}
        args = ["cli.py", "--db", str(self.db.path), "run", "--source", PAPERS]
        refresh = {"status": "failed", "paper_faculty": {"status": "failed", "error": "fixture"}}
        with patch.object(cli, "RunManager", return_value=manager), patch.object(cli, "refresh_links", return_value=refresh), \
                patch.object(sys, "argv", args), patch.object(sys, "stdout", new_callable=StringIO) as output:
            self.assertEqual(cli.main(), 1)
            result = json.loads(output.getvalue())
        self.assertEqual((result["status"], result["collection_status"], result["inserted"]), ("failed", "succeeded", 1))
        self.assertEqual(result["research_refresh"], refresh)
