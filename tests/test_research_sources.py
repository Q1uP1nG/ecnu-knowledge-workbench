import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from sqlalchemy import select, update

import cli
from app.collectors.crossref import CrossrefCollector, abstracts
from app.collectors.ops_patents import OpsCollector, parse_page
from app.db import Database, records
from app.runner import RunManager
from app.store import Entry, upsert_entry
from scripts.import_verified_patents import verified_entry


class ResearchTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = Database(Path(tmp.name) / "test.db")
        self.addCleanup(self.db.engine.dispose)
        self.db.initialize()
        self.root = self.db.path.parent / "patent-discovery"
        self.manager = RunManager(self.db)

    def test_doi_update_only(self):
        table = records["papers"]
        entry = Entry("papers", "doi:10.1234/a", {"论文标题":"Test", "DOI/链接":"10.1234/a"}, "https://example.org")
        with self.db.write() as conn:
            self.assertEqual(upsert_entry(conn, "ecnu_crossref", entry), "skipped")
            upsert_entry(conn, "ecnu_openalex_papers", entry)
        raw = json.dumps({"status":"ok","message":{"total-results":1,
            "items":[{"DOI":"10.1234/A","abstract":"<jats:p>Example value</jats:p>"}]}}).encode()
        with self.assertRaises(ValueError):
            abstracts(raw, ["doi:10.1234/b"])
        with patch.object(CrossrefCollector, "fetch", return_value=raw) as fetch:
            result = self.manager.execute("ecnu_crossref")
            self.assertEqual(result["updated"], 1, result)
            self.manager.execute("ecnu_crossref", overrides={"replay_cache":True})
            self.assertEqual(fetch.call_count, 1)
        with self.db.write() as conn:
            row = conn.execute(select(table)).mappings().one()
            self.assertEqual(row["source_id"], "ecnu_openalex_papers")
            self.assertEqual(row["values"]["技术摘要"], "Example value")
            conn.execute(update(table).values(values=entry.values, is_manual_locked=True))
        self.assertEqual(self.manager.execute("ecnu_crossref", overrides={"replay_cache":True})["updated"], 0)

    def test_ops_pool(self):
        xml = b"""<root xmlns:o="urn:ops"><o:biblio-search total-result-count="1">
        <o:search-result><o:publication-reference><document-id><country>CN</country>
        <doc-number>309324119</doc-number><kind>S</kind></document-id></o:publication-reference>
        </o:search-result></o:biblio-search></root>"""
        with self.assertRaises(ValueError):
            parse_page(b"<html/>")
        with patch.dict(os.environ, EPO_CONSUMER_KEY="client", EPO_CONSUMER_SECRET="secret"), \
                patch.object(OpsCollector, "fetch", side_effect=[b'{"access_token":"test-oauth-token"}',xml]) as fetch:
            result = self.manager.execute("ecnu_ops_patents")
            self.assertEqual(result["status"], "succeeded", result)
            self.assertFalse(fetch.call_args_list[0].kwargs["cache_response"])
            self.assertFalse(fetch.call_args_list[1].kwargs["follow_redirects"])
            self.manager.execute("ecnu_ops_patents", overrides={"replay_cache":True})
        box = self.root / "grant-inbox"
        box.mkdir()
        (box / "test.csv").write_text("专利权人,授权公告号\n华东师范大学, CN309324119S\n"
            "华东师范大学附属学校,CN111111111U\n华东师范大学；共同权利人,CN222222222U\n", encoding="utf8")
        self.assertEqual(self.manager.execute("ecnu_patent_pool")["status"], "succeeded")
        items = {r["number"]:r for r in map(json.loads,
            next(self.root.glob("pool/*/evidence.jsonl")).read_text("utf8").splitlines())}
        self.assertEqual(set(items), {"CN309324119S","CN222222222U"})
        self.assertEqual(len(items["CN309324119S"]["evidence"]), 2)
        with self.db.engine.connect() as conn:
            self.assertFalse(conn.execute(select(records["patents"])).first())

    def test_optional_failure(self):
        manager = Mock()
        manager.db.source.return_value = {"enabled":True}
        def run(key, *args, **kwargs):
            if "lens" in key:
                return {"status":"failed", "failed":1}
            return {"status":"succeeded"}
        manager.execute.side_effect = run
        with patch("cli.refresh_links", side_effect=lambda db: {"status":"idle"}):
            self.assertEqual(cli.run_all(manager, "all", {})["status"], "partial")
            manager.db.source.return_value = {"enabled":False}
            manager.execute.reset_mock()
            self.assertEqual(cli.run_all(manager, "research", {})["status"], "succeeded")
            self.assertEqual([call.args[0] for call in manager.execute.call_args_list],
                ["ecnu_openalex_papers", "ecnu_crossref", "ecnu_kjc_transfer", "ecnu_patent_pool"])

    def test_design_requires_matching_application(self):
        row = {"公告或公开号":"CN309324119S","源申请号":"CN202430662539.8F","标题":"Design"}
        html = """<dd itemprop=publicationNumber>CN309324119S</dd><dd itemprop=title>Design</dd>
        <dd itemprop=applicationNumber>CN202430662539.8F</dd><dd itemprop=inventor>A</dd>
        <dd itemprop=assigneeCurrent>East China Normal University</dd><dd itemprop=status>Active</dd>
        <dd itemprop=publicationDate>2025-06-06</dd><time itemprop=filingDate>2024-01-01</time>
        <dd itemprop=events>Application granted</dd><table><tr itemprop=legalEvents>
        <td>2025-06-06 GR01 Grant</td></tr></table>"""
        entry = verified_entry(row, html, "CN309324119S 华东师范大学", [])
        self.assertEqual(entry.values["专利类型"], "外观设计")
        with self.assertRaises(ValueError):
            verified_entry(row, html.replace("East China Normal University","Other"), "CN309324119S 华东师范大学", [])
