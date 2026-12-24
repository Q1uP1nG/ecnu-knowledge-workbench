import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from sqlalchemy import select

from app.collectors.policies import (cutoff, extract_fund_tags, extract_support_tags, policy_type,
                                    policy_validity, publisher, source_doc_name)
from app.collectors.policies import PolicyCollector
from app.attachments import Original
from app.db import Database, attachments, policy_keys, records
from app.store import Conflict, Entry, delete_record, list_records, upsert_entry


class PolicyQuality(unittest.TestCase):
    def test_eligibility_dates_are_not_application_deadlines(self):
        project = "申报项目须在2025年1月1日至12月31日期间实施。"
        vehicle = "旧车应当于2025年1月8日前登记在申请人名下（以最近一次登记在申请人名下的日期为准）。"
        submission = "中签消费者应当于2027年1月10日之前提交补贴申请。"
        self.assertEqual(cutoff([project], "2026-04-07"), "")
        self.assertEqual(cutoff([vehicle, submission], "2026-01-29"), "2027-01-10")
        self.assertEqual(cutoff(["申报截止时间：2026年2月9日"], "2026-03-17"), "2026-02-09")

    def test_supervision_percentage_is_not_a_subsidy(self):
        text = "按照不低于5%的比例对企业进行申请材料核验，对不符合条件的企业予以撤销编号。"
        self.assertEqual(extract_fund_tags([text]), "")

    def test_service_voucher_caps_and_thousands_separators_are_preserved(self):
        result = extract_fund_tags(["科技企业每年度最高可申领50,000元科技服务券。"])
        self.assertIn("50000元", result)
        self.assertNotIn("50，000", result)

    def test_evaluation_window_is_the_applicant_deadline(self):
        lines = ["2025年度，评价系统将于6月30日—9月30日开放，期间企业可填报信息。"
                 "10月31日前完成拟入库企业公示，12月31日前提交年度总结。"]
        self.assertEqual(cutoff(lines, "2025-06-27"), "2025-09-30")

    def test_briefing_registration_does_not_become_project_deadline(self):
        lines = ["请有意向申报单位于6月10日12:00前扫码完成参会报名，6月13日举办宣介会。"]
        self.assertEqual(cutoff(lines, "2025-06-09", "合作优秀项目奖评选通知"), "")

    def test_effective_extension_is_recognized(self):
        with patch("app.collectors.policies.local_date", return_value="2026-12-04"):
            self.assertEqual(policy_validity(["经评估，本办法继续施行，有效期延长至2027年6月30日。"],
                                             "2026-06-29", ""), "有效")

    def test_footer_mentions_do_not_create_support_objects(self):
        self.assertEqual(extract_support_tags(["申报事项如下。", "专家负责评审。",
                                               "科技园是高校共建的孵化器。"]), "")

    def test_explicit_object_section_preserves_multiple_conditions(self):
        lines = ["一、申报对象", "在本市注册的企业。", "（一）具备独立法人资格。", "（二）信用良好。",
                 "二、申报时间", "申报截止12月20日。"]
        result = extract_support_tags(lines)
        self.assertIn("法人资格", result)
        self.assertIn("信用良好", result)
        self.assertNotIn("12月20日", result)

    def test_inline_applicability_is_direct_evidence(self):
        text = "本办法适用于在普陀区依法设立的科技企业。"
        self.assertEqual(extract_support_tags([text]), text)

    def test_talent_and_qualification_take_precedence_over_generic_document_form(self):
        for title, expected in (("关于加强技能人才队伍建设的实施办法", "人才政策"),
                                ("普陀区人才安居保障实施办法", "人才政策"),
                                ("普陀区企业技术中心管理办法", "资质认定"),
                                ("关于申报市级企业技术中心的通知", "资质认定"),
                                ("上海市企业研发准备金制度工作指引", "扶持政策")):
            with self.subTest(title=title):
                self.assertEqual(policy_type(title), expected)

    def test_joint_signature_on_one_line_is_preserved(self):
        lines = ["关于进一步加强技能人才队伍建设的实施办法", "上海市普陀区人力资源和社会保障局 上海市普陀区财政局",
                 "2024年11月28日", "本办法由区人力资源和社会保障局负责解释。"]
        self.assertEqual(publisher(lines), "上海市普陀区人力资源和社会保障局、上海市普陀区财政局")

    def test_reprinted_location_does_not_guess_a_science_commission(self):
        self.assertEqual(publisher(["普陀区某政策原文只提供附件。"], "普陀区企业技术中心管理办法"), "")

    def test_signature_includes_health_agency_and_finance(self):
        self.assertEqual(publisher(["普陀区卫生健康委员会", "普陀区财政局", "2023年10月16日"]),
                         "普陀区卫生健康委员会、普陀区财政局")

    def test_parenthetical_agency_alias_does_not_break_joint_signature(self):
        lines = ["普陀区卫生健康委员会 普陀区人力资源和社会保障局", "（普陀区中医药发展办公室）",
                 "普陀区财政局", "2023年10月16日"]
        self.assertEqual(publisher(lines), "普陀区卫生健康委员会、普陀区人力资源和社会保障局、普陀区财政局")

    def test_joint_department_title_retains_abbreviated_agencies(self):
        title = "上海市经济信息化委市发展改革委市科委市地方金融管理局关于印发三年行动方案的通知"
        self.assertEqual(publisher([], title), "上海市经济和信息化委员会、上海市发展和改革委员会、"
                                               "上海市科学技术委员会、上海市地方金融管理局")

    def test_own_document_number_has_priority_over_cited_regulations(self):
        title = "科技型中小企业评价通知"
        self.assertEqual(source_doc_name([title, "沪科〔2025〕241号", "根据相关办法（国科发政〔2017〕115号）。"], title),
                         "沪科〔2025〕241号 " + title)

    def test_cited_document_number_is_not_our_document_number(self):
        title = "普陀区人才安居保障实施办法"
        self.assertEqual(source_doc_name(["根据《上海市人才安居工程实施意见》（沪建委〔2021〕46号）制定。"], title), title)
        self.assertEqual(source_doc_name(["根据《上海市人才安居工程实施意见》", "沪建委〔2021〕46号", "制定本办法。"], title), title)


