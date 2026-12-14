import gzip
import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch

from sqlalchemy import select

from app.collectors.policies import PolicyCollector, cutoff, extract_fund_tags, ocr_application_window
from app.db import Database, digest, now, records, snapshots
from app.policy_ocr import OCRResult
from app.store import Entry, record_view, upsert_entry


class PolicyExtraction(unittest.TestCase):
    def setUp(self):
        self.ctx = SimpleNamespace(
            db=SimpleNamespace(config={"http": {}}), options={}, source_id="shanghai_policies",
            config={"selectors": {"title": "h1", "article": "article, .wp_articlecontent", "published": ".date",
                                  "attachment": "a[href]"}}, log=Mock(), count=Mock())
        self.collector = PolicyCollector(self.ctx)

    def entries(self, title, body, today="2026-12-04", published="2026-11-01"):
        raw = (f'<meta charset="utf-8"><h1>{title}</h1><span class="date">{published}</span>'
               f'<article>{body}</article>').encode()
        with patch("app.collectors.policies.local_date", return_value=today):
            return list(self.collector.entries("https://kjy.ecnu.edu.cn/test/page.htm", raw, ""))

    def test_contest_poster_keeps_group_and_participant_conditions(self):
        body = ("<p>（1）国有企业创新组：指国有企业创新团队。</p><p>（2）初创组：登记注册时间不超过2年。</p>"
                "<p>（3）成长组：登记注册时间在2至5年之间。</p><p>（三）参赛人员条件</p>"
                "<p>1.年龄在40周岁（含）以下的中国公民。</p><p>2.项目团队总人数不多于5人。</p>"
                "<p>（四）参赛项目条件</p><p>参赛项目须在报名时间内登录网站。</p>")
        entry, = self.entries("第十三届中国青年创青春大赛通知", body)
        self.assertIn("40周岁", entry.values["支持对象"] or "")
        self.assertNotIn("登录网站", entry.values["支持对象"])
        for group in ("国有企业创新组", "初创组", "成长组"):
            self.assertIn(group, entry.values["政策摘要"])

    def test_innovation_project_is_not_a_contest(self):
        for title in ("关于延长《上海市颠覆性技术创新项目管理暂行办法》有效期的通知",
                      "关于组织申报国家重点研发计划颠覆性技术创新重点专项2026年度项目的通知"):
            entry, = self.entries(title, "<p>本市科技企业请按要求办理。</p>")
            self.assertEqual(entry.values["政策类型"], "扶持政策")

    def test_approximate_registration_period_excludes_finals(self):
        period = "2026年3月下旬至6月中旬"
        body = (f"<p>（二）参赛报名阶段</p><p>时间：{period}。</p>"
                "<p>（三）决赛阶段</p><p>时间：2026年8月下旬。</p>")
        entry, = self.entries("第四届科技创新大赛上海赛区工作方案", body, published="2026-06-02")
        view = record_view("policies", {"values": entry.values})["values"]
        self.assertFalse(view.get("申报截止时间"))
        self.assertIn(period, view["待确认原因"])
        self.assertNotIn("8月", view["待确认原因"])

    def test_parallel_tracks_show_both_windows_and_last_closing_day(self):
        body = ("<p>1. 科技创新专项：报名截止时间延长至2026年9月14日；</p>"
                "<p>2. 消费创新专项：报名截止时间延长至2026年10月8日。</p>"
                "<p>中国青年创青春大赛组委会</p><p>2026年8月28日</p>")
        entry, = self.entries("第十三届中国青年创青春大赛延长报名时间公告", body, "2026-09-20", "2026-08-28")
        self.assertEqual(entry.values["申报截止时间"], "2026-10-08")
        self.assertEqual(entry.values["政策有效性"], "有效")
        self.assertEqual(entry.values["发布部门"], "中国青年创青春大赛组委会")
        for track in ("科技创新专项", "消费创新专项"):
            self.assertIn(track, entry.values["政策摘要"])
            self.assertIn(track, entry.policy_evidence["申报截止时间"]["原句"])
        self.assertEqual(cutoff(["网上报名截止时间为2026年9月14日。", "纸质报名截止时间为2026年10月8日。"],
                                "2026-08-28"), "2026-09-14")

    def test_parallel_tracks_in_one_paragraph(self):
        body = "<p>1. 科技创新专项：报名截止时间延长至2026年9月14日； 2. 消费创新专项：报名截止时间延长至2026年10月8日。</p>"
        entry, = self.entries("创青春大赛延长报名时间公告", body, "2026-09-20", "2026-08-28")
        self.assertEqual(entry.values["申报截止时间"], "2026-10-08")
        self.assertEqual(entry.values["政策有效性"], "有效")
        for track in ("科技创新专项", "消费创新专项"):
            self.assertEqual(entry.values["政策摘要"].count(track), 1)
            self.assertIn(track, entry.policy_evidence["申报截止时间"]["原句"])

    def test_deadline_evidence_keeps_title_context_and_split_date(self):
        for body, expected in (
            ("<p>项目网上填报起始时间为2026年11月11日，截止时间（含申报单位网上审核提交）为2026年11月30日。</p>", "网上填报"),
            ("<p>截止时间</p><p>2026年11月30日</p>", "截止时间\n2026年11月30日"),
            ("<p>在线填报时间为即日起至2026年11月30日。</p>", "在线填报"),
        ):
            entry, = self.entries("关于发布创新项目申报指南的通知", body)
            self.assertEqual(entry.values["申报截止时间"], "2026-11-30")
            self.assertIn(expected, entry.policy_evidence["申报截止时间"]["原句"])

    def test_contest_summary_does_not_repeat_awards_under_requirements(self):
        intro = "参赛企业应当在本市依法登记注册，并具备独立法人资格和良好的信用记录。"
        body = ("<p>参赛条件</p><p>" + intro + "</p><p>奖励措施</p><p>一等奖给予5万元奖金。</p>"
                "<p>二等奖给予3万元奖金。</p><p>另提供为期一年的创业指导和融资对接。</p>")
        entry, = self.entries("创新创业大赛报名通知", body)
        summary = entry.values["政策摘要"]
        for fragment in (intro, "一等奖给予5万元奖金", "二等奖给予3万元奖金", "融资对接", "赛事奖励与扶持"):
            self.assertEqual(summary.count(fragment), 1, summary)
        self.assertEqual(extract_fund_tags(["奖励内容：奖金10000元", "奖金10000元", "企业组奖金10000元"]),
                         "奖励内容：奖金10000元；企业组奖金10000元")

    def test_unknown_dates_do_not_mean_valid_or_invent_year_end(self):
        for title in ("2025年度项目申报通知", "创业扶持政策"):
            with self.subTest(title=title):
                row, = self.entries(title, "<p>具体申报日期及支持措施另行通知。</p>")
                self.assertFalse(row.values["申报截止时间"])
                self.assertIsNone(row.values["政策有效性"])

    def test_standalone_application_periods_and_submission_windows(self):
        for lines, expected in (
            (["三、申请时间", "即日起至2025年2月28日", "四、申请流程"], "2025-02-28"),
            (["资料提交时间：2026年10月9日至10月24日。", "面试答辩时间：2025年10月27日至10月30日。"], "2026-10-24"),
            (["1.单位注册（即日起至2026年7月20日）", "2.个人填写、单位审核推荐（2026年7月11日—7月31日）"], "2026-07-31"),
            (["线上申报受理时限为本指南发布日至2026年9月30日，逾期不予受理。", "受理时间与地址：2026年10月8日至2026年10月10日。"], "2026-09-30"),
            (["（二）网上申报时间", "8月25日10:00- 9月8日16:00；"], "2025-09-08"),
            (["申报时间", "以报名系统为准。"], ""),
            (["报名时间", "2026年5月中旬"], ""),
            (["本届大赛报名截止日之间", "2020年12月31日（含）之间"], ""),
        ):
            with self.subTest(lines=lines):
                self.assertEqual(cutoff(lines, "2025-01-03", "项目申报通知"), expected)

    def test_split_contest_headline_can_supply_the_deadline(self):
        row, = self.entries("静安 | 即日起至5月31日第六届创新创业大赛静安赛区选拔赛开始报名啦",
                            "<p>即日起至5月31日</p><p>第六届创新创业大赛</p><p>静安赛区选拔赛</p><p>开始报名啦</p>",
                            published="2026-04-14")
        self.assertEqual(row.values["申报截止时间"], "2026-05-31")

    def test_explicit_year_round_project_collection(self):
        self.assertEqual(cutoff(["本项目常年开展多渠道项目征集。"], "2026-11-11", "项目申报通知"), "长期")

    def test_early_submission_deadline_is_preserved_in_republished_call_for_topics(self):
        lines = ["如何参与出题？", "即日起至2026年2月9日，填写《榜单选题申报表》并发送至组委会。",
                 "揭榜：4月底前，揭榜团队向组委会提交报名申请。"]
        self.assertEqual(cutoff(lines, "2026-03-17", "榜题征集正式开启"), "2026-02-09")

    def test_ocr_windows_require_credible_date_and_schedule_context(self):
        lines = ("赛程安排", "项目征集", "书面评审", "即日起至5月31日", "6月上旬", "杂字",
                 "本届大赛报名截止日之间", "2020年12月31日（含）之间")
        scores = (0.99, 0.99, 0.99, 0.99, 0.99, 0.31, 0.99, 0.99)
        for confidence, expected in ((0.99, "2026-05-31"), (0.62, "")):
            modified = (*scores[:3], confidence, *scores[4:])
            result = OCRResult(lines, 0.98, 0.31, modified)
            self.assertEqual(ocr_application_window([("海报", result)], "2026-04-14", 0.8), ("", expected))

    def test_application_start_has_explicit_evidence_and_matches_the_cutoff(self):
        cases = (
            ("<p>（二）网上申报时间2026年12月1日9:00-2026年12月21日24:00。</p>", "2026-12-01", "2026-12-21"),
            ("<p>网上申报时间：</p><p>2026年12月4日至2027年1月25日。</p>", "2026-12-04", "2027-01-25"),
            ("<p>项目填报时间为2026年1月28日9:00，截止时间（含申报单位网上审核提交）为2026年12月31日16:30。</p>",
             "2026-01-28", "2026-12-31"),
            ("<p>网上申报开始时间：2026年12月4日。</p><p>常年受理。</p>", "2026-12-04", "长期"),
            ("<p>网上申报开放时间：2026年12月4日。</p>", "2026-12-04", ""),
            ("<p>各申报单位应于2026年10月10日-10月15日，将纸质材料按要求递送至投促分中心统一受理。</p>",
             "2026-10-10", "2026-10-15"),
            ("<p>申报单位纸质材料须在10月30日17点前送至各区主管部门。各区主管部门请于11月5日17点前完成线上审核流程。</p>",
             "", "2026-10-30"),
            ("<p>认定奖励申请汇总表Excel版请于12月3日下午17:30之前发送至受理邮箱。</p>", "", "2026-12-03"),
            ("<p>申报截止时间：12月21日。</p><p>会议报名时间：12月5日至12月21日。</p>", "", "2026-12-21"),
            ("<p>申报截止时间：12月21日。</p><p>推荐单位须在网上申报时间12月5日至12月21日完成转报。</p>",
             "", "2026-12-21"),
            ("<p>网上申报时间：12月5日至12月21日。</p><p>申报材料截止时间：12月18日。</p>", "", "2026-12-18"),
        )
        for body, start, end in cases:
            with self.subTest(body=body):
                row, = self.entries("2026年度项目申报通知", body)
                self.assertEqual(row.values["申报开始时间"] or "", start)
                self.assertEqual(row.values["申报截止时间"], end)

    def test_challenge_registration_window_does_not_use_later_review_dates(self):
        body = ("<p>组委会 发表于 2026.04.27 | 点击数123838</p><p>新闻标签：</p>"
                "<p>面向高校学生和青年科技工作者征集符合榜单方向的创新项目。</p>"
                "<p>时间安排</p><p>揭榜报名：5月30日—6月30日</p>"
                "<p>榜题初审：9月1日—10月30日</p><p>终审擂台赛：11月1日—12月20日</p>")
        row, = self.entries("2026年度挑战杯揭榜挂帅擂台赛", body, today="2026-12-11", published="2026-04-27")
        self.assertEqual(row.values["申报开始时间"], "2026-05-30")
        self.assertEqual(row.values["申报截止时间"], "2026-06-30")
        self.assertEqual(row.values["政策有效性"], "结束")
        self.assertNotIn("点击数", row.values["政策摘要"])

    def test_parenthesized_contest_submission_window_excludes_review_and_mail_deadlines(self):
        title = "关于开展第十七届挑战杯全国大学生课外学术科技作品竞赛作品申报工作的函"
        body = (f"<p>{title}</p><p>各省、自治区、直辖市团委学校部：</p>"
                "<p>本届赛事以网上申报为主，现就主体赛参赛作品申报有关事宜说明如下。</p>"
                "<p>2. 作品申报（5月24日8:00至5月31日17：00）</p>"
                "<p>3. 学校审核（6月1日8:00至6月4日17：00）</p>"
                "<p>4. 省级审核（6月5日8:00至6月8日17：00）</p>"
                "<p>各省级组委会须于2021年6月30日前将作品寄送至全国组委会秘书处。</p>")
        row, = self.entries(title, body, published="2021-05-24")
        self.assertEqual(row.values["申报开始时间"], "2021-05-24")
        self.assertEqual(row.values["申报截止时间"], "2021-05-31")
        self.assertEqual(row.values["政策有效性"], "结束")
        self.assertIn("网上申报为主", row.values["政策摘要"])

    def test_submission_deadline_recognizes_weekdays_and_sending_materials(self):
        for text, end in (
            ("请各单位于2024年4月3日中午16:00之前将有关申报材料电子版发至上海科学技术交流中心。", "2024-04-03"),
            ("请各单位于2024年3月1日（周五）下午17:00之前将书面申报材料发至国际合作交流处。", "2024-03-01"),
            ("请于2024年5月24日（星期五）前，将申请材料报送至区人才工作局。", "2024-05-24"),
        ):
            with self.subTest(text=text):
                row, = self.entries("关于组织项目申报的通知", f"<p>{text}</p>", published="2024-01-01")
                self.assertEqual(row.values["申报截止时间"], end)

    def test_submission_interval_before_the_separate_forwarding_clause(self):
        body = ('<p>各申报企业于2026年9月10日—9月24日间将申报材料递交至所在地区投促中心，'
                '各投促中心于2026年9月28日—9月30日将材料转报区商务委。</p>')
        row, = self.entries("关于开展2026年度数智健康产业政策申报的通知", body, published="2026-09-10")
        self.assertEqual(row.values["申报开始时间"], "2026-09-10")
        self.assertEqual(row.values["申报截止时间"], "2026-09-24")

    def test_registration_time_heading_provides_context_for_a_short_submission_line(self):
        body = "<p>三、申报时间</p><p>请于2024年7月30日下午17:30之前提交</p>"
        row, = self.entries("关于组织上海市创新型企业总部申报的通知", body, published="2024-07-17")
        self.assertEqual(row.values["申报截止时间"], "2024-07-30")


    def test_condition_standards_heading_preserves_every_eligibility_clause(self):
        body = ("<p>一、条件标准</p><p>（一）应在上海市登记注册、具有独立法人资格；</p>"
                "<p>（二）符合《中小企业划型标准规定》；</p>"
                "<p>（三）企业未被列入经营异常名录或严重失信主体名单；</p>"
                "<p>（四）满足所申报类型的企业评价认定标准。</p>"
                "<p>二、组织实施</p><p>请登录申报系统提交材料。</p>")
        row, = self.entries("普陀区创新型中小企业申报推荐工作的通知", body)
        details = row.values["政策摘要"].split("申报条件指标要求：\n", 1)[1]
        for term in ("独立法人资格", "中小企业划型标准", "严重失信主体名单", "企业评价认定标准"):
            self.assertIn(term, details)
        self.assertIn("独立法人资格", row.values["支持对象"])
        self.assertNotIn("提交材料", details)

    def test_contest_summary_includes_all_tracks_conditions_and_non_cash_awards(self):
        body = ("<h2>一、赛制安排</h2><p>企业组可选择人工智能赛道。</p><p>创业组可选择数字经济赛道。</p>"
                "<h2>二、参赛条件及要求</h2><p>企业须在本市登记满12个月。</p><p>同一项目只能参赛一次。</p>"
                "<h2>三、奖励与支持</h2><p>一等奖给予20万元奖励。</p><p>优先获得展位和投融资对接。</p>"
                "<h2>四、联系方式</h2><p>其他信息请咨询组委会。</p>")
        row, = self.entries("关于举办创客上海创新创业大赛的通知", body)
        summary = row.values["政策摘要"]
        for fragment in ("赛道与组别", "数字经济赛道", "申报条件指标要求", "只能参赛一次",
                         "赛事奖励与扶持", "20万元", "优先获得展位和投融资对接"):
            self.assertIn(fragment, summary)
        self.assertNotIn("请咨询组委会", summary)
        self.assertIn("20万元", row.values["资助金额/力度"])

    def test_contest_cutoff_excludes_later_organizer_qualification_check(self):
        body = ("<p>参加区域赛的团队或企业可于2026年5月31日前登录大赛官网统一注册报名，选择参赛组别。"
                "各区主办单位对报名材料进行形式审查，对符合参赛条件的团队确认参赛资格，"
                "参赛资格确认截止日期为2026年6月15日。</p>")
        row, = self.entries("2026创·在上海国际创新创业大赛征集通知", body, published="2026-03-24")
        self.assertEqual(row.values["申报截止时间"], "2026-05-31")

    def test_contest_cutoff_ignores_a_different_event_and_keeps_explicit_awards(self):
        body = ('<h2>征集范围</h2><p>具有较成熟创业方案的女性个人或团队。</p>'
                '<h2>赛事预告</h2><p>征集截止时间：2026年12月20日</p>'
                '<p>直通上海“海聚英才”全球创新创业大赛普陀选拔赛（2026年12月10日前提交报名表）。</p>'
                '<p>注：意向参与“海聚英才”选拔赛，请于2026年12月10日前提交报名表。</p>'
                '<h2>大赛奖项</h2><p>一等奖奖金20000元。</p>')
        row, = self.entries("普陀区第十一届女性创新创业大赛开启，欢迎来赛！", body)
        self.assertEqual(row.values["申报截止时间"], "2026-12-20")
        self.assertIn("女性个人或团队", row.values["政策摘要"])
        self.assertIn("赛事奖励与扶持", row.values["政策摘要"])

    def test_run_in_contest_headings_preserve_pdf_details(self):
        body = ("<p>（一）参赛对象及条件面向高教主赛道的优秀项目。</p>"
                "<p>1．团队负责人为符合要求的女大学生。</p>"
                "<p>（二）奖项设置大赛设十佳女大学生优秀项目。</p>"
                "<p>五、大赛扶持措施参赛和获奖项目可获得创业指导。</p>")
        row, = self.entries("关于开展上海市女大学生创新创业大赛的通知", body)
        summary = row.values["政策摘要"]
        for fragment in ("赛道与组别", "高教主赛道", "申报条件指标要求", "团队负责人", "赛事奖励与扶持", "十佳", "创业指导"):
            self.assertIn(fragment, summary)

    def test_deadline_before_online_or_material_submission(self):
        for text, expected in (
            ("请各申报单位按科技部通知要求，于3月9日前通过项目管理系统进行申报，经预审后由我委组织推荐上报。", "2026-03-09"),
            ("各申报单位于11月20日前通过申报平台在线填写申报书并提交相关证明材料。", "2026-11-20"),
            ("各区企业请于9月24日前通过本市在线平台提交申报材料。", "2026-09-24"),
            ("各申报单位请于2026年9月24日16:30前，将申报材料电子档打包后，通过平台进行线上申报。", "2026-09-24"),
            ("请填写附件《创新成果推荐目录征集表》，并于9月16日前将电子版发送至指定邮箱。", "2026-09-16"),
            ("即日起至2026年12月9日，请填写项目申报表并提交至组委会。", "2026-12-09"),
        ):
            with self.subTest(text=text):
                self.assertEqual(cutoff([text], "2026-01-21", "项目申报通知"), expected)

    def test_submission_deadline_rule_ignores_later_review_and_other_events(self):
        for text in (
            "推荐单位应于12月11日前汇总申报材料并上报。",
            "各申报单位于6月10日12:00前扫码完成参会报名。",
            "请申报单位于12月1日前完成验收并提交相关证明材料。",
            "即日起至2026年2月9日，请填写项目申报表并提交至组委会。",
            "各区知识产权局应于2026年10月12日前统一向市知识产权局提交推荐名单和申报材料。",
            "请相关单位于2026年9月24日前将相关证明材料书面报送市发展改革委。",
        ):
            with self.subTest(text=text):
                self.assertEqual(cutoff([text], "2026-03-17", "项目申报通知"), "")

    def test_selection_results_are_distinct_from_application_and_program_launch(self):
        title = "关于确定2026年国家和本市专家服务基层项目的通知"
        self.assertFalse(self.entries(title, "<p>经专家评议，确定本市15个服务团列入市级专家服务团。</p>"
                                          "<p>本市对市级服务团给予10万元经费支持。</p>"))
        self.assertTrue(self.entries("关于组织申报2026年专家服务基层项目的通知",
                                     "<p>申报时间为2026年2月6日截止。</p>"))
        self.assertTrue(self.entries("关于公布2026年创新创业资助项目的通知",
                                     "<p>现向本市科技企业征集项目，申报截止时间为2026年12月20日。</p>"))

    def test_base_designation_is_not_a_new_call_for_applications(self):
        title = "关于设立第七批上海市专业技术人员继续教育基地的通知"
        body = "<p>经专家评议，决定在相关单位设立第七批上海市专业技术人员继续教育基地。</p>"
        self.assertFalse(self.entries(title, body))
        self.assertTrue(self.entries(title, body + "<p>现开展下一批基地申报，申报截止时间为2026年12月21日。</p>"))

    def test_contest_prize_pool_is_described_separately_from_individual_awards(self):
        entry, = self.entries("全国颠覆性技术创新大赛报名通知",
                              "<p>机器人锦标赛决赛奖金总额100万元。一等奖1名，奖金30万元；二等奖2名，奖金20万元/名。</p>")
        self.assertIn("奖金总额100万元", entry.values["政策摘要"])
        self.assertEqual(entry.values["资助金额/力度"], "一等奖1名，奖金30万元；二等奖2名，奖金20万元/名")
        self.assertNotIn("100万元", entry.policy_evidence["资助金额/力度"]["原句"])
        self.assertFalse(extract_fund_tags(["汽车锦标赛设置奖金池总额100万元，落地项目另获得等额奖金。"]))
        self.assertIn("40万元", extract_fund_tags(["每家企业每年奖励总额为40万元。"]))

    def test_funding_omits_historical_totals_and_prize_pool(self):
        lines = [
            "大赛至今已举办四届，为获奖团队兑现科研奖励经费超过3000万元。",
            "历届大赛累计兑现科研奖励经费超过1000万元。",
            "今年擂主团队可获得不低于10万元的奖金，总奖金池超过3000万元！各发榜单位还提供就业直通。",
            "往届累计兑现资助资金超过2000万元，本届为每支优胜队伍提供5万元奖励。",
            "每家人力资源服务机构每年获得奖励资金总额不超过100万元人民币。",
        ]
        result = extract_fund_tags(lines)
        self.assertIn("不低于10万元", result)
        self.assertIn("不超过100万元", result)
        self.assertIn("5万元奖励", result)
        self.assertNotIn("3000万元", result)
        self.assertNotIn("1000万元", result)
        self.assertNotIn("2000万元", result)

    def test_summary_includes_all_eligibility_sections_even_with_a_separate_audience(self):
        row, = self.entries("上海市企业技术中心申报通知", """
            <h2>一、支持对象</h2><p>在本市依法开展生产经营活动的科技企业。</p>
            <h2>二、申报企业应具备的条件</h2>
            <p>（一）基本条件</p><p>1.企业注册满三年，且信用良好。</p>
            <p>（二）指标要求</p><p>1.研发费用不低于1000万元且占主营收入的3%以上。</p>
            <p>2.研发人员不少于60人，知识产权不少于6件。</p>
            <h2>三、申报流程</h2><p>申报企业须按评价方法自评得分达到60分及以上。</p>
            <p>申报材料上传不得超过5MB。</p>""")
        summary = row.values["政策摘要"]
        self.assertIn("申报条件指标要求", summary)
        for threshold in ("注册满三年", "1000万元", "3%以上", "60人", "6件", "60分"):
            self.assertIn(threshold, summary)
        self.assertNotIn("5MB", summary)
        self.assertNotIn("1000万元", row.values["资助金额/力度"])

    def test_summary_keeps_a_reference_to_unavailable_requirements(self):
        row, = self.entries("普陀区企业技术中心申报通知",
                            "<p>请符合申报条件和指标要求（详见附件1）的企业按要求提交申报材料。</p>")
        self.assertIn("申报条件指标要求：\n原文注明详见附件1。", row.values["政策摘要"])

    def test_application_deadline_is_independent_of_project_completion_and_effective_end(self):
        lines = ["项目申报时间：2025年8月11日-2025年9月11日（16:30系统关闭）。",
                 "项目应于2026年12月31日前完成建设且提交验收申请。",
                 "本办法有效期至2027年12月31日。"]
        for ordered in (lines, list(reversed(lines))):
            with self.subTest(lines=ordered):
                self.assertEqual(cutoff(ordered, "2025-08-11"), "2025-09-11")

    def test_application_deadline_excludes_review_and_reporting_dates(self):
        lines = ["申请人须于2026年12月10日前提交申报材料。", "12月20日前完成名单公示。",
                 "各投促中心请于2026年12月25日前将材料转报区科委。"]
        self.assertEqual(cutoff(lines, "2026-11-01"), "2026-12-10")

    def test_complete_by_and_unqualified_deadline_in_application_notice(self):
        for text in ("请于2026年12月10日前完成网上申报。", "截止时间：2026年12月10日。"):
            with self.subTest(text=text):
                self.assertEqual(cutoff([text], "2026-11-01", "企业扶持申报通知"), "2026-12-10")

    def test_required_online_and_paper_deadlines_use_the_first_cutoff(self):
        self.assertEqual(cutoff(["网上申报截止时间：2026年12月10日。",
                                 "纸质申报材料受理截止时间：2026年12月12日。"], "2026-11-01"),
                         "2026-12-10")

    def test_review_date_in_same_sentence_does_not_hide_application_deadline(self):
        self.assertEqual(cutoff(["申报截止时间为2026年12月10日，项目审核截止时间为2026年12月20日。"],
                                "2026-11-01"), "2026-12-10")

    def test_explicit_batch_deadline_takes_precedence_over_long_term_acceptance(self):
        self.assertEqual(cutoff(["项目常年受理。", "本批申报截止时间为2026年12月10日。"],
                                "2026-11-01"), "2026-12-10")

    def test_month_end_and_cross_year_dates(self):
        for text, published, expected in (
                ("项目征集时间为2024年12月-2025年3月底。", "2025-03-17", "2025-03-31"),
                ("报名截止至2024年2月底。", "2024-01-01", "2024-02-29"),
                ("申报时间：2026年12月20日至1月10日。", "2026-12-01", "2027-01-10"),
                ("申报单位于2026年12月20日至1月10日前提交申报材料。", "2026-12-01", "2027-01-10")):
            with self.subTest(text=text):
                self.assertEqual(cutoff([text], published), expected)

    def test_invalid_or_yearless_dates_without_publication_are_unknown(self):
        for text in ("报名截止时间为2026年2月30日。", "申报截止时间为12月10日。"):
            with self.subTest(text=text):
                self.assertFalse(cutoff([text], ""))

    def test_deadline_heading_and_split_inline_text_are_kept_together(self):
        row, = self.entries("项目申报通知", "<p>网上申报时间：</p>"
                            "<p><span>2026</span><b>年12月</b><span>1日</span>至"
                            "<b>2026年12月</b><span>10</span>日</p>")
        self.assertEqual(row.values["申报截止时间"], "2026-12-10")

    def test_table_deadline_is_read_with_its_column_header(self):
        row, = self.entries("项目申报通知", "<p>项目申报安排如下：</p><table>"
                            "<tr><th>专项名称</th><th>网上申报时间</th><th>执行期限</th></tr>"
                            "<tr><td>智慧水网</td><td>11月30日至12月29日</td>"
                            "<td>2027年1月1日至2028年12月31日</td></tr></table>")
        self.assertEqual(row.values["申报截止时间"], "2026-12-29")

    def test_policy_effective_dates_do_not_fill_application_deadline(self):
        body = "<p>本办法自2026年12月23日起施行，有效期至2031年12月22日。</p>"
        for today, expected in (("2026-12-04", None), ("2026-12-23", "有效"),
                                ("2031-12-22", "有效"), ("2031-12-23", "结束")):
            with self.subTest(today=today):
                row, = self.entries("关于印发平台建设管理办法的通知", body, today=today)
                self.assertFalse(row.values["申报截止时间"])
                self.assertEqual(row.values["政策有效性"], expected)

    def test_extension_notice_supersedes_its_attached_original_and_cites_the_extension(self):
        title = "关于延长《上海市科技计划项目管理办法》有效期的通知"
        extension = "经评估，《上海市科技计划项目管理办法》（沪科规〔2024〕4号）继续施行，有效期延长至2028年6月30日。"
        old = "第二十五条 本办法自2024年7月1日起施行，有效期至2026年6月30日。"
        for today, expected in (("2026-12-14", "有效"), ("2028-06-30", "有效"), ("2028-07-01", "结束")):
            for lines in ((extension,), (extension, old), (old, extension)):
                with self.subTest(today=today, lines=lines):
                    entry, = self.entries(title, "".join(f"<p>{line}</p>" for line in lines), today, "2026-06-24")
                    self.assertEqual(entry.values["政策有效性"], expected)
                    self.assertEqual(entry.policy_evidence["政策有效性"]["原句"], extension)
                    self.assertFalse(entry.values["申报截止时间"])
        other = "经评估，《上海市其他项目管理办法》继续施行，有效期延长至2027年6月30日。"
        entry, = self.entries(title, f"<p>{other}</p><p>{extension}</p>", "2027-07-01", "2026-06-24")
        self.assertEqual(entry.values["政策有效性"], "有效")
        self.assertEqual(entry.policy_evidence["政策有效性"]["原句"], extension)
        entry, = self.entries("项目申报通知", "<p>经评估，项目合同继续履行，有效期延长至2028年6月30日。</p>")
        self.assertIsNone(entry.values["政策有效性"])

    def test_implementation_and_action_plan_validity(self):
        for clause, expected in (
            ("本行动方案自发布之日起实施，有效期至2028年12月31日。", "有效"),
            ("3、本实施办法自2023年11月15日起开始实施。文件有效期至2026年11月14日。", "结束"),
            ("1、起止时间</p><p>2023年7月10日至2024年6月30日。", "结束"),
        ):
            entry, = self.entries("关于印发实施办法的通知", f"<p>{clause}</p>", published="2023-06-01")
            self.assertEqual(entry.values["政策有效性"], expected)
            self.assertIn("政策有效性", entry.policy_evidence)
            self.assertFalse(entry.values["申报截止时间"])

    def test_effective_duration_uses_the_last_day_before_anniversary(self):
        row, = self.entries("项目管理办法", "<p>本办法自2025年1月1日起施行，有效期2年。</p>",
                            today="2027-01-01")
        self.assertFalse(row.values["申报截止时间"])
        self.assertEqual(row.values["政策有效性"], "结束")

    def test_explicit_policy_period_does_not_become_application_deadline(self):
        row, = self.entries("融资支持实施办法", "<p>1、起止时间</p>"
                            "<p>2023年7月10日至2024年6月30日。期间符合条件的贷款计入额度。</p>")
        self.assertFalse(row.values["申报截止时间"])
        self.assertEqual(row.values["政策有效性"], "结束")

    def test_expired_application_is_emitted_and_deadline_day_is_inclusive(self):
        body = "<p>申报截止时间为2026年12月4日。</p>"
        for today, expected in (("2026-12-04", "有效"), ("2026-12-05", "结束")):
            with self.subTest(today=today):
                row, = self.entries("项目申报通知", body, today=today)
                self.assertEqual(row.values["政策有效性"], expected)

    def test_long_term_acceptance_and_policy_effect_are_separate(self):
        entry, = self.entries("扶持政策申报通知", "<p>本政策长期有效。本批申报截止时间为2026年11月20日。</p>")
        self.assertEqual(entry.values["政策有效性"], "有效")
        self.assertEqual(entry.values["申报截止时间"], "2026-11-20")
        for body, deadline in (("申报长期受理。", "长期"), ("本办法长期有效。", "")):
            with self.subTest(body=body):
                row, = self.entries("创业扶持政策", f"<p>{body}</p>")
                self.assertEqual(row.values["申报截止时间"], deadline)
                self.assertEqual(row.values["政策有效性"], "有效")

    def test_non_policy_titles_are_rejected_in_listing_and_direct_parsing(self):
        titles = ["高新技术企业认定政策专题培训成功举办", "喜报｜企业在创业大赛中斩获佳绩",
                  "第四届海聚英才创新创业大赛选拔赛顺利举办", "湖南大学开通挑战杯专区",
                  "关于上海市2026年度关键技术研发计划项目立项的通知",
                  "关于下达2026年度第一批科技金融保费补贴经费的通知",
                  "关于公布2026年度专项资金拟支持项目名单的通知",
                  "文化创意产业扶持实施意见（征求意见稿）征求公众意见的公告",
                  "普陀区举行女性创新创业大赛决赛", "创青春创新创业大赛颁奖仪式举行",
                  "关于废止企业创建管理办法的通知", "关于征集“人工智能+新材料”相关工作情况的通知"]
        for title in titles:
            with self.subTest(title=title):
                for kind in ("application", "guidance", "talent"):
                    self.assertFalse(self.collector.matches(title, {"type": kind}))
                self.assertEqual(self.entries(title, "<p>有关事项如下。</p>"), [])

    def test_real_policy_and_application_titles_are_retained(self):
        for title, kind in (("关于组织申报重点研发计划项目的通知", "application"),
                            ("2026全国颠覆性技术创新大赛项目公开征集通知", "application"),
                            ("关于征集2026年度上海市概念验证项目的通知", "application"),
                            ("关于印发科技金融扶持管理办法的通知", "guidance"),
                            ("关于开展创业培训补贴申领工作的通知", "talent"),
                            ("关于举办创新创业大赛决赛的通知", "application"),
                            ("关于开展高新技术企业认定工作的通知", "application")):
            with self.subTest(title=title):
                self.assertTrue(self.collector.matches(title, {"type": kind}))
                self.assertEqual(len(self.entries(title, "<p>有关申报事项如下。</p>")), 1)

    def test_financial_eligibility_thresholds_are_not_grants(self):
        for text in ("企业上年度营业收入不超过2亿元，研发费用不低于50万元，占比不低于5%。",
                     "申请资助的企业应具备研发设备原值不低于300万元的条件。",
                     "企业技术中心认定要求：研发费用不低于150万元，研发占比不低于3%。",
                     "认定条件：拥有注册资本不少于100万元，研发投入不低于200万元。"):
            with self.subTest(text=text):
                self.assertEqual(extract_fund_tags([text]), "")

    def test_grant_terms_keep_caps_rates_and_eligible_cost_basis(self):
        for text in ("对符合条件的企业给予最高不超过50万元的补助",
                     "按企业实际研发费用的30%给予补贴，最高不超过50万元",
                     "项目资助标准为每项40万元",
                     "补贴比例不超过企业实际研发费用的30%",
                     "给予符合条件的创业团队最长12个月免租支持",
                     "对入选企业给予一次性奖励20万元"):
            with self.subTest(text=text):
                self.assertEqual(extract_fund_tags([text + "。"]), text)

    def test_negative_grants_and_budget_totals_are_not_benefits(self):
        for text in ("本项目不予资助50万元以上的设备购置。", "不再给予企业30万元奖励。",
                     "项目经费总额1065万元，首批拨款260万元。", "资助项目总金额6500万元。",
                     "评价不合格的，给予不超过6个月的限期整改。",
                     "支持承办赛事总奖金额超过100万元且达到25场以上的电竞场馆运营方。",
                     "鼓励国际合作，要求访问期限不少于6个月。"):
            with self.subTest(text=text):
                self.assertEqual(extract_fund_tags([text]), "")

    def test_amount_can_follow_a_benefit_across_a_comma(self):
        text = "给予一等奖项目天使基金资助，金额30-50万"
        self.assertEqual(extract_fund_tags([text + "。"]), text)

    def test_eligibility_and_grant_in_same_sentence_do_not_mix(self):
        result = extract_fund_tags(["申报企业营业收入不超过2亿元，研发费用不低于50万元，"
                                    "给予入选企业最高30万元资助。"])
        self.assertIn("30万元", result)
        self.assertNotIn("2亿元", result)
        self.assertNotIn("50万元", result)

    def test_amounts_split_across_inline_elements_and_table_headers(self):
        row, = self.entries("创业大赛报名通知", "<p>给予一等奖项目最高<span>30</span>万元资助。</p>"
                            "<table><tr><th>对象</th><th>补贴标准</th><th>营收要求</th></tr>"
                            "<tr><td>初创企业</td><td>20万元</td><td>不超过2亿元</td></tr></table>")
        self.assertIn("30万元", row.values["资助金额/力度"])
        self.assertIn("20万元", row.values["资助金额/力度"])
        self.assertNotIn("2亿元", row.values["资助金额/力度"])

    def test_all_supported_tiers_are_preserved(self):
        clauses = [f"对第{i}类企业给予最高{i}万元资助" for i in range(1, 7)]
        self.assertEqual(extract_fund_tags(["；".join(clauses)]), "；".join(clauses))

    def test_cloud_feed_rejects_results_and_preserves_expired_policy(self):
        self.ctx.heartbeat, self.ctx.emit = Mock(), Mock()
        self.collector.http = {"source_hosts": {"shanghai_policies": []}}
        items = [{"name": title, "code": str(index), "publishTime": "2026-11-01",
                  "content": "<p>申报截止时间为2026年11月30日。</p>"}
                 for index, title in enumerate(("创业大赛颁奖仪式举行", "项目立项的通知", "科技企业项目申报通知"))]
        payload = json.dumps({"data": {"respData": {"dataList": items}}}).encode()
        with patch.object(self.collector, "fetch", return_value=payload), \
             patch("app.collectors.policies.local_date", return_value="2026-12-04"):
            self.collector.collect_ssme_cloud({"url": "https://shpolicy.ssme.sh.gov.cn/test", "max_pages": 1,
                                               "categories": ["申报通知"], "areas": ["上海市"]})
        self.ctx.emit.assert_called_once()
        self.assertEqual(self.ctx.emit.call_args.args[0].values["政策有效性"], "结束")


