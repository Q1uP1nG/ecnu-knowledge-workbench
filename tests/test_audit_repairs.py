import gzip
import json
import os
import sqlite3
import subprocess
import sys
import unittest
from datetime import datetime, timedelta, timezone
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from zipfile import ZipFile

import httpx
from bs4 import BeautifulSoup
from fastapi.testclient import TestClient
from openpyxl import Workbook
from sqlalchemy import insert, select, update
from sqlalchemy.exc import OperationalError

from app.attachments import attachment_read_lease
from app.collectors import COLLECTORS
from app.collectors.faculty import FacultyCollector
from app.collectors.lens_patents import LensPatentCollector
from app.collectors.lens_scholar import LensScholarCollector
from app.collectors.openalex import OpenAlexCollector, paper_author_fields, paper_values
from app.db import (Database, attachments, faculty_keyword_states, now, paper_org, records, request_refresh,
                    research_link_overrides, research_refresh, snapshots)
from app.enrich import PAPER_FIELD, LLMEnricher
from app.export import EXCEL_SHEETS, bundle_file, excel_file
from app.faculty_keyword_import import serialize_terms
from app.faculty_keyword_model import KeywordProviderError, validate_topics
from app.importer import import_xlsx
from app.main import RecordForm, create_app
from app.maintenance import cleanup
from app.network import ReadBudget, ResponseTooLarge
from app.paper_enrichment import PaperEnrichmentTask
from app.paper_faculty import cached_authorships
from app.paper_recovery import recover_paper_notation
from app.paper_text import clean_paper_text
from app.research_refresh import refresh_links, refresh_status
from app.runner import RunContext, RunManager
from app.school_data_backfill import backfill_school_data
from app.store import Entry, Unit, save_record, sync_units, units, upsert_entry


PAPERS = "ecnu_openalex_papers"
FACULTY = "ecnu_faculty"


def workbook(kind, headings, *rows):
    book = Workbook()
    sheet = book.active
    sheet.title = EXCEL_SHEETS[kind]
    sheet.append(headings)
    for row in rows:
        sheet.append(row)
    output = BytesIO()
    book.save(output)
    book.close()
    output.seek(0)
    return output


