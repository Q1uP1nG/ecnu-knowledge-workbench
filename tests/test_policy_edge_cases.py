import unittest
from unittest.mock import patch

from bs4 import BeautifulSoup

from app.collectors.policies import (build_summary, cutoff, extract_fund_tags, extract_support_tags,
                                    policy_lines, policy_validity, publisher)
from app.policy_identity import policy_aliases


class PolicyEdgeCases(unittest.TestCase):
    def test_related_reading_is_not_the_audience(self):
        footer = ["点击下方图片查看补贴申请条件", "乐业上海 • 政策 | 企业扩岗补贴", "咨询电话：12345"]
        self.assertFalse(extract_support_tags(footer))
        body = ["一、符合条件的个人请前往社区事务受理服务中心提出申请。",
                "二、符合条件的企业前往区就业促进中心线下提出申请。"]
        self.assertEqual(extract_support_tags(body + footer), "符合条件的个人、符合条件的企业")

    def test_numbered_guide_and_compound_audience_headings(self):
        people = ["（1）本市户籍高校毕业生；", "（2）就业困难人员。"]
        self.assertEqual(extract_support_tags(["1、申请对象", *people, "2、申请条件", "需缴纳社保"]), "\n".join(people))
        result = extract_support_tags(["五、参赛对象及条件", "（一）参赛对象", "本市高校学生。", "六、赛程安排"])
        self.assertIn("本市高校学生", result)
        audience = "参加由市人社部门主办的赛事，并在上述创业类赛事中获奖的创业团队和创业组织。"
        self.assertEqual(extract_support_tags(["1、" + audience, "2、奖励标准"]), audience)

    def test_award_floors_and_loan_limits_do_not_include_collateral_thresholds(self):
        tiers = "特等奖税后不低于2万元、一等奖税后不低于1万元、二等奖税后不低于0.5万元"
        self.assertEqual(extract_fund_tags([tiers]), tiers)
        amount = extract_fund_tags(["贷款金额原则上最高不超过400万元。重点产业的创业担保贷款金额最高不超过500万元。",
                                    "申请贷款金额低于50万元的，可免予反担保。"])
        self.assertIn("400万元", amount)
        self.assertIn("500万元", amount)
        self.assertNotIn("50万元", amount)

    def test_summary_skips_filenames_issuers_and_standalone_headings(self):
        intro = "为深入实施创新驱动发展战略，现制定本市企业创新支持政策，具体安排如下。"
        for tail in ("上海市加快推进人工智能赋能微短剧高质量发展的若干措施.doc",
                     "中共上海市委网络安全和信息化委员会办公室", "一、关于第五批资源循环利用企业名单申报工作"):
            self.assertEqual(build_summary("", [intro, tail], "企业创新支持政策"), intro)

    def test_applicants_in_numbered_article_are_preserved(self):
        lines = ["第九条 联合实验室申报条件：", "（一）申报单位应是在本市注册的法人。",
                 "（二）具有联合研究基础。", "第十条 联合实验室的申报程序如下：", "应在12月20日前提交。"]
        result = extract_support_tags(lines)
        self.assertIn("本市注册", result)
        self.assertIn("联合研究基础", result)
        self.assertNotIn("12月20日", result)

    def test_article_with_parenthetical_object_label(self):
        text = "第六条（扶持对象）本办法适用于在本区注册的企业。"
        self.assertIn("本区注册的企业", extract_support_tags([text]))

    def test_application_requirements_are_not_lost(self):
        result = extract_support_tags(["二、申报要求", "1.项目申报单位应为在本市注册的法人或非法人组织。",
                                       "2.申请人须遵守相关规定。", "三、申报时间", "12月20日截止。"])
        self.assertIn("法人或非法人组织", result)
        self.assertIn("遵守相关规定", result)
        self.assertNotIn("12月20日", result)

    def test_descriptive_subject_heading_and_nested_bullets(self):
        result = extract_support_tags(["一、申报企业应具备的条件", "（一）独立法人。", "（二）信用良好。",
                                       "二、提交材料", "申报书一份。"])
        self.assertIn("信用良好", result)
        self.assertNotIn("申报书", result)

    def test_inline_article_applicability_is_recognized(self):
        self.assertIn("科技企业", extract_support_tags(["第三条 本办法适用于本市的科技企业。", "第四条 管理部门职责。"] ))

    def test_supervision_applicability_is_not_a_beneficiary(self):
        self.assertEqual(extract_support_tags(["第三条 本办法适用于市科委科技计划项目的监督管理。"]), "")

    def test_explicit_applicants_take_precedence_over_generic_scope(self):
        result = extract_support_tags(["第一条 本办法适用于科技项目管理。", "第四条（申请对象）",
                                       "申请主体为本市注册的科技企业。", "第五条（资助标准）", "给予20万元补助。"])
        self.assertIn("科技企业", result)
        self.assertNotIn("20万元", result)

    def test_compound_scope_and_support_heading_keeps_the_actual_conditions(self):
        result = extract_support_tags(["一、扶持范围和扶持方式", "在本区依法注册的科技企业，可按规定申请补助。",
                                       "二、申报程序", "12月20日前填报。"])
        self.assertIn("依法注册", result)
        self.assertNotIn("12月20日", result)

    def test_excluded_scope_is_not_an_eligible_support_object(self):
        self.assertEqual(extract_support_tags(["本办法不适用于在外省市注册的企业。"]), "")
        self.assertEqual(extract_support_tags(["以下不属于支持对象：", "专家评审机构。"]), "")

    def test_direct_applicant_definition_is_evidence_without_a_section_title(self):
        text = "项目申报单位应当是在本市注册的法人或非法人组织。"
        self.assertEqual(extract_support_tags([text]), text)

    def test_standalone_section_number_stops_conditions_before_review_process(self):
        result = extract_support_tags(["四", "资金申报条件", "1．财务管理制度健全。", "2．项目符合支持方向。",
                                       "五", "资金评审程序", "由专家评审确定。"])
        self.assertIn("财务管理制度", result)
        self.assertNotIn("专家评审", result)

    def test_long_inline_heading_does_not_capture_the_next_section(self):
        result = extract_support_tags(["一、申报对象：在本市依法注册、具有独立法人资格的科技企业。二、申报时间：12月20日截止。"])
        self.assertIn("独立法人", result)
        self.assertNotIn("12月20日", result)

    def test_unlisted_signatory_does_not_erase_whole_joint_signature(self):
        lines = ["上海市普陀区科学技术委员会", "上海市普陀区财政局", "上海普陀区金融办公室", "2023年10月11日"]
        result = publisher(lines)
        self.assertIn("上海市普陀区科学技术委员会", result)
        self.assertIn("上海市普陀区财政局", result)
        self.assertIn("上海普陀区金融办公室", result)

    def test_unlisted_association_in_signature_is_preserved(self):
        self.assertEqual(publisher(["上海市普陀区科学技术委员会", "上海普陀区科学技术协会", "2023年9月25日"]),
                         "上海市普陀区科学技术委员会、上海普陀区科学技术协会")

    def test_agencies_in_reference_prose_are_not_a_signature(self):
        self.assertEqual(publisher(["根据上海市科技创新委员会相关要求，现组织申报。", "2026年11月1日"]), "")

    def test_opening_date_is_not_the_cutoff(self):
        lines = ["网上申报开始时间为2026年12月1日。", "申报截止时间为2026年12月20日。"]
        self.assertEqual(cutoff(lines, "2026-11-01"), "2026-12-20")

    def test_opening_only_is_unknown(self):
        self.assertEqual(cutoff(["网上申报起始时间为2026年12月1日。"], "2026-11-01"), "")

    def test_deadline_including_applicant_review_is_not_back_office_review(self):
        line = "2.项目网上填报起始时间为2026年11月11日9:00，截止时间（含申报单位网上审核提交）为2026年11月30日16:30。"
        self.assertEqual(cutoff([line], "2026-11-03", "项目申报指南"), "2026-11-30")

    def test_generic_fill_time_does_not_override_explicit_closing_in_same_line(self):
        line = "2026年度项目填报时间为2026年1月28日9:00，截止时间（含申报单位网上审核提交）为2026年12月31日16:30。"
        self.assertEqual(cutoff([line], "2026-01-20", "项目申报指南"), "2026-12-31")

    def test_online_window_still_precedes_later_required_paper_cutoff(self):
        lines = ["网上申报时间：2026年12月1日至2026年12月10日，纸质材料申报截止时间为2026年12月12日。"]
        self.assertEqual(cutoff(lines, "2026-11-01", "项目申报指南"), "2026-12-10")

    def test_annual_application_window_does_not_reuse_the_publication_year(self):
        lines = ["三、申报时间", "（一）2026年提交申报材料时间为本通知印发之日起至2026年5月31日。",
                 "（二）2027年至2030年，每年提交申报材料时间为1月1日至3月31日。",
                 "本通知有效期为2026年1月1日至2030年12月31日。"]
        for today, deadline, validity in (("2026-04-09", "2026-05-31", "有效"),
                                          ("2026-12-04", "2027-03-31", "有效"),
                                          ("2030-04-01", "2030-03-31", "有效"),
                                          ("2031-01-01", "2030-03-31", "结束")):
            with self.subTest(today=today), patch("app.collectors.policies.local_date", return_value=today):
                self.assertEqual(cutoff(lines, "2026-04-08"), deadline)
                self.assertEqual(policy_validity(lines, "2026-04-08", deadline), validity)

    def test_annual_application_handles_single_cutoff_and_an_inline_first_window(self):
        with patch("app.collectors.policies.local_date", return_value="2026-12-04"):
            self.assertEqual(cutoff(["2027年至2030年，每年申报截止时间为3月31日。"], "2026-04-08"), "2027-03-31")
            self.assertEqual(cutoff(["2027年至2030年，每年提交申报材料时间为1月1日至3月31日，"
                                     "首次申报截止时间为2026年12月20日。"], "2026-04-08"), "2026-12-20")
            self.assertEqual(cutoff(["2027年至2030年，每年申报开始时间为1月1日。"], "2026-04-08"), "")

    def test_formal_implementation_date_is_explicit_evidence(self):
        with patch("app.collectors.policies.local_date", return_value="2026-12-04"):
            self.assertEqual(policy_validity(["本政策已公开发布，并于2025年1月1日正式实施。"], "2025-01-13", ""), "有效")

    def test_effective_duration_can_follow_start_in_another_sentence(self):
        with patch("app.collectors.policies.local_date", return_value="2027-01-01"):
            self.assertEqual(policy_validity(["本办法自2025年1月1日起施行。有效期为2年。"], "2024-12-01", ""), "结束")

    def test_historical_reference_does_not_make_current_policy_expired(self):
        with patch("app.collectors.policies.local_date", return_value="2026-12-04"):
            self.assertEqual(policy_validity(["本办法自2025年1月1日起施行，有效期至2027年12月31日。",
                                             "原办法有效期至2024年12月31日，现已废止。"], "2024-12-01", ""), "有效")
            self.assertEqual(policy_validity(["本办法自2025年1月1日起施行，有效期至2027年12月31日。",
                                             "3.原办法有效期至2024年12月31日。"], "2024-12-01", ""), "有效")

    def test_vertical_table_keeps_object_and_amount(self):
        html = "<article><p>有关事项：</p><table><tr><td>支持对象</td><td>在沪注册的企业</td></tr>"
        html += "<tr><td>补贴标准</td><td>最高20万元</td></tr></table></article>"
        lines = policy_lines(BeautifulSoup(html, "lxml").article)
        self.assertIn("在沪注册的企业", extract_support_tags(lines))
        self.assertIn("20万元", extract_fund_tags(lines))

    def test_year_in_column_label_does_not_hide_deadline(self):
        html = "<article><p>网上申报事项：</p><table><tr><td>项目</td><td>2026年网上申报时间</td></tr>"
        html += "<tr><td>智慧水网</td><td>11月30日至12月29日</td></tr></table></article>"
        lines = policy_lines(BeautifulSoup(html, "lxml").article)
        self.assertEqual(cutoff(lines, "2026-11-01"), "2026-12-29")

    def test_contact_column_with_spaced_label_does_not_invalidate_table_headers(self):
        html = "<article><p>市科委联系人及网上申报时间如下：</p><table><tr><td>序号</td>"
        html += "<td>重点专项名称</td><td>网上申报时间</td><td>联系人</td><td>电 话</td></tr>"
        html += "<tr><td>1</td><td>智慧水网</td><td>11月30日至12月29日</td><td>老师</td><td>12345678</td></tr></table></article>"
        lines = policy_lines(BeautifulSoup(html, "lxml").article)
        self.assertEqual(cutoff(lines, "2026-11-01"), "2026-12-29")

    def test_related_interpretation_link_is_not_body_or_a_different_policy(self):
        core = "<article>" + "<p>适用于本区企业，支持符合条件的创新项目。</p>" * 12
        first = policy_lines(BeautifulSoup(core + "</article>", "lxml").article)
        second = policy_lines(BeautifulSoup(core + '<p><a href="/interpretation.html">图解：科技政策</a></p>'
                                           '<p><a href="/explanation.html">科技政策政策解读</a></p></article>', "lxml").article)
        self.assertEqual(first, second)
        a = policy_aliases("https://www.shpt.gov.cn/a.html", "科技政策", first, "2026-11-01")
        b = policy_aliases("https://www.shpt.gov.cn/b.html", "科技政策", second, "2026-11-01")
        self.assertEqual([x for x in a if x.startswith("policy-body:")], [x for x in b if x.startswith("policy-body:")])

    def test_matching_grant_ratio_is_supported_but_budget_split_is_not(self):
        self.assertIn("1:1", extract_fund_tags(["对入选项目给予1:1配套扶持。 "]))
        self.assertEqual(extract_fund_tags(["各部门按照1:1比例分担经费。"]), "")
