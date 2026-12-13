import gzip
import json
from concurrent.futures import ThreadPoolExecutor, TimeoutError
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from time import monotonic, sleep
from unittest import TestCase
from unittest.mock import patch

from fastapi.testclient import TestClient
from openpyxl import Workbook
from sqlalchemy import delete, insert, select, update

from app.attachments import Original, register_original
from app.collectors.lens_patents import LensPatentCollector
from app.collectors.lens_scholar import LensScholarCollector
from app.collectors.openalex import OpenAlexCollector, paper_values
from app.db import Database, attachments, logs, now, paper_source_authors, patent_keys, records, runs, snapshots, tombstones
from app.enrich import PAPER_FIELD
from app.main import create_app
from app.runner import RunContext, RunManager, cron_trigger
from app.schema import SERVICE
from app.store import Entry, delete_record, upsert_entry


OPENALEX = "ecnu_openalex_papers"
LENS_PATENT = "ecnu_lens_patents"
LENS_SCHOLAR = "ecnu_lens_scholar"
PARK = "ecnu_science_park"


class RoundTwoAudit(TestCase):
    def setUp(self):
        folder = self.enterContext(TemporaryDirectory())
        self.path = Path(folder) / "test.sqlite3"
        self.db = Database(self.path)
        self.addCleanup(self.db.engine.dispose)
        self.db.initialize()

    def client(self):
        self.app = create_app(self.path)
        return self.enterContext(TestClient(self.app))

    def test_corrected_patent_number_stays_retired_after_old_lens_replay(self):
        old_number, new_number = "202410000001.2", "202410000002.3"
        patent = {
            "lens_id": "111-222-333-444-555", "jurisdiction": "CN", "publication_type": "GRANTED_PATENT",
            "date_published": "2025-10-01",
            "biblio": {
                "application_reference": {"jurisdiction": "CN", "doc_number": old_number},
                "publication_reference": {"jurisdiction": "CN", "doc_number": "112345678", "kind": "B"},
                "invention_title": [{"lang": "zh", "text": "甲作品"}],
            },
            "abstract": [{"lang": "zh", "text": "甲作品摘要"}],
        }
        raw = json.dumps({"data": [patent]}).encode()
        client = self.client()
        manager = RunManager(self.db)
        with patch.object(LensPatentCollector, "cached", return_value=[(None, raw)]):
            self.assertEqual(manager.execute(LENS_PATENT, overrides={"replay_cache": True})["inserted"], 1)
            record = client.get("/api/records/patents").json()["items"][0]
            detail = f"/api/records/patents/{record['id']}"
            correction = client.patch(detail, json={"values": {"专利号": new_number}})
            self.assertEqual(correction.status_code, 200, correction.text)
            self.assertEqual(manager.execute(LENS_PATENT, overrides={"replay_cache": True})["skipped"], 1)
            with self.db.write() as conn:
                self.assertNotIn("patent:" + old_number, set(conn.scalars(select(patent_keys.c.key))))
                self.assertNotIn("patent:" + old_number.split(".")[0], set(conn.scalars(select(patent_keys.c.key))))
                notice = Entry("patents", "patent:" + old_number,
                               {"专利名称": "乙作品", "专利号": old_number, "技术摘要": "乙作品摘要"}, "")
                result, other = upsert_entry(conn, "ecnu_kjc_transfer", notice, return_id=True)
                self.assertEqual(result, "inserted")
                self.assertNotEqual(other, record["id"])
            self.assertEqual(manager.execute(LENS_PATENT, overrides={"replay_cache": True})["skipped"], 1)

        for path, expected in ((detail, ("甲作品", new_number, "甲作品摘要")),
                               (f"/api/records/patents/{other}", ("乙作品", old_number, "乙作品摘要"))):
            values = client.get(path).json()["values"]
            self.assertEqual(tuple(values[key] for key in ("专利名称", "专利号", "技术摘要")), expected)
        with self.db.engine.connect() as conn:
            aliases = dict(conn.execute(select(patent_keys)).all())
        self.assertEqual(aliases["patent:112345678"], record["id"])
        self.assertEqual(aliases["patent:" + old_number], other)

    def test_manual_correction_queues_normal_refresh_and_restores_original_author_fields(self):
        client = self.client()
        unit_id = client.post("/api/units", json={"name": "光学工程学院", "type": "学院"}).json()["id"]
        faculty_id = client.post("/api/records/faculty", json={
            "org_unit_id": unit_id, "values": {"姓名": "李玥", "联系邮箱": "teacher@example.edu"},
        }).json()["id"]
        author = {"raw_author_name": "Yue Li", "is_corresponding": True,
                  "author": {"id": "https://openalex.org/A25", "display_name": "Yue Li"},
                  "affiliations": [{"raw_affiliation_string": "华东师范大学 teacher@example.edu"}]}
        work = {"id": "https://openalex.org/W25", "title": "作者姓名测试",
                "authorships": [author, {"author": {"display_name": "Jane Doe"}}]}
        with self.db.write() as conn:
            paper = upsert_entry(conn, OPENALEX, Entry("papers", "openalex:W25", paper_values(work), ""),
                                 return_id=True)[1]
            stamp = now()
            conn.execute(insert(snapshots).values(
                source_id=OPENALEX, url="https://api.openalex.org/works", request_key="fixture",
                content_hash="fixture", content_type="application/json", http_status=200, fetched_at=stamp,
                last_seen_at=stamp, content_gzip=gzip.compress(json.dumps({"results": [work]}).encode())))
        self.app.state.scheduler.run_research()
        path = f"/api/records/papers/{paper}"
        current = client.get(path).json()
        self.assertEqual((current["values"]["作者"], current["org_unit_ids"]), ("李玥,Jane Doe", [unit_id]))
        self.assertEqual(client.get("/api/research-refresh").json()["status"], "succeeded")

        # A review-only write does not enqueue a full rebuild.
        reviewed = client.patch(path, json={"review_status": "approved"})
        self.assertEqual(reviewed.status_code, 200)
        self.assertEqual(client.get("/api/research-refresh").json()["status"], "succeeded")
        manual = client.patch(path, json={"values": {"通讯作者/联系人": "人工保留"}})
        self.assertEqual(manual.status_code, 200)
        # Simulate a legacy database whose displayed author exists but source fields were not saved.
        with self.db.write() as conn:
            conn.execute(delete(paper_source_authors).where(paper_source_authors.c.paper_id == paper))
        identities = {"source_created_at": current["created_at"], "target_created_at":
                      client.get(f"/api/records/faculty/{faculty_id}").json()["created_at"]}
        removed = client.delete(f"{path}/related/faculty/{faculty_id}", params=identities)
        self.assertEqual(removed.status_code, 204)
        self.assertEqual(client.get("/api/research-refresh").json()["status"], "pending")
        self.app.state.scheduler.run_research()
        restored = client.get(path).json()
        self.assertEqual(restored["org_unit_ids"], [])
        self.assertEqual(restored["review_status"], "approved")
        self.assertEqual(tuple(restored["values"][key] for key in ("作者", "第一作者", "通讯作者/联系人")),
                         ("Yue Li,Jane Doe", "Yue Li", "人工保留"))
        self.assertEqual(client.get(path + "/related").json()["total"], 0)
        self.assertEqual(client.get("/api/research-refresh").json()["status"], "succeeded")

        override = client.delete(f"{path}/related-overrides/faculty/{faculty_id}", params=identities)
        self.assertEqual(override.status_code, 204)
        self.app.state.scheduler.run_research()
        self.assertEqual(client.get(path).json()["values"]["作者"], "李玥,Jane Doe")
        renamed = client.patch(f"/api/records/faculty/{faculty_id}", json={"values": {"姓名": "莫明"}})
        self.assertEqual(renamed.status_code, 200)
        self.assertEqual(client.get("/api/research-refresh").json()["status"], "pending")
        self.app.state.scheduler.run_research()
        self.assertEqual(client.get(path).json()["values"]["作者"], "Yue Li,Jane Doe")

    def test_paper_job_never_reads_reused_id_as_an_original_target(self):
        client = self.client()

        def create(title):
            response = client.post("/api/records/papers", json={"values": {"论文标题": title, "技术摘要": title}})
            self.assertEqual(response.status_code, 201, response.text)
            return response.json()

        first, last = create("第一篇"), create("队尾目标")
        started, release = Event(), Event()
        read_titles = []

        def draft(_, evidence):
            read_titles.append(evidence["论文标题"])
            started.set()
            if not release.wait(5):
                raise AssertionError("模型夹具等待超时")
            return {PAPER_FIELD: "测试问题？"}

        with patch("app.enrich.LLMEnricher") as model, patch("app.paper_enrichment.BATCH_SIZE", 1):
            model.return_value.enrich.side_effect = draft
            targets = [{field: row[field] for field in ("id", "created_at", "updated_at")} for row in (first, last)]
            started_job = client.post("/api/enrich/papers/jobs", json={"targets": targets})
            self.assertEqual(started_job.status_code, 202, started_job.text)
            try:
                self.assertTrue(started.wait(3))
                self.assertEqual(client.delete(f"/api/records/papers/{last['id']}").status_code, 204)
                replacement = create("未选中的新论文")
                self.assertEqual(replacement["id"], last["id"])
                self.assertNotEqual(replacement["created_at"], last["created_at"])
            finally:
                release.set()
            deadline = monotonic() + 5
            while monotonic() < deadline:
                job = client.get("/api/enrich/papers/jobs/current").json()
                if job["status"] not in ("running", "cancelling"):
                    break
                sleep(0.02)
        self.assertEqual((job["status"], job["updated"], job["failed"], job["processed"]), ("partial", 1, 1, 2))
        self.assertEqual(read_titles, ["第一篇"])
        replacement = client.get(f"/api/records/papers/{last['id']}").json()
        self.assertIsNone(replacement["values"].get(PAPER_FIELD))

    def test_ingested_original_does_not_move_to_a_reused_record_id(self):
        source = Entry("papers", "openalex:W99", {"论文标题": "旧作品"}, "",
                       attachments=(Original("source_pdf", "https://example.edu/paper.pdf", fetchable=False),))

        def replace(db, kind, record_id, original, context, *, created_at):
            delete_record(db, kind, record_id, None, block_recrawl=False)
            with db.write() as conn:
                _, replacement = upsert_entry(conn, OPENALEX, Entry(kind, "openalex:W100", {"论文标题": "新作品"}, ""),
                                              return_id=True)
            self.assertEqual(record_id, replacement)
            register_original(db, kind, record_id, original, context, created_at=created_at)

        with patch.object(OpenAlexCollector, "collect", lambda collector: collector.ctx.emit(source)), \
                patch("app.runner.register_original", side_effect=replace):
            self.assertEqual(RunManager(self.db).execute(OPENALEX)["status"], "succeeded")
        with self.db.engine.connect() as conn:
            self.assertEqual(conn.scalars(select(attachments.c.id)).all(), [])

    def test_lens_quota_counts_writes_and_skips_locked_and_blocked_candidates(self):
        client = self.client()
        locked = client.post("/api/records/papers", json={"values": {
            "论文标题": "保护摘要", "DOI/链接": "10.1000/locked", "发表年份": 2025, "技术摘要": "人工摘要",
        }}).json()
        response = client.patch(f"/api/records/papers/{locked['id']}", json={"values": {"技术摘要": None}})
        self.assertIn("技术摘要", response.json()["locked_fields"])
        ror = self.db.config["sources"][LENS_SCHOLAR]["ror_id"]

        def work(number, name):
            return {"lens_id": f"000-000-000-000-{number:03}", "title": f"独立作品 {name}", "year_published": 2025,
                    "date_published": "2025-01-01", "publication_type": "journal article", "abstract": "摘要",
                    "external_ids": [{"type": "doi", "value": f"10.1000/{name}"}],
                    "source": {"title": "Test journal"},
                    "authors": [{"first_name": "Jane", "last_name": "Doe", "affiliations": [
                        {"name": "East China Normal University", "ids": [{"type": "ror", "value": ror}]}]}]}

        works = [work(number, name) for number, name in enumerate(("locked", "blocked", "race", "first", "second"), 1)]
        with self.db.write() as conn:
            conn.execute(insert(tombstones).values(kind="papers", key="lens_scholar:000-000-000-000-002"))
        real_emit = RunContext.emit
        requests = []

        def request(_, payload, credential):
            requests.append(payload)
            return {"data": works, "total": len(works)}

        def block_during_emit(context, entry):
            if entry.key.endswith("/race"):
                with self.db.write() as conn:
                    conn.execute(insert(tombstones).values(kind="papers", key=entry.key))
            return real_emit(context, entry)

        with patch("app.collectors.lens_scholar.token", return_value="fixture"), \
                patch.object(LensScholarCollector, "request", request), patch.object(RunContext, "emit", block_during_emit):
            manager = RunManager(self.db)
            opts = {"publication_year": 2025, "max_papers": 1}
            first = manager.execute(LENS_SCHOLAR, overrides=opts)
            second = manager.execute(LENS_SCHOLAR, overrides=opts)
        self.assertEqual((first["status"], first["inserted"], first["skipped"]), ("partial", 1, 1))
        self.assertEqual((second["status"], second["inserted"], second["skipped"]), ("succeeded", 1, 0))
        self.assertEqual(len(requests), 2)
        self.assertTrue(all("bool" in payload["query"] for payload in requests))
        self.assertCountEqual([row["values"]["DOI/链接"] for row in client.get("/api/records/papers").json()["items"]],
                              ["10.1000/locked", "https://doi.org/10.1000/first", "https://doi.org/10.1000/second"])

    def test_serialized_schedule_updates_and_disabled_callback(self):
        client = self.client()
        scheduler = self.app.state.scheduler
        actual_configure = scheduler.configure
        enabled_configuring, disable_validated, release = Event(), Event(), Event()

        def configure(source):
            if source["enabled"]:
                enabled_configuring.set()
                if not release.wait(5):
                    raise AssertionError("计划夹具等待超时")
            return actual_configure(source)

        def validate(cron, timezone):
            if cron == "15 2 1 1 *":
                disable_validated.set()
            return cron_trigger(cron, timezone)

        path = f"/api/sources/{PARK}"
        with ThreadPoolExecutor(max_workers=2) as pool, patch.object(scheduler, "configure", configure), \
                patch("app.main.cron_trigger", side_effect=validate):
            enabled = pool.submit(client.patch, path, json={"enabled": True, "cron": "0 0 1 1 *"})
            disabled = None
            try:
                self.assertTrue(enabled_configuring.wait(3))
                disabled = pool.submit(client.patch, path, json={"enabled": False, "cron": "15 2 1 1 *"})
                self.assertTrue(disable_validated.wait(3))
                with self.assertRaises(TimeoutError):
                    disabled.result(timeout=0.15)
            finally:
                release.set()
            self.assertEqual(enabled.result(timeout=3).status_code, 200)
            self.assertEqual(disabled.result(timeout=3).status_code, 200)
        settings = next(source for source in client.get("/api/sources").json() if source["id"] == PARK)
        self.assertFalse(settings["enabled"])
        self.assertIsNone(settings["next_run"])
        scheduler.scheduled_run(PARK)
        self.assertEqual(client.get("/api/runs").json(), [])

    def test_web_import_preview_does_not_wait_for_working_database_write_lock(self):
        client = self.client()
        workbook = Workbook()
        workbook.active.title = SERVICE
        workbook.active.append(["标题"])
        workbook.active.append(["预检时持有另一写锁"])
        payload = BytesIO()
        workbook.save(payload)
        workbook.close()
        with ThreadPoolExecutor(max_workers=1) as pool:
            with self.db.write():
                pending = pool.submit(client.post, "/api/import/xlsx",
                                      files={"file": ("fixture.xlsx", payload.getvalue())})
                result = pending.result(timeout=5)
                self.assertEqual(result.status_code, 200, result.text)
                result = result.json()
                self.assertFalse(result["committed"])
                self.assertEqual(result["tables"]["services"]["will_insert"], 1)
        self.assertEqual(client.get("/api/records/services").json()["total"], 0)

    def test_log_api_keeps_legacy_cursor_and_can_show_latest_older_and_errors(self):
        client = self.client()
        stamp = now()
        with self.db.write() as conn:
            run_id = conn.execute(insert(runs).values(source_id=PARK, status="partial", mode="full", trigger="test",
                                  started_at=stamp, heartbeat_at=stamp, finished_at=stamp)).inserted_primary_key[0]
            conn.execute(insert(logs), [{"run_id": run_id, "created_at": stamp, "message": str(index),
                                        "level": "error" if index == 1 else "info"} for index in range(1, 206)])
        path = f"/api/runs/{run_id}/logs"
        legacy = client.get(path).json()
        self.assertEqual(len(legacy["logs"]), 200)
        self.assertEqual(legacy["logs"][0]["message"], "1")
        latest = client.get(path, params={"latest": True, "limit": 2}).json()
        self.assertTrue(latest["has_older"])
        self.assertEqual([item["message"] for item in latest["logs"]], ["204", "205"])
        older = client.get(path, params={"before": latest["logs"][0]["id"], "limit": 2}).json()
        self.assertEqual([item["message"] for item in older["logs"]], ["202", "203"])
        errors = client.get(path, params={"latest": True, "level": "error"}).json()
        self.assertFalse(errors["has_older"])
        self.assertEqual([item["message"] for item in errors["logs"]], ["1"])
        after = client.get(path, params={"after": latest["logs"][0]["id"]}).json()
        self.assertEqual([item["message"] for item in after["logs"]], ["205"])

    def test_relation_candidate_page_keeps_total_and_match_indicators(self):
        client = self.client()
        paper = client.post("/api/records/papers", json={"values": {"论文标题": "分页核对"}}).json()
        teachers = [client.post("/api/records/faculty", json={"values": {"姓名": "同名教师"}}).json()
                    for _ in range(9)]
        relation = client.post(f"/api/records/papers/{paper['id']}/related",
                               json={"target": "faculty", "target_id": teachers[0]["id"],
                                     "source_created_at": paper["created_at"],
                                     "target_created_at": teachers[0]["created_at"]})
        self.assertEqual(relation.status_code, 200)
        query = {"q": "同名教师", "limit": 8, "related_kind": "papers", "related_id": paper["id"]}
        first = client.get("/api/records/faculty", params=query).json()
        self.assertEqual((first["total"], len(first["items"])), (9, 8))
        last = client.get("/api/records/faculty", params=query | {"offset": 8}).json()
        self.assertEqual(last["total"], 9)
        self.assertEqual([(item["id"], item["already_related"]) for item in last["items"]], [(teachers[0]["id"], True)])
