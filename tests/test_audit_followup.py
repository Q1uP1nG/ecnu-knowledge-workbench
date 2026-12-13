import asyncio
import gzip
import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

import httpx
from fastapi.testclient import TestClient
from sqlalchemy import select, update

from app.collectors.base import FetchError
from app.collectors.lens_scholar import LensScholarCollector
from app.collectors.openalex import OpenAlexCollector
from app.collectors.park import ScienceParkCollector
from app.db import ROOT, Database, now, paper_authorship_evidence, paper_doi_conflicts, records, runs, snapshots, sources
from app.enrich import LLMEnricher, teacher_works
from app.faculty_identity import confirm_identity, detach_profile, identity_candidates
from app.main import create_app
from app.maintenance import cleanup
from app.paper_faculty import cached_authorships, link_faculty_papers, related_records
from app.research_refresh import refresh_links, refresh_status, request_refresh
from app.runner import RunContext, RunManager
from app.store import Conflict, Entry, Unit, sync_units, units, upsert_entry

PAPERS = "ecnu_openalex_papers"
PARK = "ecnu_science_park"
FACULTY = "ecnu_faculty"


class AuditFollowup(TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "trial.sqlite3"
        self.db = Database(self.path)
        self.addCleanup(self.db.engine.dispose)
        self.db.initialize()

    def authorship_snapshot(self, conn, request_key, stamp, work_id, author, *, doi=None, email=None):
        campus = self.db.config["sources"][PAPERS]["institution_id"]
        authorship = {"author": {"display_name": author}, "institutions": [{"id": campus}]}
        if email:
            authorship["raw_affiliation_strings"] = [f"华东师范大学 {email}"]
        work = {"id": work_id, "doi": doi, "authorships": [authorship]}
        conn.execute(snapshots.insert().values(source_id=PAPERS, url="", request_key=request_key, content_hash=work_id,
            content_type="application/json", http_status=200, fetched_at=stamp, last_seen_at=stamp,
            content_gzip=gzip.compress(json.dumps({"results": [work]}).encode())))

    def test_cleanup_keeps_authorships_when_the_new_page_has_different_works(self):
        with self.db.write() as conn:
            for number in (1, 2):
                work_id = f"W{number}"
                upsert_entry(conn, PAPERS, Entry("papers", "openalex:" + work_id, {"论文标题": work_id}, ""))
                self.authorship_snapshot(conn, "same-page", f"2026-01-0{number}", work_id, f"Author {number}")
        self.assertEqual(cleanup(self.db)["snapshot_count"], 1)
        with self.db.engine.connect() as conn:
            self.assertEqual(list(conn.scalars(select(paper_authorship_evidence.c.work_key))), ["W1"])
            self.assertCountEqual([row.name for row in cached_authorships(conn, self.db.config)], ["Author 1", "Author 2"])

    def test_lens_saves_planned_page_evidence_before_committing_records(self):
        source = "ecnu_lens_scholar"
        works = [{"lens_id": key, "external_ids": [{"type": "doi", "value": f"10.1000/{name}"}],
                  "authors": [{"first_name": name, "affiliations": [{"name": "East China Normal University"}]}]}
                 for key, name in (("000-000-000-000-001", "First"), ("000-000-000-000-002", "Second"))]
        original_emit = RunContext.emit

        def emit(context, entry):
            if entry.key.endswith("/second"):
                raise RuntimeError("interrupted fixture")
            return original_emit(context, entry)

        def article(work, key, *_):
            return Entry("papers", key, {"论文标题": work["authors"][0]["first_name"], "DOI/链接": key}, "",
                         aliases=(key, "lens_scholar:" + work["lens_id"]))

        with patch("app.collectors.lens_scholar.token", return_value="fixture"), \
                patch("app.collectors.lens_scholar.article_entry", side_effect=article), \
                patch.object(LensScholarCollector, "pages", return_value=iter([works])), \
                patch.object(RunContext, "emit", emit):
            result = RunManager(self.db).execute(source, overrides={"publication_year": 2025})
        self.assertEqual((result["status"], result["inserted"]), ("failed", 1))
        with self.db.engine.connect() as conn:
            self.assertEqual([row.name for row in cached_authorships(conn, self.db.config)], ["First"])

    def test_cli_preview_leaves_existing_and_missing_work_libraries_unmodified(self):
        alternate = self.path.parent / "uncreated" / "workbench.sqlite3"
        for target in (self.path, alternate):
            with self.subTest(target=target):
                before = target.read_bytes() if target.exists() else None
                result = subprocess.run([sys.executable, "-B", "cli.py", "--db", str(target), "import",
                    "--file", str(self.path.parent / "missing.xlsx"), "--dry-run"], cwd=ROOT, capture_output=True,
                    env=os.environ | {"PYTHONDONTWRITEBYTECODE": "1"})
                self.assertEqual(result.returncode, 1)
                self.assertEqual(target.read_bytes() if target.exists() else None, before)
                if before is None:
                    self.assertFalse(target.parent.exists())

    def test_refresh_failure_is_reported_and_independently_retryable(self):
        with self.db.write() as conn:
            request_refresh(conn)
        self.assertEqual(refresh_status(self.db)["status"], "pending")
        with patch("app.research_refresh.link_faculty_papers", side_effect=RuntimeError("fixture")), \
                patch("app.research_refresh.link_faculty_patents") as patents:
            self.assertEqual(refresh_links(self.db)["status"], "failed")
            self.assertEqual(refresh_status(self.db)["status"], "failed")
            patents.assert_not_called()
        self.assertEqual(refresh_links(self.db, force=True)["status"], "succeeded")
        state = refresh_status(self.db)
        self.assertEqual((state["status"], state["requested"], state["completed"]), ("succeeded", 2, 2))

    def test_web_collection_records_refresh_separately(self):
        app = create_app(self.path)
        def collect(collector):
            collector.ctx.emit(Entry("papers", "fixture:new", {"论文标题": "采集回归"}, ""))

        with patch.object(OpenAlexCollector, "collect", collect), TestClient(app) as client:
            run = client.post(f"/api/sources/{PAPERS}/run", json={})
            self.assertEqual(run.status_code, 202)
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                with self.db.engine.connect() as conn:
                    status = conn.scalar(select(runs.c.status).where(runs.c.id == run.json()["id"]))
                if status != "running":
                    break
                time.sleep(0.02)
            self.assertEqual(status, "succeeded")
            self.assertEqual(client.get("/api/research-refresh").json()["status"], "pending")
            app.state.scheduler.run_research()
            self.assertEqual(client.get("/api/research-refresh").json()["status"], "succeeded")

    def test_source_options_follow_defaults_unless_overridden(self):
        with self.db.write() as conn:
            conn.execute(update(sources).where(sources.c.id == PARK).values(
                options={"max_news_items": 0, "max_news_pages": 1}))
            conn.exec_driver_sql("DROP TABLE research_refresh")
        self.db.initialize()
        self.assertEqual(self.db.source(PARK)["option_overrides"], {"max_news_pages": 1})
        with TestClient(create_app(self.path)) as client:
            url = "/api/sources/" + PARK
            basic = {"cron": "10 1 * * *", "enabled": False}
            value = client.patch(url, json=basic | {"options": {"max_news_items": 0, "max_news_pages": 2}}).json()
            self.assertEqual(value["option_overrides"], {"max_news_pages": 2})
            state = client.patch(url, json=basic).json()
            self.assertEqual(state["option_overrides"], {"max_news_pages": 2})
            self.assertEqual(client.patch(url, json=basic | {"options": {}}).json()["option_overrides"], {})

    def test_collector_applies_the_host_policy_before_a_redirect_request(self):
        manager = RunManager(self.db)
        context = RunContext(manager, self.db.source(PAPERS), None, now(), "incremental", {}, True)
        collector = OpenAlexCollector(context)
        calls = []

        def respond(request):
            calls.append(request.url.host)
            return httpx.Response(302, headers={"Location": "https://outside.invalid/other"})

        with httpx.Client(transport=httpx.MockTransport(respond)) as collector.client:
            with self.assertRaisesRegex(FetchError, "来源允许范围"):
                collector.fetch("https://api.openalex.org/works")
        self.assertEqual(calls, ["api.openalex.org"])

    def test_collector_proxy_opt_in_and_shanghai_policy_hosts(self):
        manager = RunManager(self.db)
        context = RunContext(manager, self.db.source(PAPERS), None, now(), "incremental", {}, True)
        collector = OpenAlexCollector(context)
        with patch.dict(os.environ, {"KB_HTTP_PROXY": "http://127.0.0.1:7890"}):
            with collector:
                self.assertIsNotNone(collector.client._mounts or collector.client._transport)
                with self.assertRaisesRegex(FetchError, "来源允许范围"):
                    collector.fetch("https://outside.invalid/works")
        policy_hosts = self.db.config["http"]["source_hosts"]["shanghai_policies"]
        from app.network import checked_addresses, host_allowed, NetworkBoundary
        self.assertTrue(host_allowed("fgw.sh.gov.cn", policy_hosts))
        self.assertFalse(host_allowed("outside.invalid", policy_hosts))
        fake_ip = [(socket.AF_INET, socket.SOCK_STREAM, 0, "", ("198.18.0.112", 443))]
        with patch("app.network.socket.getaddrinfo", return_value=fake_ip):
            self.assertEqual([str(ip) for ip in checked_addresses("api.openalex.org", 443, ())], ["198.18.0.112"])
        loopback = [(socket.AF_INET, socket.SOCK_STREAM, 0, "", ("127.0.0.1", 443))]
        with patch("app.network.socket.getaddrinfo", return_value=loopback):
            with self.assertRaises(NetworkBoundary):
                checked_addresses("api.openalex.org", 443, ())

    def test_multipart_budget_rejects_declared_and_streamed_excess(self):
        async def check():
            app = create_app(self.path)
            async with app.router.lifespan_context(app):
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
                    declared = await client.post("/api/import/xlsx", headers={"Content-Length": "999999999"})
                    self.assertEqual(declared.status_code, 413)

                    async def chunks():
                        yield b'--fixture\r\nContent-Disposition: form-data; name="file"; filename="test.xlsx"\r\n\r\n'
                        yield b"a" * 400
                        yield b"a" * 400
                        self.fail("must stop reading once the upload budget is exceeded")

                    with patch("app.main.MAX_UPLOAD_BYTES", 512), patch("app.main.MULTIPART_OVERHEAD", 8):
                        response = await client.post("/api/import/xlsx", content=chunks(),
                                                     headers={"Content-Type": "multipart/form-data; boundary=fixture"})
                    self.assertEqual(response.status_code, 413, response.text)
        asyncio.run(check())

    def test_model_accepts_https_and_local_http(self):
        endpoints = {"http://outside.invalid/v1": False, "http://127.0.0.1:8001/v1": True,
                     "http://[::1]/v1": True, "https://outside.invalid/v1": True}
        for url, accepted in endpoints.items():
            with self.subTest(url=url), patch.dict(os.environ,
                    {"LLM_API_BASE": url, "LLM_API_KEY": "fixture", "LLM_MODEL": "fixture"}):
                if accepted:
                    self.assertEqual(LLMEnricher(Mock()).base, url)
                else:
                    with self.assertRaisesRegex(ValueError, "HTTPS"):
                        LLMEnricher(Mock())

    def test_park_reports_partial_and_resumes_at_the_unvisited_article(self):
        root = self.db.config["sources"][PARK]["news_url"]
        second_page = root.rsplit("/", 1)[0] + "/page2.htm"
        page = lambda item, after="": f'<ul><li><a class="news" href="/{item}">新闻</a></li></ul>{after}'
        first = page("first", f'<a class="next" href="{second_page}">下一页</a>')
        manager = RunManager(self.db)
        visited = []
        with patch.object(ScienceParkCollector, "collect", ScienceParkCollector.news), \
                patch.dict(self.db.config["sources"][PARK]["selectors"], {"news_link": ".news", "next_page": ".next"}), \
                patch.object(ScienceParkCollector, "fetch", side_effect=lambda url: (first if url == root else page("second")).encode()), \
                patch.object(ScienceParkCollector, "news_article", side_effect=lambda url, _: visited.append(url.rsplit("/", 1)[1])):
            self.assertEqual(manager.execute(PARK, overrides={"max_news_items": 1})["status"], "partial")
            self.assertIsNone(self.db.source(PARK)["last_synced_at"])
            self.assertEqual(manager.execute(PARK, overrides={"max_news_items": 1})["status"], "succeeded")
        self.assertEqual(visited, ["first", "second"])

    def test_archived_department_does_not_block_review_of_existing_record(self):
        sync_units(self.db, [Unit("a", "旧学院", "学院")])
        unit = units(self.db)[0]["id"]
        with TestClient(create_app(self.path)) as client:
            record = client.post("/api/records/faculty", json={"values": {"姓名": "王一"}, "org_unit_id": unit}).json()
            self.assertEqual(client.delete(f"/api/units/{unit}").status_code, 204)
            path = f"/api/records/faculty/{record['id']}"
            response = client.patch(path, json={"review_status": "approved"})
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.json()["org_unit_id"], unit)
            self.assertEqual(client.patch(path, json={"org_unit_id": unit}).status_code, 422)

    def test_doi_migration_reserves_ambiguous_identifiers_without_merging(self):
        table = records["papers"]
        with self.db.write() as conn:
            ids = [upsert_entry(conn, PAPERS, Entry("papers", f"openalex:{key}", {"论文标题": key}, ""),
                                return_id=True)[1] for key in ("W1", "W2")]
            for record, doi in zip(ids, ("https://doi.org/10.1000/a%28b%29", "10.1000/a(b)")):
                conn.execute(update(table).where(table.c.id == record).values(values={"DOI/链接": doi}))
            conn.exec_driver_sql("DROP TABLE paper_doi_conflicts")
        self.db.initialize()
        with self.db.write() as conn:
            self.assertEqual(set(conn.scalars(select(paper_doi_conflicts.c.record_id))), set(ids))
            new = Entry("papers", "openalex:W3", {"论文标题": "第三篇", "DOI/链接": "https://doi.org/10.1000/a%28b%29"}, "")
            with self.assertRaises(Conflict):
                upsert_entry(conn, PAPERS, new)

    def test_confirmed_identity_preserves_appointments_and_shares_research(self):
        sync_units(self.db, [Unit("a", "甲学院", "学院"), Unit("b", "乙学院", "学院")])
        affiliations = [row["id"] for row in units(self.db)]
        with self.db.write() as conn:
            ids = [upsert_entry(conn, FACULTY, Entry("faculty", f"f{unit}", {"姓名": "王一", "联系邮箱": "faculty@example.invalid"},
                    "", org_id=unit), return_id=True)[1] for unit in affiliations]
            upsert_entry(conn, PAPERS, Entry("papers", "openalex:W1", {"论文标题": "关联论文"}, ""))
            self.authorship_snapshot(conn, "fixture", now(), "W1", "王一", email="faculty@example.invalid")
        self.assertEqual(len(identity_candidates(self.db)), 1)
        self.assertEqual(link_faculty_papers(self.db)["links"], 0)
        self.assertEqual(confirm_identity(self.db, ids)["profile_ids"], ids)
        self.assertEqual(link_faculty_papers(self.db)["links"], 1)
        self.assertEqual([related_records(self.db, "faculty", id, 5, 0)["total"] for id in ids], [1, 1])
        with self.db.engine.connect() as conn:
            self.assertEqual([len(works) for works in teacher_works(conn, ids).values()], [1, 1])
            self.assertCountEqual(conn.scalars(select(records["faculty"].c.org_unit_id)), affiliations)
        detach_profile(self.db, ids[1])
        self.assertEqual(link_faculty_papers(self.db)["links"], 0)