class PolicyPersistence(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.db = Database(Path(directory.name) / "policies.sqlite3")
        self.db.initialize()
        self.addCleanup(self.db.engine.dispose)

    def test_recollection_updates_expired_status_and_keeps_manual_field_locks(self):
        db = self.db
        ctx = SimpleNamespace(db=db, config=db.config["sources"]["shanghai_policies"], options={})
        collector = PolicyCollector(ctx)
        raw = ('<meta charset="utf-8"><h1 class="title-info">企业扶持申报通知</h1>'
               '<article class="wp_articlecontent"><p>申报截止日期为2026年12月4日。</p>'
               '<p>给予入选企业最高30万元补贴。</p></article>').encode()
        for today in ("2026-12-04", "2026-12-05"):
            with patch("app.collectors.policies.local_date", return_value=today):
                row, = collector.entries("https://kjy.ecnu.edu.cn/test/page.htm", raw, "2026-11-01")
            with db.write() as conn:
                upsert_entry(conn, "shanghai_policies", row)
                table = records["policies"]
                if today == "2026-12-04":
                    stored = conn.execute(select(table)).mappings().one()
                    conn.execute(table.update().values(values=stored["values"] | {"资助金额/力度": "人工核定20万元"},
                                                       locked_fields=["资助金额/力度"]))
        with db.engine.connect() as conn:
            stored = conn.execute(select(records["policies"])).mappings().one()
            self.assertEqual(stored["values"]["政策有效性"], "结束")
            self.assertEqual(stored["values"]["资助金额/力度"], "人工核定20万元")

    def test_cached_report_is_rejected_even_when_previously_stored(self):
        url = "https://kjy.ecnu.edu.cn/report/page.htm"
        title = "喜报｜企业在创新创业大赛斩获佳绩"
        raw = (f'<meta charset="utf-8"><h1 class="title-info">{title}</h1>'
               '<article class="wp_articlecontent"><p>获奖新闻内容。</p></article>').encode()
        with self.db.write() as conn:
            upsert_entry(conn, "shanghai_policies", Entry("policies", url, {"政策名称": title}, url,
                                                         evidence_date="2026-11-01"))
            conn.execute(snapshots.insert().values(source_id="shanghai_policies", url=url,
                         request_key=digest(url), content_hash=digest(raw.decode()), content_type="text/html",
                         http_status=200, fetched_at=now(), last_seen_at=now(), content_gzip=gzip.compress(raw)))
        ctx = SimpleNamespace(db=self.db, config=self.db.config["sources"]["shanghai_policies"],
                              source_id="shanghai_policies", options={}, heartbeat=Mock(), emit=Mock(), log=Mock())
        collector = PolicyCollector(ctx)
        with patch.object(collector, "fetch", side_effect=AssertionError("不应请求网络")):
            collector.replay()
        ctx.emit.assert_not_called()
