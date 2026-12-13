import re
import tempfile
import unittest
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from zipfile import ZipFile, ZIP_BZIP2

import httpx
from fastapi.testclient import TestClient
from openpyxl import Workbook
from sqlalchemy import select, update

from app.attachments import LinkOnly, Original, fetch_original_attempt
from app.db import Database, records
from app.errors import Cancelled
from app.export import EXCEL_SHEETS, PreparedExports
from app.faculty_keyword_model import redact_matching, REDACTED
from app.importer import parse_workbook
from app.main import create_app, RecordForm
from app.network import ReadBudget
from app.paper_faculty import change_relation
from app.paper_text import clean_paper_text
from app.store import Conflict, save_record
from scripts.collect_faculty_publications import credits, split_citations
from scripts.faculty_cn_preview import parse_citation, safe
from scripts.faculty_cn_batch import target, rules


class DecemberAudit(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.db = Database(self.root / "fixture.sqlite3")
        self.addCleanup(self.db.engine.dispose)
        self.db.initialize()

    def test_education_merge_keeps_each_source_once(self):
        from app.db import org, paper_org, paper_org_sources, sources
        from scripts.consolidate_education import consolidate

        paper = save_record(self.db, "papers", None, RecordForm(values={"论文标题": "教育研究"}))
        with self.db.write() as conn:
            parent = conn.scalar(select(org.c.id).where(org.c.unit_key == "ecnu:教育学部"))
            if parent is None:
                parent = conn.execute(org.insert().values(
                    unit_key="ecnu:教育学部", name="教育学部", type="school")).inserted_primary_key[0]
            child = conn.execute(org.insert().values(
                unit_key="test:child", name="测试系", type="department", parent_id=parent)).inserted_primary_key[0]
            first, second = conn.scalars(select(sources.c.id).limit(2))
            conn.execute(paper_org.insert().values(paper_id=paper["id"], unit_id=child))
            for source, unit in ((first, parent), (first, child), (second, child)):
                conn.execute(paper_org_sources.insert().values(
                    paper_id=paper["id"], source_id=source, unit_id=unit))
            consolidate(conn.connection.driver_connection, {"测试系"}, set())
            self.assertEqual(set(conn.execute(select(paper_org_sources.c.source_id, paper_org_sources.c.unit_id))),
                             {(first, parent), (second, parent)})

    def test_optimistic_revision_ignores_enrichment_but_observes_new_papers(self):
        paper = save_record(self.db, "papers", None, RecordForm(values={"论文标题": "旧论文"}))
        calls = []
        table = records["papers"]

        def plan(conn):
            calls.append(len(conn.execute(select(table.c.id)).all()))
            if len(calls) == 1:
                save_record(self.db, "papers", None, RecordForm(values={"论文标题": "新增论文"}))
            else:
                with self.db.write() as writer:
                    writer.execute(update(table).where(table.c.id == paper["id"]).values(
                        values=paper["values"] | {"解决的核心问题": "新增问题"}))
            return calls[-1], []

        self.assertEqual(self.db.apply_research_plan(plan, dry_run=False), 2)
        self.assertEqual(calls, [1, 2])

    def test_excel_limits_and_compression(self):
        buffer = BytesIO()
        book = Workbook()
        book.active.title = EXCEL_SHEETS["papers"]
        book.active.append(["论文标题"])
        for _ in range(4):
            book.active.append([" 文本字段 " * 20])
        book.save(buffer)
        with patch("app.importer.MAX_TEXT_CHARS", 200), self.assertRaisesRegex(ValueError, "字符"):
            parse_workbook(buffer.getvalue(), [])
        with patch("app.importer.MAX_CELL_CHARS", 20), self.assertRaisesRegex(ValueError, "字符"):
            parse_workbook(buffer.getvalue(), [])
        other = BytesIO()
        with ZipFile(other, "w", compression=ZIP_BZIP2) as archive:
            archive.writestr("a", "abc")
        with self.assertRaisesRegex(ValueError, "压缩"):
            parse_workbook(other.getvalue(), [])

    def test_text_and_masking(self):
        raw = "<math><msup><mi>x</mi><mn>2</mn></msup><mi>a&lt;b&gt;c</mi></math>"
        self.assertEqual(clean_paper_text(raw), "x^2a<b>c")
        self.assertEqual(redact_matching("e\u0301", re.compile("é")), REDACTED)
        self.assertEqual(redact_matching("ﬀ尾", re.compile("f")), REDACTED + "尾")
        self.assertEqual(credits("王 明"), ("王明",))
        self.assertEqual(len(split_citations("公开论文 2010\n1.另一篇 2012")), 2)
        self.assertEqual(parse_citation("王小明 李云等.城市发展与空间结构[J].地理学报,2020(1)")[5], ["王小明", "李云"])
        self.assertFalse(target(rules()["地理学报"], 1934, 1, 2))
        self.assertEqual(safe("=1"), "'=1")

    def test_invalid_download_port_and_downgrade(self):
        ctx = SimpleNamespace(source_id="ecnu_openalex_papers", asset_wait=lambda: None)
        for url in ("https://example.org:8443/file.pdf", "https://example.org/file.pdf"):
            with patch("app.attachments.open_original_response", return_value=httpx.Response(
                    302, headers={"location": "http://example.org/file.pdf"})) as opened:
                with self.assertRaises(LinkOnly):
                    fetch_original_attempt(None, self.db, Original("source_pdf", url), "test.pdf", ctx, ["example.org"])
                self.assertEqual(opened.call_count, int(":8443" not in url))

    def test_decoding_failure_does_not_hide_cancel(self):
        cancelled = False
        def check():
            if cancelled:
                raise Cancelled()
        def stream():
            nonlocal cancelled
            cancelled = True
            raise httpx.DecodingError("interrupted")
        with self.assertRaises(Cancelled):
            list(ReadBudget(1, 128, check).chunks(SimpleNamespace(iter_bytes=stream)))

    def test_download_slots_and_expiry(self):
        store = PreparedExports()
        self.addCleanup(store.close)
        with patch("app.export.monotonic", return_value=10):
            for i in range(16):
                path = self.root / str(i)
                path.write_bytes(b"x")
                store.register(path, "test", "text/plain")
            with self.assertRaises(Conflict), store.reserve():
                self.fail("should reject before generation")
        with patch("app.export.monotonic", return_value=311):
            store.expire()
        self.assertFalse(store.files)
        self.assertFalse(path.exists())

    def test_related_identity_contract(self):
        faculty = save_record(self.db, "faculty", None, RecordForm(values={"姓名": "李云"}))
        paper = save_record(self.db, "papers", None, RecordForm(values={"论文标题": "题录"}))
        change_relation(self.db, "faculty", faculty["id"], "papers", paper["id"], include=True,
                        source_created_at=faculty["created_at"], target_created_at=paper["created_at"])
        with TestClient(create_app(self.db.path)) as client:
            result = client.get(f"/api/records/faculty/{faculty['id']}/related?target=papers").json()
            self.assertEqual(result["source_created_at"], faculty["created_at"])
            self.assertEqual(result["items"][0]["faculty_created_at"], faculty["created_at"])
            search = client.get(f"/api/records/papers?related_kind=faculty&related_id={faculty['id']}").json()
            self.assertEqual(search["source_created_at"], faculty["created_at"])
