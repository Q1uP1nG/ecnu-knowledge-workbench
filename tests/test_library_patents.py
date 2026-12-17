import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app.collectors.library_patents import LibraryPatentCollector, SOURCE
from app.db import Database
from app.runner import RunManager
from scripts.import_verified_patents import ingest, verified_entry
from test_policy_documents import policy_pdf


class LibraryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = Database(Path(tmp.name) / "test.db")
        self.addCleanup(self.db.engine.dispose)
        self.db.initialize()
        self.root = Path(tmp.name) / "patent-discovery"
        self.manager = RunManager(self.db)
        self.base = "https://lib.ecnu.edu.cn/"
        self.db.config["sources"][SOURCE].update(indexes=[self.base], pdfs=[])

    def test_incremental_and_replay(self):
        pages = {
            self.base: '<a href="next">下一页</a><a href="https://other.test/a.pdf">专利年报</a>'.encode(),
            self.base+"next": ('<a href="/a.pdf">专利季报（一）</a>' * 2).encode(),
            self.base+"a.pdf": policy_pdf(["CN116675222B", "CN116675222B"]),
        }
        with patch.object(LibraryPatentCollector, "fetch", side_effect=lambda url, **kw: pages[url]) as fetch:
            for count, options in [(3, {}), (2, {}), (0, {"replay_cache": True})]:
                result = self.manager.execute(SOURCE, overrides=options)
                self.assertEqual(result["status"], "succeeded", result)
                self.assertEqual(fetch.call_count, count)
                fetch.reset_mock()
                folder = max((self.root / "library").iterdir())
                item = json.loads((folder / "evidence.jsonl").read_text("utf8"))
                self.assertEqual(item["number"], "CN116675222B")
                self.assertEqual(item["evidence"][0]["page"], 1)
        with self.db.engine.connect() as conn:
            self.assertEqual(conn.exec_driver_sql("select count(*) from kb_patents").scalar(), 0)

    def test_bad_pdf_and_partial_inbox(self):
        inbox = self.root / "library-inbox"
        inbox.mkdir(parents=True)
        (inbox / "ecnu-2025q2-82.txt").write_text("CN116675222B", encoding="utf8")
        with patch.object(LibraryPatentCollector, "fetch", side_effect=[
                '<a href="a.pdf">专利简报</a>'.encode(), b"blocked"]):
            result = self.manager.execute(SOURCE)
        self.assertEqual(result["status"], "partial")
        self.assertEqual(result["failed"], 1)
        summary = next(self.root.glob("library/*/summary.json"))
        self.assertIn("99", json.loads(summary.read_text("utf8"))["warnings"][0])

    def test_verified_insert_and_transfer(self):
        number = "CN116675222B"
        row = {"公告或公开号": number, "源申请号": "CN202310699603.4", "标题": "Test"}
        html = f"""<dd itemprop="publicationNumber">{number}</dd><dd itemprop="title">Test</dd>
        <dd itemprop="applicationNumber">CN202310699603.4</dd><dd itemprop="inventor">Test</dd>
        <dd itemprop="assigneeCurrent">East China Normal University</dd>
        <dd itemprop="status">Active</dd><dd itemprop="publicationDate">2025-01-01</dd>
        <time itemprop="filingDate">2023-01-01</time><dd itemprop="events">Application granted</dd>
        <table><tr itemprop="legalEvents"><td>2025-01-01 GR01 Grant</td></tr></table>"""
        cover = number + " 华东师范大学"
        entry = verified_entry(row, html, cover, [])
        entries = {number: entry}
        self.assertEqual(len(ingest(self.db, entries)), 1)
        self.assertEqual(ingest(self.db, entries), {})
        for changed in (html.replace("Active", "Expired"), html.replace("GR01 Grant", "TR01 Patentee after : Other")):
            with self.assertRaises(ValueError):
                verified_entry(row, changed, cover, [])