class AuditRepairs(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(TemporaryDirectory())
        self.db = Database(Path(folder) / "fixture.sqlite3")
        self.addCleanup(self.db.engine.dispose)
        self.db.initialize()

    def create(self, kind, values):
        return save_record(self.db, kind, None, RecordForm(values=values))

    def row(self, kind, ident):
        table = records[kind]
        with self.db.engine.connect() as conn:
            return conn.execute(select(table).where(table.c.id == ident)).mappings().one()

    def add_evidence(self, works):
        with self.db.write() as conn:
            stamp = now()
            conn.execute(insert(snapshots).values(source_id=PAPERS, url="https://api.openalex.org/works",
                request_key="scientific-fixture", content_hash="fixture", content_type="application/json",
                http_status=200, fetched_at=stamp, last_seen_at=stamp,
                content_gzip=gzip.compress(json.dumps({"results": works}).encode())))

    def test_web_import_confirmation_binds_match_and_workbook_options(self):
        old = self.create("policies", {"政策名称": "政策甲", "政策摘要": "旧摘要"})
        data = workbook("policies", ("政策名称", "政策摘要"), ("政策甲", "待确认摘要"))
        files = {"file": ("policy.xlsx", data.getvalue())}
        with patch.dict(os.environ, {"KB_ENABLE_EXCEL_IMPORT_WRITES": "1"}), TestClient(create_app(self.db.path)) as client:
            def apply_plan(plan=None, **options):
                form = {"dry_run": "false", **options}
                if plan is not None:
                    form["expected_plan"] = plan
                return client.post("/api/import/xlsx", files=files, data=form)

            self.assertEqual(apply_plan().status_code, 409)
            preview = client.post("/api/import/xlsx", files=files).json()
            self.assertEqual(preview["match_details"][0]["target_id"], old["id"])
            self.assertEqual(apply_plan(preview["plan"], review_status="approved").status_code, 409)
            client.patch(f"/api/records/policies/{old['id']}", json={"values": {"政策名称": "政策甲修订"}})
            new = self.create("policies", {"政策名称": "政策甲", "政策摘要": "另一个摘要"})
            self.assertEqual(apply_plan(preview["plan"]).status_code, 409)
            self.assertEqual(self.row("policies", new["id"])["values"]["政策摘要"], "另一个摘要")
            reviewed = client.post("/api/import/xlsx", files=files).json()
            client.patch(f"/api/records/policies/{new['id']}", json={"review_status": "approved"})
            self.assertEqual(apply_plan(reviewed["plan"]).status_code, 409)
            reviewed = client.post("/api/import/xlsx", files=files).json()
            self.assertTrue(apply_plan(reviewed["plan"]).json()["committed"])
            self.assertEqual(self.row("policies", new["id"])["values"]["政策摘要"], "待确认摘要")

    def test_relation_writes_reject_reused_ids_on_both_sides(self):
        with TestClient(create_app(self.db.path)) as client:
            teacher = self.create("faculty", {"姓名": "老师甲"})
            paper = self.create("papers", {"论文标题": "论文甲"})
            teacher_url = f"/api/records/faculty/{teacher['id']}"
            paper_url = f"/api/records/papers/{paper['id']}"
            identities = {"source_created_at": paper["created_at"], "target_created_at": teacher["created_at"]}
            self.assertEqual(client.delete(paper_url, params={"block_recrawl": "false"}).status_code, 204)
            replacement = self.create("papers", {"论文标题": "论文乙"})
            self.assertEqual(paper["id"], replacement["id"])
            endpoints = ("related", "related-overrides")
            for route in endpoints:
                response = client.delete(f"{paper_url}/{route}/faculty/{teacher['id']}", params=identities)
                self.assertEqual(response.status_code, 409, response.text)
            form = {"target": "faculty", "target_id": teacher["id"], **identities}
            self.assertEqual(client.post(paper_url + "/related", json=form).status_code, 409)
            self.assertEqual(client.delete(teacher_url, params={"block_recrawl": "false"}).status_code, 204)
            new_teacher = self.create("faculty", {"姓名": "老师乙"})
            self.assertEqual(teacher["id"], new_teacher["id"])
            form["source_created_at"] = replacement["created_at"]
            self.assertEqual(client.post(paper_url + "/related", json=form).status_code, 409)
            with self.db.engine.connect() as conn:
                self.assertIsNone(conn.scalar(select(research_link_overrides.c.record_id)))
            form["target_created_at"] = new_teacher["created_at"]
            self.assertEqual(client.post(paper_url + "/related", json=form).status_code, 200)

    def test_refresh_and_cleanup_skip_invalid_historical_authorship(self):
        self.add_evidence([{"id": "https://openalex.org/W100", "authorships": []}])
        with self.db.write() as conn:
            latest = now()
            conn.execute(insert(snapshots).values(source_id=PAPERS, url="https://api.openalex.org/works",
                request_key="scientific-fixture", content_hash="incomplete", content_type="application/json",
                http_status=200, fetched_at=latest, last_seen_at=latest, content_gzip=gzip.compress(b'{"results":')))
        with self.assertLogs("app.paper_evidence", level="WARNING"):
            self.assertEqual(refresh_links(self.db, force=True)["status"], "succeeded")
        preview = cleanup(self.db, dry_run=True)
        self.assertEqual((preview["snapshot_count"], preview["invalid_authorship_snapshots"]), (1, 1))
        with self.assertLogs("app.paper_evidence", level="WARNING"):
            self.assertEqual(cleanup(self.db)["snapshot_count"], 1)
        with self.db.engine.connect() as conn:
            self.assertEqual(conn.scalars(select(snapshots.c.content_hash)).all(), ["fixture"])

    def test_invalid_openalex_page_is_not_saved_as_successful_evidence(self):
        response = httpx.Response(200, content=b'{"results":', headers={"Content-Type": "application/json"})
        with patch("app.collectors.base.httpx.Client", return_value=httpx.Client(
                transport=httpx.MockTransport(lambda request: response))):
            saved = RunManager(self.db).execute(PAPERS)
        self.assertEqual(saved["status"], "failed")
        with self.db.engine.connect() as conn:
            self.assertIsNone(conn.scalar(select(snapshots.c.id)))

    def test_new_refresh_generation_requeues_a_completed_failure(self):
        with self.db.write() as conn:
            request_refresh(conn)
        with patch("app.research_refresh.link_faculty_papers", side_effect=ValueError("fixture")):
            self.assertEqual(refresh_links(self.db)["status"], "failed")
        self.assertEqual(refresh_links(self.db)["status"], "failed")
        with self.db.write() as conn:
            request_refresh(conn)
        self.assertEqual(refresh_status(self.db)["status"], "pending")
        self.assertEqual(refresh_links(self.db)["status"], "succeeded")
        status = refresh_status(self.db)
        self.assertEqual(status["requested"], status["completed"])

    def test_refresh_gives_sqlite_busy_one_delayed_retry_per_generation(self):
        with self.db.write() as conn:
            request_refresh(conn)
        busy = sqlite3.OperationalError("database is locked")
        busy.sqlite_errorcode = sqlite3.SQLITE_BUSY
        error = OperationalError(None, None, busy)
        with patch("app.research_refresh.link_faculty_papers", side_effect=error) as rebuild:
            self.assertEqual(refresh_links(self.db)["status"], "failed")
            self.assertEqual(refresh_status(self.db)["status"], "pending")
            self.assertEqual(refresh_links(self.db)["status"], "pending")
            self.assertEqual(rebuild.call_count, 1)
            future = (datetime.now(timezone.utc) + timedelta(minutes=1)).isoformat(timespec="microseconds")
            with patch("app.research_refresh.now", return_value=future):
                self.assertEqual(refresh_links(self.db)["status"], "failed")
            self.assertEqual(refresh_status(self.db)["status"], "failed")
            self.assertEqual(refresh_links(self.db)["status"], "failed")
            self.assertEqual(rebuild.call_count, 2)

    def test_unit_sync_and_discovery_keep_homonyms_in_their_own_branches(self):
        sync_units(self.db, [Unit("a", "甲学院", "学院"), Unit("b", "乙学院", "学院")])
        rows = {row["unit_key"]: row for row in units(self.db)}
        with TestClient(create_app(self.db.path)) as client:
            self.assertEqual(client.post("/api/units", json={"name": "共享研究中心", "type": "研究机构",
                "parent_id": rows["a"]["id"]}).status_code, 201)
        data = [Unit("b", "乙学院", "学院"), Unit("b-center", "共享研究中心", "研究机构", "b",
                faculty_url="https://faculty.ecnu.edu.cn/center")]
        sync_units(self.db, data)
        sync_units(self.db, data)
        matches = [row for row in units(self.db) if row["name"] == "共享研究中心"]
        self.assertEqual({(row["parent_id"], bool(row["faculty_url"])) for row in matches},
                         {(rows["a"]["id"], False), (rows["b"]["id"], True)})
        self.assertEqual(len(matches), 2)
        cfg = self.db.config["sources"][FACULTY] | {"parents": {"甲学院": {}, "乙学院": {}},
            "selectors": {"groups": "section", "group_name": "h2", "unit_link": "a"}}
        collector = FacultyCollector(RunContext(RunManager(self.db), self.db.source(FACULTY), None,
                                               now(), "full", {}, True))
        collector.config = cfg
        html = BeautifulSoup('<section><h2>学院</h2><a href="/a">甲学院</a><a href="/b">乙学院</a></section>'
            '<section><h2>甲学院</h2><a href="/a-center">共享研究中心</a></section>'
            '<section><h2>乙学院</h2><a href="/b-center">共享研究中心</a></section>', "html.parser")
        with patch.object(collector, "html", return_value=html), patch.object(collector, "directory_api", return_value={
            "data": [{"collegeId": n, "collegeName": "共享研究中心", "fullDepartName": name + "、共享研究中心", "count": 1}
                     for n, name in enumerate(("甲学院", "乙学院"), 1)], "total": 2}):
            discovered = [u for u in collector.discover() if u.name == "共享研究中心"]
        self.assertEqual({u.parent_key for u in discovered}, {"ecnu:甲学院", "ecnu:乙学院"})
        self.assertEqual(len({u.faculty_url for u in discovered}), 2)

    def test_source_affiliation_withdrawal_preserves_other_and_manual_evidence(self):
        sync_units(self.db, [Unit(k, k, "学院") for k in ("甲学院", "乙学院", "丙学院")])
        a, b, c = [row["id"] for row in sorted(units(self.db), key=lambda row: row["id"])]
        lens = "ecnu_lens_scholar"
        key = "doi:10.1000/affiliation"

        def emit(conn, source, affiliations):
            return upsert_entry(conn, source, Entry("papers", key,
                {"论文标题": "署名更正", "DOI/链接": "https://doi.org/10.1000/affiliation"}, "",
                org_ids=affiliations), return_id=True)

        with self.db.write() as conn:
            _, record_id = emit(conn, PAPERS, (a, b))
            emit(conn, lens, (b,))
            conn.execute(insert(paper_org).values(paper_id=record_id, unit_id=c, basis="manual"))
            emit(conn, PAPERS, None)
            self.assertEqual(set(conn.execute(select(paper_org.c.unit_id, paper_org.c.basis))),
                             {(a, "source"), (b, "source"), (c, "manual")})
            self.assertEqual(emit(conn, PAPERS, ())[0], "updated")
        self.assertEqual(refresh_links(self.db, force=True)["status"], "succeeded")
        with self.db.engine.connect() as conn:
            self.assertEqual(set(conn.execute(select(paper_org.c.unit_id, paper_org.c.basis))),
                             {(b, "source"), (c, "manual")})

    def test_lens_empty_body_keeps_watermark_and_valid_zero_result_completes(self):
        patent_source = "ecnu_lens_patents"
        scholar_source = "ecnu_lens_scholar"
        with patch("app.collectors.lens_patents.token", return_value="fixture"), patch.object(
                LensPatentCollector, "fetch", return_value=b""):
            self.assertEqual(RunManager(self.db).execute(patent_source)["status"], "failed")
        self.assertEqual(self.db.source(patent_source)["cursor_json"], {})
        with patch("app.collectors.lens_patents.token", return_value="fixture"), patch.object(
                LensPatentCollector, "fetch", return_value=b'{"data":[],"total":0}'):
            self.assertEqual(RunManager(self.db).execute(patent_source)["status"], "succeeded")
        self.assertTrue(any("watermark" in value for value in self.db.source(patent_source)["cursor_json"].values()))
        with patch("app.collectors.lens_scholar.token", return_value="fixture"), patch.object(
                LensScholarCollector, "fetch", return_value=b""):
            self.assertEqual(RunManager(self.db).execute(scholar_source)["status"], "failed")

    def test_excel_grid_budget_preserves_normal_sparse_sheets(self):
        book = Workbook()
        sheet = book.active
        sheet.title = EXCEL_SHEETS["policies"]
        sheet["A1"] = "政策名称"
        sheet["A8"] = "常规稀疏工作表"
        output = BytesIO()
        book.save(output)
        book.close()
        with patch("app.importer.MAX_GRID_ROWS", 4):
            rejected = import_xlsx(self.db, BytesIO(output.getvalue()))
        self.assertIn("行列坐标", rejected["errors"][0]["message"])
        allowed = import_xlsx(self.db, BytesIO(output.getvalue()))
        self.assertEqual(allowed["tables"]["policies"]["will_insert"], 1)

    def test_scientific_notation_recovery_and_excel_roundtrip(self):
        title = "10<sup>-6</sup> and x<sup>2</sup> versus x<sub>2</sub>"
        self.assertEqual(clean_paper_text(title), "10^-6 and x^2 versus x_2")
        self.assertEqual(clean_paper_text("Example Author<sup>1</sup>", author=True), "Example Author")
        table = records["papers"]
        raw = {"论文标题": title, "技术摘要": "At 10<sup>-6</sup> mol/L"}
        first = self.create("papers", {"论文标题": "backup fixture"})
        protected = self.create("papers", {"论文标题": "manual fixture"})
        snapshot = self.create("papers", {"论文标题": "snapshot fixture", "DOI/链接": "https://doi.org/10.1234/example"})
        with self.db.write() as conn:
            for record in (first, protected):
                values = record["values"] | raw
                conn.execute(update(table).where(table.c.id == record["id"]).values(
                    values=values, locked_fields=["技术摘要"] if record is protected else []))
        backup = self.db.backup_existing("scientific-fixture")
        with self.db.write() as conn:
            for record in (first, protected, snapshot):
                values = record["values"] | {"技术摘要": "At 10-6 mol/L"}
                if record is not snapshot:
                    values["论文标题"] = "10-6 and x2 versus x2"
                conn.execute(update(table).where(table.c.id == record["id"]).values(values=values))
        self.add_evidence([{"id": "https://openalex.org/W42", "doi": "https://doi.org/10.1234/example",
                            "abstract_inverted_index": {"At": [0], "10<sup>-6</sup>": [1], "mol/L": [2]}}])
        preview = recover_paper_notation(self.db, backup)
        self.assertEqual((preview["updated"], preview["locked_skipped"]), (3, 1))
        self.assertEqual({row["evidence"] for row in preview["differences"]}, {"backup", "snapshot"})
        self.assertEqual(self.row("papers", first["id"])["values"]["技术摘要"], "At 10-6 mol/L")
        result = recover_paper_notation(self.db, backup, apply=True)
        self.assertEqual(result["differences"], preview["differences"])
        self.assertEqual(result["research_refresh"]["status"], "pending")
        self.assertEqual(self.row("papers", snapshot["id"])["values"]["技术摘要"], "At 10^-6 mol/L")
        self.assertEqual(self.row("papers", protected["id"])["values"]["技术摘要"], "At 10-6 mol/L")
        self.assertEqual(recover_paper_notation(self.db, backup)["updated"], 0)
        exported = excel_file(self.db, None, kind="papers")
        report = import_xlsx(self.db, BytesIO(exported))
        self.assertEqual((report["failed"], report["tables"]["papers"]["will_skip"]), (0, 3))

    def test_mathml_script_structure_in_paper_fields(self):
        cases = (
            ("<mml:math><mml:msup><mml:mn>10</mml:mn><mml:mn>−3</mml:mn></mml:msup></mml:math>", "10^−3"),
            ("&lt;math&gt;&lt;msub&gt;&lt;mi&gt;x&lt;/mi&gt;&lt;mi&gt;α&lt;/mi&gt;&lt;/msub&gt;&lt;/math&gt;", "x_α"),
            ("<msubsup><mi>x</mi><mrow><mi>i</mi><mo>+</mo><mn>1</mn></mrow><mn>2</mn></msubsup>", "x_(i+1)^2"),
            ("<msup><msub><mi>x</mi><mi>i</mi></msub><mn>2</mn></msup>", "(x_i)^2"),
            ("<math><semantics><msup><mrow><mi>a</mi><mo>&lt;</mo><mi>b</mi></mrow><mn>2</mn></msup>"
             "<annotation encoding='application/x-tex'>duplicate</annotation></semantics></math>", "(a<b)^2"),
            ("<msup><mi>x</mi></msup> and H<sub>2</sub>O", "x and H_2O"),
            ("<p><msub><mi>x</mi><mn>0</mn></msub> and <msup><mi>y</mi><mn>0</mn></msup></p>", "x_0 and y^0"),
        )
        for raw, expected in cases:
            with self.subTest(raw=raw):
                self.assertEqual(clean_paper_text(raw), expected)
                self.assertEqual(clean_paper_text(expected), expected)

        raw_title, expected_title = cases[2]
        raw_abstract = "At <p:msup><p:mn>10</p:mn><p:mn>-6</p:mn></p:msup> mol/L"
        work = {"title": raw_title, "abstract_inverted_index": {
            token: [i] for i, token in enumerate(raw_abstract.split())}}
        values = paper_values(work)
        self.assertEqual((values["论文标题"], values["技术摘要"]), (expected_title, "At 10^-6 mol/L"))
        with self.db.write() as conn:
            status, ident = upsert_entry(conn, "ecnu_lens_scholar", Entry(
                "papers", "lens:mathml", {"论文标题": raw_title, "技术摘要": raw_abstract}, ""), return_id=True)
        self.assertEqual(status, "inserted")
        saved = self.row("papers", ident)["values"]
        self.assertEqual((saved["论文标题"], saved["技术摘要"]), (expected_title, "At 10^-6 mol/L"))

    def test_mathml_notation_recovery_from_both_legacy_formats(self):
        formula = "<math><msup><mn>10</mn><mn>−3</mn></msup></math>"
        raw = f"x<sup>2</sup> and {formula}"
        backup_row = self.create("papers", {"论文标题": "MathML backup fixture"})
        snapshot_row = self.create("papers", {"论文标题": "MathML snapshot fixture", "DOI/链接": "10.1234/mathml"})
        table = records["papers"]
        with self.db.write() as conn:
            conn.execute(update(table).where(table.c.id == backup_row["id"]).values(values=backup_row["values"] | {
                "论文标题": raw, "技术摘要": raw}))
        backup = self.db.backup_existing("mathml-fixture")
        with self.db.write() as conn:
            conn.execute(update(table).where(table.c.id == backup_row["id"]).values(values=backup_row["values"] | {
                "论文标题": "x^2 and 10−3", "技术摘要": "x^2 and 10−3"}, locked_fields=["技术摘要"]))
            conn.execute(update(table).where(table.c.id == snapshot_row["id"]).values(values=snapshot_row["values"] | {
                "技术摘要": "At 10−3 mol/L"}))
        self.add_evidence([{"id": "https://openalex.org/W22", "doi": "https://doi.org/10.1234/mathml",
                            "title": f"Snapshot {formula}",
                            "abstract_inverted_index": {"At": [0], formula: [1], "mol/L": [2]}}])

        preview = recover_paper_notation(self.db, backup)
        self.assertEqual((preview["updated"], preview["locked_skipped"]), (2, 1))
        self.assertEqual({(item["evidence"], item["field"], item["after"]) for item in preview["differences"]}, {
            ("backup", "论文标题", "x^2 and 10^−3"), ("snapshot", "技术摘要", "At 10^−3 mol/L")})
        self.assertEqual(self.row("papers", backup_row["id"])["values"]["论文标题"], "x^2 and 10−3")
        self.assertEqual(recover_paper_notation(self.db, backup, apply=True)["differences"], preview["differences"])
        restored = self.row("papers", backup_row["id"])["values"]
        self.assertEqual((restored["论文标题"], restored["技术摘要"]), ("x^2 and 10^−3", "x^2 and 10−3"))
        manual = self.row("papers", snapshot_row["id"])["values"]
        self.assertEqual((manual["论文标题"], manual["技术摘要"]), ("MathML snapshot fixture", "At 10^−3 mol/L"))
        self.assertEqual(recover_paper_notation(self.db, backup)["updated"], 0)
        report = import_xlsx(self.db, BytesIO(excel_file(self.db, None, kind="papers")))
        self.assertEqual((report["failed"], report["tables"]["papers"]["will_skip"]), (0, 2))

    def test_explicit_new_number_skips_weak_match_and_strong_conflict_rolls_back(self):
        old = self.create("papers", {"论文标题": "同题论文", "作者": "原作者"})
        with patch.dict(os.environ, {"KB_ENABLE_EXCEL_IMPORT_WRITES": "1"}):
            columns = ["论文标题", "成果编号", "作者"]
            result = import_xlsx(self.db, workbook("papers", columns, ["同题论文", "EXT-01", "新作者"]))
            self.assertEqual(result["tables"]["papers"]["will_insert"], 1)
            self.assertEqual(result["match_details"][0]["target_id"], old["id"])
            self.assertTrue(import_xlsx(self.db, workbook("papers", columns, ["同题论文", "EXT-01", "新作者"]),
                                        dry_run=False)["committed"])
            strong = self.create("papers", {"论文标题": "其他论文", "DOI/链接": "https://doi.org/10.1000/conflict"})
            for dry_run in (True, False):
                sheet = workbook("papers", ["论文标题", "成果编号", "DOI/链接"],
                                 ["冲突", old["record_code"], "https://doi.org/10.1000/conflict"])
                result = import_xlsx(self.db, sheet, dry_run=dry_run)
                self.assertFalse(result["committed"])
                self.assertIn("指向不同记录", result["errors"][0]["message"])
                self.assertIn(strong["id"], [row["target_id"] for row in result["match_details"]])
        self.assertEqual(self.row("papers", old["id"])["values"]["作者"], "原作者")

    def test_partial_details_and_explicit_replacement(self):
        service = self.create("services", {"标题": "服务", "章节": [
            {"章节名称": "申请", "章节原文": "保留"}, {"章节名称": "续期", "章节原文": "仍保留"}]})
        company = self.create("companies", {"企业名称": "测试公司", "年度经营数据": [
            {"年度": 2025, "销售收入": 12, "研发费用": 2}, {"年度": 2024, "销售收入": 7}]})
        with patch.dict(os.environ, {"KB_ENABLE_EXCEL_IMPORT_WRITES": "1"}):
            report = import_xlsx(self.db, workbook("services", ["标题", "章节名称", "页码范围"],
                                 ["服务", "申请", "3"]), dry_run=False)
            self.assertTrue(report["committed"])
            details = self.row("services", service["id"])["values"]["章节"]
            self.assertEqual([(row["章节名称"], row["章节原文"]) for row in details], [("申请", "保留"), ("续期", "仍保留")])
            self.assertTrue(import_xlsx(self.db, workbook("companies", ["企业名称", "年度", "研发费用"],
                                                         ["测试公司", 2025, 3]), dry_run=False)["committed"])
            company_details = self.row("companies", company["id"])["values"]["年度经营数据"]
            self.assertEqual([(item["年度"], item["销售收入"]) for item in company_details], [(2025, 12), (2024, 7)])
            self.assertFalse(import_xlsx(self.db, workbook("services", ["标题", "页码范围"], ["服务", "99"]),
                                         dry_run=False)["committed"])
            self.assertFalse(import_xlsx(self.db, workbook("services", ["标题", "章节名称", "页码范围"],
                                         ["服务", "未登记", "99"]), dry_run=False)["committed"])
            args = ["标题", "章节名称", "明细操作"], ["服务", "申请", "替换章节"]
            preview = import_xlsx(self.db, workbook("services", *args))
            self.assertEqual(len(preview["detail_replacements"][0]["removed"]), 2)
            self.assertTrue(import_xlsx(self.db, workbook("services", *args), dry_run=False)["committed"])
            self.assertEqual(len(self.row("services", service["id"])["values"]["章节"]), 1)

    def test_openalex_restarts_reordered_pages_and_checks_window_total(self):
        pages = iter([([1, 2, 3], 3), ([4, 1, 2, 3], 4), ([1], 2)])
        requests = []

        class Collector(OpenAlexCollector):
            def fetch(self, url, *, params, cache_if=None):
                requests.append(params)
                ids, count = next(pages)
                return json.dumps({"results": [{"id": f"W{i}", "title": f"论文{i}"} for i in ids],
                                   "meta": {"count": count}})

        with patch.dict(COLLECTORS, {PAPERS: Collector}), patch.dict(os.environ, {"OPENALEX_API_KEY": "fixture-key"}):
            manager = RunManager(self.db)
            first = manager.execute(PAPERS, overrides={"max_papers": 2})
            second = manager.execute(PAPERS, overrides={"max_papers": 2})
            broken = manager.execute(PAPERS, overrides={"max_papers": 2})
        self.assertEqual((first["status"], second["status"], broken["status"]), ("partial", "succeeded", "failed"))
        self.assertEqual((first["inserted"], second["inserted"]), (2, 2))
        self.assertEqual(requests[0]["filter"], requests[1]["filter"])
        self.assertIn("to_publication_date:", requests[0]["filter"])

    def test_faculty_keyword_failure_retries_same_new_detail_with_version_guard(self):
        url = "https://faculty.ecnu.edu.cn/fixture"
        old = Entry("faculty", url, {"姓名": "示例人", "研究方向详述": "历史地理", "研究方向关键词": "历史地理"}, url)
        with self.db.write() as conn:
            _, ident = upsert_entry(conn, FACULTY, old, return_id=True)
        manager = RunManager(self.db)
        claim = manager.claim(FACULTY, "incremental", "cli")
        ctx = RunContext(manager, self.db.source(FACULTY), *claim, "incremental", {}, False)
        entry = Entry("faculty", url, {"姓名": "示例人", "研究方向详述": "农业地理"}, url,
                      faculty_research_source=(url, "农业地理"))
        with patch("app.runner.KeywordModel") as model:
            ctx.keyword_model = model.return_value
            ctx.keyword_model.extract.side_effect = [KeywordProviderError("fixture transient"), "农业地理"]
            ctx.emit(entry)
            self.assertEqual(self.row("faculty", ident)["values"]["研究方向关键词"], "历史地理")
            with self.db.engine.connect() as conn:
                self.assertTrue(conn.scalar(select(faculty_keyword_states.c.pending)))
            ctx.emit(entry)
            ctx.emit(entry)
            self.assertEqual(ctx.keyword_model.extract.call_count, 2)
        self.assertEqual(self.row("faculty", ident)["values"]["研究方向关键词"], "农业地理")

    def test_backfill_enqueues_atomically_and_new_retry_survives_old_failure(self):
        table = records["faculty"]
        row = self.create("faculty", {"姓名": "示例人"})
        with self.db.write() as conn:
            conn.execute(update(table).where(table.c.id == row["id"]).values(
                values={"姓名": "示例人", "研究方向关键词": "农业地理,理学博士"}, locked_fields=[]))
            conn.execute(update(research_refresh).values(completed=research_refresh.c.requested, status="succeeded"))
        before = refresh_status(self.db)["requested"]
        self.assertEqual(backfill_school_data(self.db, dry_run=True)["research_refresh"]["status"], "would_enqueue")
        with patch("app.school_data_backfill.request_refresh", side_effect=ValueError("fixture failure")):
            with self.assertRaisesRegex(ValueError, "fixture failure"):
                backfill_school_data(self.db)
        self.assertEqual(self.row("faculty", row["id"])["values"]["研究方向关键词"], "农业地理,理学博士")
        self.assertEqual(refresh_status(self.db)["requested"], before)
        self.assertEqual(backfill_school_data(self.db)["research_refresh"]["status"], "pending")

        def fail_with_requeue(db):
            with db.write() as conn:
                request_refresh(conn, retry=True)
            raise ValueError("fixture delayed failure")

        with patch("app.research_refresh.link_faculty_papers", side_effect=fail_with_requeue):
            self.assertEqual(refresh_links(self.db)["status"], "failed")
        self.assertEqual(refresh_status(self.db)["status"], "pending")
        with patch("app.research_refresh.link_faculty_papers", return_value={}), \
             patch("app.research_refresh.link_faculty_patents", return_value={}):
            self.assertEqual(refresh_links(self.db)["status"], "succeeded")

    def test_explicit_bulk_snapshot_rejects_reused_id_in_both_endpoints(self):
        old = self.create("papers", {"论文标题": "旧档"})
        target = {key: old[key] for key in ("id", "created_at", "updated_at")}
        with TestClient(create_app(self.db.path)) as client:
            url = "/api/records/papers"
            self.assertEqual(client.delete(f"{url}/{old['id']}").status_code, 204)
            new = client.post(url, json={"values": {"论文标题": "新档", "技术摘要": "摘要"}}).json()
            self.assertEqual(new["id"], old["id"])
            for path, extra in ((f"{url}/batch-review", {"target": "ignored"}), ("/api/enrich/papers/jobs", {})):
                response = client.post(path, json={"targets": [target]} | extra)
                self.assertEqual(response.status_code, 409, response.text)
                self.assertIn("选择已失效", response.json()["detail"])
        self.assertEqual(self.row("papers", new["id"])["review_status"], "pending")

    def test_model_auth_stop_rate_limit_and_service_circuit(self):
        rows = [self.create("papers", {"论文标题": f"论文{i}", "技术摘要": f"摘要{i}"}) for i in range(4)]
        targets = [(row["id"], row["created_at"], row["updated_at"]) for row in rows]
        settings = {"LLM_API_BASE": "https://model.example", "LLM_API_KEY": "fixture", "LLM_MODEL": "fixture"}
        for statuses, expected_calls, expected_waits in (([401], 1, []), ([403], 1, []), ([503] * 3, 3, [1, 2]),
                                                         ([429, 200, 401], 3, [2])):
            task = PaperEnrichmentTask(self.db)
            state = {"consecutive": 0, "halt": ""}
            remaining = iter(statuses)
            calls = []

            def send(request):
                status = next(remaining)
                calls.append(status)
                if status == 200:
                    content = json.dumps({PAPER_FIELD: "问题？"})
                    return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})
                return httpx.Response(status, headers={"Retry-After": "2"} if status == 429 else {})

            with self.subTest(statuses=statuses), patch.dict(os.environ, settings), \
                 httpx.Client(transport=httpx.MockTransport(send)) as client, patch.object(task.stop, "wait", return_value=False) as wait:
                applied, _, failed, _ = task._batch(targets, LLMEnricher(client), state)
                self.assertEqual(len(calls), expected_calls)
                self.assertEqual([call.args[0] for call in wait.call_args_list], expected_waits)
                self.assertEqual(failed, 1)
                self.assertTrue(state["halt"])
                self.assertEqual(len(applied), int(200 in statuses))
        self.assertEqual(self.row("papers", rows[0]["id"])["values"].get(PAPER_FIELD), "问题？")

    def test_openalex_match_reads_cleaned_credit_and_uses_ids_only_for_single_author(self):
        with self.db.write() as conn:
            upsert_entry(conn, PAPERS, Entry("papers", "openalex:W42", {"论文标题": "署名样本"}, ""))
        institution = self.db.config["sources"][PAPERS]["institution_id"]
        affiliation = [{"raw_affiliation_string": "East China Normal University", "institution_ids": [institution]}]
        items = [
            {"raw_author_name": "<i>Sample Alpha</i><sup>1</sup>", "author": {"id": "A11", "display_name": "Sample Alpha"},
             "raw_orcid": "0000-0002-1825-0097", "affiliations": affiliation},
            {"raw_author_name": "<p>Demo Beta<sup>1</sup>, Person Gamma<sup>2</sup></p>",
             "author": {"id": "A22", "display_name": "Demo Beta"}, "affiliations": affiliation},
        ]
        work = {"id": "W42", "authorships": items}
        self.add_evidence([work])
        self.assertEqual(paper_author_fields(work)["作者"], "Sample Alpha,Demo Beta,Person Gamma")
        with self.db.engine.connect() as conn:
            actual = {(author.name, author.ref, author.orcid) for author in cached_authorships(conn, self.db.config)}
        self.assertIn(("Sample Alpha", "A11", "0000-0002-1825-0097"), actual)
        self.assertIn(("Demo Beta", "", ""), actual)
        self.assertIn(("Person Gamma", "", ""), actual)

    def test_keyword_topic_filter_agrees_across_online_import_and_backfill(self):
        source = "理学博士，农业地理"
        topics = [{"term": "理学博士", "evidence": source}, {"term": "农业地理", "evidence": source}]
        self.assertEqual(serialize_terms(topics, source), "农业地理")
        self.assertEqual(validate_topics([source], json.dumps({"topics": topics})), "农业地理")

    def test_shared_stream_budget_checks_bytes_deadline_and_cancellation(self):
        with self.assertRaises(ResponseTooLarge):
            list(ReadBudget(1, 2).chunks(httpx.Response(200, content=b"123")))

        class Delayed:
            def iter_bytes(self):
                yield b"a"
                yield b"b"

        with patch("app.network.time.monotonic", side_effect=[0, 0, 0, 2]):
            with self.assertRaises(httpx.ReadTimeout):
                list(ReadBudget(1, 2).chunks(Delayed()))
        from app.errors import Cancelled

        def stop():
            raise Cancelled("fixture stop")

        with self.assertRaises(Cancelled):
            list(ReadBudget(1, 2, stop).chunks(Delayed()))

    def test_archive_paths_escape_supplementary_characters_and_keep_source_title(self):
        title = "示例" + chr(0x24ADF)
        record = self.create("companies", {"企业名称": title})
        blob = self.db.attachment_root / "blobs" / "fixture.pdf"
        blob.parent.mkdir(parents=True)
        blob.write_bytes(b"%PDF-1.5")
        with self.db.write() as conn:
            conn.execute(insert(attachments).values(kind="companies", record_id=record["id"], identity="fixture-unicode",
                role="source_pdf", source_url="", filename=title + ".pdf", fetch_status="downloaded",
                relative_path="blobs/fixture.pdf"))

        output, _ = bundle_file(self.db, None)
        self.addCleanup(output.unlink, missing_ok=True)
        with ZipFile(output) as archive:
            manifest = json.loads(archive.read("manifest.json"))
            item = next(item for item in manifest["原件"] if item["标题"] == title)
            path = item["包内"]
            self.assertEqual(path.count("~24ADF~"), 2)
            self.assertTrue(path.endswith("示例~24ADF~.pdf"))
            self.assertNotIn(chr(0x24ADF), path)
            self.assertEqual(archive.read(path), b"%PDF-1.5")

    def test_archive_paths_limit_utf8_length_and_keep_extension(self):
        title = "很长的中文资料标题" * 20
        record = self.create("companies", {"企业名称": title})
        blob = self.db.attachment_root / "blobs" / "long-title.pdf"
        blob.parent.mkdir(parents=True)
        blob.write_bytes(b"%PDF-1.5")
        with self.db.write() as conn:
            conn.execute(insert(attachments).values(kind="companies", record_id=record["id"], identity="fixture-long-name",
                role="source_pdf", source_url="", filename="附件原始名称" * 25 + ".pdf", fetch_status="downloaded",
                relative_path="blobs/long-title.pdf"))

        output, _ = bundle_file(self.db, None)
        self.addCleanup(output.unlink, missing_ok=True)
        with ZipFile(output) as archive:
            manifest = json.loads(archive.read("manifest.json"))
            item = next(item for item in manifest["原件"] if item["标题"] == title)
            path = item["包内"]
            self.assertLessEqual(len(path.encode("utf-8")), 259)
            self.assertIn(f"/{item['编号']}/", path)
            self.assertTrue(path.endswith(".pdf"))
            self.assertEqual(archive.read(path), b"%PDF-1.5")

    def test_archive_lease_crosses_processes_and_a_missing_file_is_reported(self):
        record = self.create("policies", {"政策名称": "样本"})
        blob = self.db.attachment_root / "blobs" / "original.pdf"
        blob.parent.mkdir(parents=True)
        blob.write_bytes(b"%PDF-1.5")
        with self.db.write() as conn:
            conn.execute(insert(attachments).values(kind="policies", record_id=record["id"], identity="fixture",
                role="source_pdf", source_url="", filename="original.pdf", fetch_status="downloaded",
                relative_path="blobs/original.pdf"))
        child = ("from app.attachments import attachment_read_lease\nfrom app.db import Database\n"
                 "from app.store import Conflict\nimport sys\n"
                 "try:\n    with attachment_read_lease(Database(sys.argv[1]), timeout=.15): pass\n"
                 "except Conflict: sys.exit(9)\n")
        with attachment_read_lease(self.db):
            self.assertEqual(subprocess.run([sys.executable, "-B", "-c", child, str(self.db.path)],
                                            capture_output=True, timeout=8).returncode, 9)
        self.assertEqual(subprocess.run([sys.executable, "-B", "-c", child, str(self.db.path)],
                                        capture_output=True, timeout=8).returncode, 0)
        original = ZipFile.write

        def write(archive, path, *args, **kwargs):
            if Path(path) == blob:
                raise FileNotFoundError(path)
            return original(archive, path, *args, **kwargs)

        with patch.object(ZipFile, "write", write):
            output, _ = bundle_file(self.db, None)
        try:
            with ZipFile(output) as archive:
                manifest = json.loads(archive.read("manifest.json"))
                self.assertEqual(manifest["取得状态汇总"]["failed"], 1)
                self.assertIsNone(archive.testzip())
        finally:
            output.unlink()
