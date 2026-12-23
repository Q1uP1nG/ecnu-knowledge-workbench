import unittest
from unittest.mock import patch

from scripts.patent_quality import audit, difference_kind, google, local, pages


class PatentQualityTests(unittest.TestCase):
    def setUp(self):
        self.v = {"成果编号": "P1", "专利名称": "一种装置", "申请号": "CN202010263257.1",
                  "专利号": "ZL202010263257.1", "公开/公告号": "CN111536868B",
                  "专利类型": "发明专利", "法律状态": "授权", "授权年份": 2020,
                  "申请日": "2020-04-07", "公开/公告日": "2020-12-22", "技术摘要": "摘要", "发明人": "王一"}
        self.record = ("P1", self.v, "patent:202010263257.1",
                       {"patent:202010263257.1", "patent:202010263257", "patent:111536868"})

    def test_numbers_dates_and_index(self):
        self.assertFalse(local(*self.record))
        for field, bad in [("专利号", "202010263257"), ("申请号", "CN202010263257.X"),
                           ("公开/公告号", "CN111536868A"), ("申请日", "2020-02-31"),
                           ("专利类型", "外观设计"), ("发明人", "王�")]:
            with self.subTest(field=field):
                self.assertTrue(local("P1", self.v | {field: bad}, *self.record[2:]))
        self.assertTrue(local(*self.record[:3], set()))

    def test_absent_and_partial_reference_are_not_passes(self):
        for refs in ([], [(("CN111536868B", "CN202010263257.1"), {"发明人": "王一"}, "test")]):
            row, changes = next(audit([self.record], refs, {}))
            self.assertEqual(row[4], "导出证据不足")
            self.assertFalse(changes)
        row, _ = next(audit([self.record] * 2, [], {}))
        self.assertIn("申请号重复", row[5])

    def test_page_requires_both_numbers(self):
        raw = b'<span itemprop="publicationNumber">CN111536868B</span>'
        with self.assertRaises(ValueError):
            google(raw, "CN111536868B", self.v["申请号"])
        self.assertEqual(difference_kind("发明人", "刘一清", "刘清"), "需核对原文")
        self.assertEqual(difference_kind("专利名称", "CO2", "CO"), "需核对原文")

    @patch("scripts.patent_quality.httpx.Client")
    def test_stop_on_limit(self, client):
        from pathlib import Path
        from tempfile import TemporaryDirectory
        get = client.return_value.__enter__.return_value.get
        get.return_value.status_code = 429
        with TemporaryDirectory() as temp:
            results = pages(Path(temp), ["CN111536868B", "CN111536869B"], 2, Path(temp))
        self.assertEqual(get.call_count, 1)
        self.assertEqual(results, {"CN111536868B": ("HTTP 429", None)})
