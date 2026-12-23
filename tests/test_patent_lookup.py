from unittest import TestCase

from scripts.patent_lookup import application_id, parse_publication
from scripts.patent_lookup_report import classify


class LookupTest(TestCase):
    def test_application_requires_consistent_digit(self):
        for raw in ("CN202310699603.4A", "CN 202310699603", "CNA2023106996034A"):
            self.assertEqual(application_id(raw), "CN202310699603.4")
        for raw in ("US202310699603.4A", "CN202310699603.5A", "CN116675222B"):
            self.assertFalse(application_id(raw))

    def test_publication_and_grant(self):
        html = """<dd itemprop="publicationNumber">CN116675222A</dd>
        <dd itemprop="directAssociations">CN116675222B (zh)</dd>
        <dd itemprop="applicationNumber">CN202310699603.4A</dd>
        <dd itemprop="assigneeOriginal">East China Normal University</dd>
        <span itemprop="status">Granted</span>"""
        doc = parse_publication(html, "CN116675222A")
        self.assertEqual(doc["grants"], ["CN116675222B"])
        self.assertFalse(doc["current"])
        self.assertIn("error", parse_publication(html, "CN116675222B"))
        self.assertEqual(classify(doc, None, set()), "状态待核")

    def test_current_owner_status_and_secondary_key(self):
        doc = dict(publication="CN116675222B", application="CN202310699603.4A", status="Active",
                   original=["East China Normal University"], current=["East China Normal University"])

        def lookup(kind, number):
            return ("blocked" if kind == "application" else "candidate"), []

        self.assertEqual(classify(doc, lookup, set()), "本地已拦截")
        self.assertEqual(classify(doc, lambda *_: ("candidate", []), set()), "待复核新增")
        self.assertEqual(classify(doc | {"current": []}, lookup, set()), "当前权属待核")
        self.assertEqual(classify(doc | {"current": ["Other"]}, lookup, set()), "当前权利人未匹配学校")
        self.assertEqual(classify(doc | {"status": "Expired - Fee Related"}, lookup, set()), "失效或撤回")