class PolicyDeduplication(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.db = Database(Path(directory.name) / "policy-test.sqlite3")
        self.db.initialize()
        self.addCleanup(self.db.engine.dispose)
        self.collector = PolicyCollector(SimpleNamespace(db=self.db, options={},
                                         config=self.db.config["sources"]["shanghai_policies"]))

    def entry(self, url, body=None, title="科技创新项目申报通知"):
        if body is None:
            body = "<p>现就科技创新项目申报有关事项通知如下。符合相关条件的企业均可申报。</p>" * 8
        raw = (f'<meta charset="utf-8"><h1 class="title-info">{title}</h1>'
               f'<article class="wp_articlecontent">{body}</article>').encode()
        return next(self.collector.entries(url, raw, "2026-11-01"))

    def save(self, row):
        with self.db.write() as conn:
            return upsert_entry(conn, "shanghai_policies", row, return_id=True)

    def count(self):
        with self.db.engine.connect() as conn:
            return len(conn.execute(select(records["policies"])).all())

    def test_matching_official_files_require_consistent_terms(self):
        urls = ["https://www.shpt.gov.cn/a.doc", "https://www.shpt.gov.cn/b.doc"]
        values = {"政策名称": "创新项目申报", "政策摘要": "项目条件。" * 30, "发布部门": "上海市普陀区商务委员会",
                  "支持对象": "（一）上海企业", "政策发布时间": "2025-03-03", "申报截止时间": "2025-03-17"}
        first = "https://kjy.ecnu.edu.cn/a.htm"
        _, original = self.save(Entry("policies", first, values, first))
        with self.db.write() as conn:
            for url in urls:
                conn.execute(attachments.insert().values(kind="policies", record_id=original, identity=url,
                             source_url=url, filename="申请表.doc", role="policy_attachment", fetch_status="downloaded"))
        mirror = "https://www.shpt.gov.cn/b.htm"
        files = tuple(Original("policy_attachment", url) for url in urls)
        same = values | {"发布部门": "普陀区商务委员会", "支持对象": "(一)上海企业", "政策发布时间": "2025-03-04"}
        # cloud_entries marks even the initial official-page import as a document update.
        _, matched = self.save(Entry("policies", mirror, same, mirror, attachments=files,
                                     policy_document_update=True, aliases=(mirror, "policy-cloud:fixture")))
        self.assertEqual(matched, original)
        self.save(Entry("policies", first, values, first, attachments=files))
        self.assertEqual(list_records(self.db, "policies")["items"][0]["source_url"], mirror)
        other = "https://kjy.ecnu.edu.cn/c.htm"
        _, separate = self.save(Entry("policies", other, values | {"支持对象": "仅限高校"}, other, attachments=files))
        self.assertNotEqual(separate, original)
        listing = list_records(self.db, "policies", limit=1)
        self.assertEqual(listing["total"], 2)
        self.assertIn(f"#{original}", listing["items"][0]["values"]["政策核对提示"])

    def test_identical_cross_site_document_updates_one_record(self):
        first = self.entry("https://kjy.ecnu.edu.cn/first/page.htm")
        second = self.entry("https://www.shpt.gov.cn/second.html")
        _, first_id = self.save(first)
        _, second_id = self.save(second)
        self.assertEqual(first_id, second_id)
        self.assertEqual(self.count(), 1)

    def test_same_title_with_different_terms_is_kept_separate(self):
        for amount in ("1.5", "15"):
            self.save(self.entry(f"https://www.shpt.gov.cn/version-{amount}.html",
                                 "<p>企业申报项目的有关事项及要求如下。</p>" * 8
                                 + f"<p>给予最高{amount}万元补助。</p>"))
        self.assertEqual(self.count(), 2)

    def test_own_document_number_connects_reposts_without_using_cited_number(self):
        for index in (1, 2):
            self.save(self.entry(f"https://www.shpt.gov.cn/number-{index}.html",
                                 f"<p>沪科〔2026〕12号</p><p>第{index}个来源对同一文件的介绍。</p>"))
        self.assertEqual(self.count(), 1)
        for index in (3, 4):
            self.save(self.entry(f"https://www.shpt.gov.cn/number-{index}.html",
                                 f"<p>根据办法（沪科〔2026〕12号），第{index}个不同申报事项通知如下。</p>"))
        self.assertEqual(self.count(), 3)

    def test_same_official_article_in_two_channels_is_not_duplicated(self):
        self.save(self.entry("https://www.shpt.gov.cn/zhengwu/channel-a/2026/244/205993.html", "<p>申报事项如下。</p>"))
        self.save(self.entry("https://www.shpt.gov.cn/zhengwu/channel-b/2026/244/205993.html", "<p>申报事项有补充。</p>"))
        self.assertEqual(self.count(), 1)

    def test_cloud_fragment_identifies_distinct_documents(self):
        for code in ("one", "two"):
            self.save(self.entry(f"https://shpolicy.ssme.sh.gov.cn/knowledge/#/home?code={code}",
                                 "<p>申报事项如下。</p>"))
        self.assertEqual(self.count(), 2)

    def test_manual_values_survive_cross_source_refresh(self):
        _, record_id = self.save(self.entry("https://kjy.ecnu.edu.cn/first/page.htm"))
        with self.db.write() as conn:
            row = conn.execute(select(records["policies"])).mappings().one()
            conn.execute(records["policies"].update().where(records["policies"].c.id == record_id).values(
                         values=row["values"] | {"资助金额/力度": "人工确认20万元"}, locked_fields=["资助金额/力度"]))
        self.save(self.entry("https://www.shpt.gov.cn/second.html"))
        with self.db.engine.connect() as conn:
            row = conn.execute(select(records["policies"])).mappings().one()
            self.assertEqual(row["values"]["资助金额/力度"], "人工确认20万元")

    def test_delete_blocks_all_aliases_and_cleans_index(self):
        row = self.entry("https://kjy.ecnu.edu.cn/first/page.htm")
        _, record_id = self.save(row)
        delete_record(self.db, "policies", record_id, None)
        self.assertEqual(self.save(self.entry("https://www.shpt.gov.cn/second.html"))[0], "skipped")
        with self.db.engine.connect() as conn:
            self.assertEqual(conn.execute(select(policy_keys)).all(), [])

    def test_existing_duplicate_records_are_reported_without_automatic_merge(self):
        first = self.entry("https://kjy.ecnu.edu.cn/first/page.htm")
        second = self.entry("https://www.shpt.gov.cn/second.html")
        self.save(first)
        self.save(Entry("policies", second.key, second.values, second.url))
        with self.assertRaises(Conflict):
            self.save(second)
        self.assertEqual(self.count(), 2)

    def test_pdf_only_page_is_marked_for_content_review(self):
        row = self.entry("https://kjc.ecnu.edu.cn/file/page.htm", '<a href="/rules.pdf">管理办法.pdf</a>')
        self.assertEqual(row.values["状态"], "待补全文")
        self.assertFalse(row.values["发布部门"])
        self.assertIn("附件", row.values["政策摘要"])
