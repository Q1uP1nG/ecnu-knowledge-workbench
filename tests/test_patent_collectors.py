import unittest

from bs4 import BeautifulSoup

from app.collectors.lens_patents import LensPatentCollector
from app.collectors.notices import article_lines
from app.collectors.transfer import TransferCollector, notice_fields


class PatentCollectors(unittest.TestCase):
    def test_lens_completes_cn_application_number_and_keeps_full_publication(self):
        entry = LensPatentCollector.patent_entry({
            "lens_id": "001-121-212-306-198", "jurisdiction": "CN", "publication_type": "GRANTED_PATENT",
            "biblio": {
                "invention_title": "测试专利", "application_number": "202611232307",
                "application_reference": {"jurisdiction": "CN", "doc_number": "202611232307", "date": "2026-08-14"},
                "publication_reference": {
                    "jurisdiction": "CN", "doc_number": "122799983", "kind": "B", "date": "2026-10-30",
                },
            },
        })
        self.assertEqual({key: entry.values[key] for key in (
            "专利号", "申请号", "申请日", "公开/公告号", "公开/公告日", "授权年份",
        )}, {
            "专利号": "ZL202611232307.3", "申请号": "CN202611232307.3", "申请日": "2026-08-14",
            "公开/公告号": "CN122799983B", "公开/公告日": "2026-10-30", "授权年份": 2026,
        })
        self.assertEqual(entry.patent_documents, ({
            "jurisdiction": "CN", "doc_number": "122799983", "kind_code": "B", "full_number": "CN122799983B",
            "stage": "grant_announcement", "pub_date": "2026-10-30", "normalized_key": "patent:122799983",
        },))
        self.assertIn("patent:122799983", entry.aliases)
        self.assertIn("patent:202611232307.3", entry.aliases)
        self.assertIn("patent:202611232307", entry.aliases)
        self.assertTrue(entry.patent_application_number_derived)

    def test_lens_uses_a_source_check_digit_from_the_matching_application_reference(self):
        entry = LensPatentCollector.patent_entry({
            "jurisdiction": "CN", "biblio": {"invention_title": "测试专利", "application_number": "202611232307",
                "application_reference": {"doc_number": "CN202611232307.3", "date": "2026-08-14"}},
        })
        self.assertEqual(entry.values["专利号"], "202611232307")
        self.assertEqual(entry.values["申请号"], "CN202611232307.3")
        self.assertEqual(entry.values["申请日"], "2026-08-14")
        self.assertFalse(entry.patent_application_number_derived)

    def test_lens_completes_only_unambiguous_modern_cn_application_numbers(self):
        for country, raw, reference, date, expected in (
            ("CN", "202521918451", "", "", "CN202521918451.3"),
            ("CN", "202011100806", "", "", "CN202011100806.X"),
            ("CN", "CN202611232307.5", "", "", "CN202611232307.5"),
            ("CN", "202611232307", "202611232308", "", "202611232307"),
            ("US", "202611232307", "", "", "202611232307"),
            ("CN", "88101234", "", "", "88101234"),
            ("CN", "200310100001", "", "", "200310100001"),
            ("CN", "200310100001", "", "2003-10-01", "CN200310100001.5"),
            ("CN", "ZL202611232307", "", "", "ZL202611232307"),
        ):
            with self.subTest(country=country, raw=raw, reference=reference):
                entry = LensPatentCollector.patent_entry({
                    "jurisdiction": country, "biblio": {"invention_title": "测试专利",
                        "application_number": raw, "application_reference": {"doc_number": reference, "date": date}},
                })
                self.assertEqual(entry.values["申请号"], expected)

    def test_transfer_keeps_both_documents_and_original_zl_number(self):
        article = BeautifulSoup("""<article><table>
            <tr><th>专利名称</th><th>专利号</th><th>申请号</th><th>申请日期</th>
                <th>申请公布号</th><th>申请公布日</th><th>授权公告号</th><th>授权公告日</th></tr>
            <tr><td>测试专利</td><td>ZL202611232307.3</td><td>CN202611232307.3</td><td>2026 年 8 月 14 日</td>
                <td>CN 122799983 A</td><td>2026-09-30</td><td>CN 122799983 B</td><td>2026-10-30</td></tr>
            </table></article>""", "lxml").article
        items, _ = notice_fields(article, article_lines(article))
        item, = items
        number, fields, documents = TransferCollector.patent_identifiers(item)
        self.assertEqual(number, "ZL202611232307.3")
        self.assertEqual(fields, {"申请号": "CN202611232307.3", "申请日": "2026-08-14",
                                  "公开/公告号": "CN122799983B", "公开/公告日": "2026-10-30"})
        self.assertEqual({(doc["stage"], doc["full_number"], doc["pub_date"]) for doc in documents}, {
            ("application_publication", "CN122799983A", "2026-09-30"),
            ("grant_announcement", "CN122799983B", "2026-10-30"),
        })
