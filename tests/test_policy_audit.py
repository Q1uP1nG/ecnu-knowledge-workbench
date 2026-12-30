import hashlib
import json
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch
from zipfile import ZipFile

from bs4 import BeautifulSoup
from openpyxl import load_workbook
from sqlalchemy import select

from app.attachments import Original, register_original, store_content
from app.collectors.base import FetchError
from app.collectors.notices import NoticeCollector
from app.collectors.policies import PolicyCollector, REPRINT_STATUS, WECHAT_IMPORT_TYPE, policy_lines, policy_validity
from app.db import Database, attachments, policy_keys, records
from app.export import bundle_file, excel_file
from app.policy_identity import policy_aliases
from app.store import Entry, record_view, upsert_entry


class PolicyAudit(TestCase):
    def setUp(self):
        directory = self.enterContext(TemporaryDirectory())
        self.db = Database(Path(directory) / "audit.sqlite3")
        self.addCleanup(self.db.engine.dispose)
        self.db.initialize()
        self.ctx = SimpleNamespace(config=self.db.config["sources"]["shanghai_policies"], db=self.db,
                                   options={}, source_id="shanghai_policies", log=Mock(), failure=Mock(),
                                   emit=Mock(), heartbeat=Mock(), wait=Mock(), dry_run=True)
        self.collector = PolicyCollector(self.ctx)
        self.title = "关于开展科技创新企业扶持项目申报的通知"
        self.url = "https://www.shpt.gov.cn/zhengwu/2030/111/policy.html"
        self.item = {"name": self.title, "code": "cloud-one", "originalURL": self.url,
                     "publishTime": "2030-11-02", "newsCategory": "申报通知",
                     "content": '<p>本次扶持“互联网 ”科技企业，给予最高3万元补助。</p>'}
        self.raw = (f'<meta charset="utf-8"><h1 class="title-info">{self.title}</h1><article class="wp_articlecontent">'
                    '<p>本次扶持符合条件、信用良好且正常经营的“互联网+”科技企业，给予最高10万元补助。</p>'
                    '<p>上海市普陀区科学技术委员会</p><p>2030年11月1日</p></article>').encode()

    def cloud(self, raw=None, **overrides):
        with patch.object(self.collector, "fetch", return_value=self.raw if raw is None else raw):
            return list(self.collector.cloud_entries(self.item | overrides, "application"))

    def test_public_calendar_filters_deduplicates_and_preserves_cross_year_dates(self):
        card = dict(id="42", title="中小企业国际市场开拓资金（第二批）", type="政策", display=True,
                    startTime="2026-12-01 00:00:00", endTime="2027-01-05 00:00:00", tagList=[])
        def tagged(tag):
            return card | {"id": "98", "tagList": [{"type": "举办地区", "tagList": [{"tagName": tag}]}]}
        rows = [card | {"id": "99", "endTime": "bad"}, card, card, tagged("杨浦区"),
                card | {"id": "1", "type": "其他"}, card | {"id":"2", "display":False},
                card | {"id":"3", "startTime":"2025-01-01"}, card | {"id":"4", "startTime":"2027-01-01"}]
        raw = json.dumps({"status":200, "result":{"list":rows, "pagedInfo":{"total":len(rows)}}}).encode()
        self.ctx.count = Mock()
        with patch.object(self.collector, "fetch", return_value=raw), patch("app.collectors.policies.local_date", return_value="2026-12-24"):
            self.collector.collect_public_calendar()
        self.ctx.emit.assert_called_once()
        entry = self.ctx.emit.call_args.args[0]
        self.assertEqual(entry.values["申报截止时间"], "2027-01-05")
        self.assertEqual(entry.values["申报开始时间"], "2026-12-01")
        self.assertIn(card["title"], entry.attachments[0].content.decode())
        self.assertFalse(entry.values.get("政策发布时间"))

    def test_calendar_archive_separates_reference_from_current_window(self):
        item = dict(id="640", type="政策", title="技术合同认定登记", display=True,
                    link="https://shpolicy.ssme.sh.gov.cn/ssme-mobile/#/knowLedge/all/details/ZZ123")
        row = dict(id="ZZ123", name="关于技术合同认定登记的通知", publishTime="2023-07-14",
                   content="<p>申请人须提交合同文本。</p><script>alert(1)</script>")
        data = [dict(status=200, result=item), dict(data=dict(respData=dict(dataList=[row])))]
        with patch.object(self.collector, "fetch", side_effect=[json.dumps(x).encode() for x in data]):
            entry = self.collector.calendar_section_card(item, item["title"], {"全年申报"}, "2026-01-01", "2026-12-31", ())
        html = entry.attachments[0].content.decode()
        self.assertIn("申请人须提交合同文本", html)
        self.assertIn("2023-07-14", html)
        self.assertIn("仅供参考", html)
        self.assertNotIn("alert", html)
        self.assertNotIn("2023", entry.values["政策摘要"])
        self.assertEqual(entry.values["申报截止时间"], "2026-12-31")

    def test_calendar_policy_uses_linked_notice_before_and_after_refresh(self):
        item = dict(id="52", type="政策", title="高新技术成果转化项目认定", display=True,
                    link="https://shpolicy.ssme.sh.gov.cn/ssme-mobile/#/knowLedge/all/details/ZZ36087313")
        card = "https://shqyfw.h5yunban.cn/qyfwyl-v2/web/index.php#/pages/detail/detail?id=52"
        notice = dict(id="ZZ36087313", name="关于2024年第1批上海市高新技术成果转化项目认定的公告",
                      publishTime="2024-03-08", content="<p>沪科〔2024〕53号</p>")
        data = [dict(status=200, result=item), dict(data=dict(respData=dict(dataList=[notice])))]
        with patch.object(self.collector, "fetch", side_effect=[json.dumps(d).encode() for d in data]):
            entry = self.collector.calendar_section_card(item, item["title"], {"全年申报"}, "2026-01-01", "2027-12-31", ())
        old = Entry("policies", entry.key, entry.values, card, policy_reprint=True)
        self.ctx.active = Mock()
        with self.db.write() as conn:
            _, ident = upsert_entry(conn, self.ctx.source_id, old, return_id=True)
        register_original(self.db, "policies", ident, Original("policy_reprint", card, entry.attachments[0].filename,
                                                             b"<p>calendar</p>"), self.ctx)
        for refresh in (False, True):
            if refresh:
                self.assertEqual(entry.url, item["link"])
                self.assertEqual(entry.attachments[0].url, item["link"])
                doc = BeautifulSoup(entry.attachments[0].content.decode(), "lxml")
                self.assertEqual(doc.select_one("a")["href"], item["link"])
                self.assertIn("沪科〔2024〕53号", doc.text)
                with self.db.write() as conn:
                    _, updated = upsert_entry(conn, self.ctx.source_id, entry, return_id=True)
                self.assertEqual(updated, ident)
                register_original(self.db, "policies", ident, entry.attachments[0], self.ctx)
            with self.db.engine.connect() as conn:
                row = conn.execute(select(records["policies"])).mappings().one()
                view = record_view("policies", row, db=self.db, conn=conn)
                self.assertEqual(view["source_url"], item["link"])
                self.assertEqual(view["values"]["申报截止时间"], "2027-12-31")
                self.assertIn("全年申报月历", view["values"]["政策核对提示"])
                locked = record_view("policies", dict(row, locked_fields=["申报截止时间"]), db=self.db, conn=conn)
                self.assertNotIn("全年申报月历", locked["values"]["政策核对提示"])
                self.assertEqual(row["source_url"], item["link"] if refresh else card)
            workbook = load_workbook(BytesIO(excel_file(self.db, None, kind="policies")))
            self.assertEqual(workbook.active["K2"].hyperlink.target, item["link"])
            path, _ = bundle_file(self.db, None, scope="policies")
            self.addCleanup(path.unlink, missing_ok=True)
            with ZipFile(path) as archive:
                original, = json.loads(archive.read("manifest.json"))["原件"]
                self.assertEqual(original["来源"], item["link"])
                main, index = load_workbook(BytesIO(archive.read("华东师大扶持政策.xlsx"))).worksheets
                self.assertEqual(main["K2"].hyperlink.target, item["link"])
                self.assertEqual(index["G2"].hyperlink.target, item["link"])
                self.assertEqual(index["F2"].hyperlink.target, original["包内"])
                self.assertIn(original["包内"], archive.namelist())

    def test_calendar_link_preserves_locks_and_rejects_unrelated_urls(self):
        card = "https://shqyfw.h5yunban.cn/qyfwyl-v2/web/index.php#/pages/detail/detail?id=52"
        target = "https://shpolicy.ssme.sh.gov.cn/knowledge/#/detail2/ZZ24341758"
        for url, locks, expected in ((target, [], target), (target, ["@source_url"], card),
                                     (target.replace(".cn/", ".cn.example/"), [], card)):
            row = dict(source_id="shanghai_policies", source_url=card, locked_fields=locks,
                       values={"来源": "企业服务云转载 · 企业服务月历", "政策摘要": "政策申报 · 全年申报\n原文：" + url})
            self.assertEqual(record_view("policies", row)["source_url"], expected)

    def test_calendar_recovers_missing_and_broken_links_from_matching_cloud_notices(self):
        self.ctx.active, self.ctx.dry_run = Mock(), False
        blank = "https://shqyfw.h5yunban.cn/qyfwyl-v2/web/index.php#/pages/policy/policy"
        broken = "https://stcsm.sh.gov.cn/20261118/old.html"
        prefix = "https://shpolicy.ssme.sh.gov.cn/ssme-mobile/#/knowLedge/all/details/"
        patent = dict(id="ZZ11", area="上海市", name="关于开展2026年专利密集型产品认定的通知",
                      publishTime="2026-11-13", content="请于2026年12月31日前提交申请。")
        project = dict(id="ZZ22", area="上海市", name="关于组织申报关键基础件重点专项2026年度项目的通知",
                       publishTime="2026-11-18", originalURL=broken, content="申报材料详见通知。")
        def cache(rows):
            raw = json.dumps({"data": {"respData": {"dataList": rows}}}).encode()
            self.collector.snapshot(self.ctx.config["ssme_cloud"]["url"], "cloud", raw, "application/json", 200)

        cache([patent, patent, patent | dict(id="ZZ10", publishTime="2025-11-13"), project])
        for title, source, end, notice in (("专利密集型产品认定", blank, "2026-12-31", patent),
                                            ("关键基础件重点专项", broken, "2026-12-15", project)):
            with patch.object(self.collector, "fetch", side_effect=FetchError("HTTP 404")):
                entry, = self.collector.calendar_entries("123", title, "" if source == blank else source,
                                                         "2026-11-13", end, set())
            expected = prefix + notice["id"]
            self.assertEqual(entry.url, expected)
            self.assertIn(notice["content"], entry.attachments[0].content.decode())
            self.assertEqual(entry.values["申报截止时间"], end)
            if source == broken:
                self.assertTrue(any(a[0] == "info" and "已归档服务云关联正文" in a[1]
                                    for a, _ in self.ctx.log.call_args_list))
            legacy = dict(id=123, source_id="shanghai_policies", source_url=source, values=entry.values)
            with self.db.engine.connect() as conn:
                self.assertEqual(record_view("policies", legacy, db=self.db, conn=conn)["source_url"], expected)
        cache([patent | dict(id="ZZ12")])
        with patch.object(self.collector, "fetch", side_effect=FetchError("HTTP 404")):
            entry, = self.collector.calendar_entries("123", "专利密集型产品认定", "", "2026-11-13", "2026-12-31", set())
        self.assertNotIn(prefix, entry.url)

    def test_calendar_official_links_cover_each_section_and_keep_the_original_host(self):
        for url in ("https://www.sheitc.sh.gov.cn/gg/20261207/article.html",
                    "https://zxkt.mofcom.gov.cn/portal/news/view?id=1118529135",
                    "https://shpolicy.ssme.sh.gov.cn/knowledge/#/detail/ZZ44104221",
                    "https://zwdt.sh.gov.cn/qykj/shell_oc_policy_zq/policy/project-detail?id=abc123&freeEnjoy=false"):
            item = dict(id="482", type="政策", title="创新产品申报", link=url)
            with patch.object(self.collector, "fetch", side_effect=FetchError("HTTP 404")):
                for section in ("预测", "全年申报"):
                    entry = self.collector.calendar_section_card(item, item["title"], {section}, "2026-01-01", "2026-12-31", ())
                    self.assertEqual(entry.url, url)
                    self.assertEqual(entry.attachments[0].url, url)
                    if section == "预测":
                        self.assertFalse(entry.values["申报截止时间"])

    def test_calendar_activity_detail_requires_same_item(self):
        item = dict(id="11", type="活动", title="创业培训", display=True, startTime="2026-12-08 09:00",
                    endTime="2026-12-08 11:00", signupLink="https://example.org/signup")
        for number in ("11", "12"):
            detail = item | dict(id=number, description="<p>路演辅导</p>", organizer="创业中心")
            with patch.object(self.collector, "fetch", return_value=json.dumps(dict(status=200, result=detail)).encode()):
                entry = self.collector.calendar_section_card(item, item["title"], set(), "", "", ("", ""))
            html = entry.attachments[0].content.decode()
            self.assertEqual("路演辅导" in html, number == "11")
            self.assertEqual("创业中心" in html, number == "11")
            self.assertIn('href="https://example.org/signup"', html)

    def test_calendar_sections_and_registration_windows(self):
        def row(number, title, *tags, kind="政策", **fields):
            return dict(id=str(number), type=kind, title=title, display=True,
                        startTime="2026-12-01", endTime="2026-12-31",
                        tagList=[dict(type="类型", tagList=[dict(tagName=t) for t in tags])]) | fields

        def fetch(url, *, params=None, **kwargs):
            if not params:
                return b'{"result":{}}'
            rows = [
                row(1, "科技项目", "预测"), row(2, "技术合同认定登记", "全年申报"),
                row(3, "企业认定（分批受理）", "全年申报"),
                row(7, "服务业发展引导资金（3.15/8.15截止）", "全年申报"),
                row(8, "航运资金(全年1、4、7、10月申请）", "全年申报"),
            ] if params["type"] == "政策" else [
                row(4, "创业讲座", kind="活动", startTime="2027-01-07", endTime="2027-01-07",
                    enrollStartTime="2026-12-22", enrollEndTime="2026-12-26", address="创业园"),
                row(5, "创新活动", kind="活动", enrollEndTime="0000-00-00 00:00:00"),
                row(6, "创业培训", "预测", kind="活动", enrollEndTime="2026-12-10"),
            ]
            return json.dumps({"status": 200, "result": {"list": rows, "pagedInfo": {"total": len(rows)}}}).encode()

        with patch.object(self.collector, "fetch", side_effect=fetch), patch(
                "app.collectors.policies.local_date", return_value="2026-12-24"):
            self.collector.collect_public_calendar()
        self.ctx.failure.assert_not_called()
        entries = [call.args[0] for call in self.ctx.emit.call_args_list]
        self.assertEqual(len(entries), 8)
        values = [record_view("policies", {"values": e.values}, as_of="2026-12-24")["values"] for e in entries]
        self.assertEqual([v["申报状态"] for v in values],
                         ["待确认", "申报中", "待确认", "待确认", "待确认", "申报中", "待确认", "待确认"])
        self.assertIn("预测", values[0]["待确认原因"])
        self.assertIn("全年申报", values[1]["政策摘要"])
        self.assertEqual(values[5]["申报截止时间"], "2026-12-26")
        self.assertIn("创业园", values[5]["政策摘要"])
        self.assertIn("2027-01-07", entries[5].attachments[0].content.decode())
        self.assertFalse(values[6].get("申报截止时间"))

    def test_calendar_honors_per_section_page_limit_and_stops_repeated_pages(self):
        row = dict(id="1", title="科技创新申报", type="政策", display=True,
                   startTime="2026-12-01", endTime="2026-12-31")
        response = json.dumps({"status": 200, "result": {"list": [row], "pagedInfo": {"total": 4, "pageSize": 1}}})
        for limit, calls in [(1, 1), (4, 2)]:
            self.ctx.partial = False
            self.collector.options["policy_page_limit"] = limit
            with patch.object(self.collector, "fetch", return_value=response) as fetch:
                self.collector.collect_calendar_section("政策", "2026-12", [], set())
            self.assertEqual(sum("params" in call.kwargs for call in fetch.call_args_list), calls)
            self.assertTrue(self.ctx.partial)

    def test_calendar_activity_survives_policy_list_failure(self):
        activity = dict(id="42", type="活动", title="企业培训", display=True,
                        startTime="2026-12-10", endTime="2026-12-11")
        response = json.dumps({"status": 200, "result": {"list": [activity], "pagedInfo": {"total": 1}}})
        with patch.object(self.collector, "fetch", side_effect=[b"{}", response, FetchError("HTTP 404")]), patch(
                "app.collectors.policies.local_date", return_value="2026-12-24"):
            self.collector.collect_public_calendar()
        self.ctx.failure.assert_called_once()
        self.ctx.emit.assert_called_once()
        self.assertEqual(self.ctx.emit.call_args.args[0].values["政策名称"], "企业培训")

    def test_calendar_resolves_matching_knowledge_notice_without_topic_keyword(self):
        title = "上海市科学技术委员会关于发布2026年度“上海伙伴科研计划”项目申报指南的通知"
        item = self.item | {"id": "ZZ45443314", "name": title, "publishTime": "2026-01-20"}
        data = json.dumps({"data": {"respData": {"dataList": [item]}}}).encode()
        raw = self.raw.replace(self.title.encode(), title.encode()).replace(b"2030", b"2026")
        url = "https://shpolicy.ssme.sh.gov.cn/knowledge/#/detail2/ZZ45443314"
        with patch.object(self.collector, "fetch", side_effect=[data, raw]):
            entry, = self.collector.calendar_entries("1", "“上海伙伴科研计划”项目", url, "2026-01-28", "2026-12-31", set())
        self.assertEqual(entry.values["政策名称"], title)

    def test_calendar_does_not_import_mismatched_document_or_request_it_twice(self):
        url = "https://shpolicy.ssme.sh.gov.cn/knowledge/#/detail2/ZZ123"
        wrong = self.item | {"id": "ZZ456", "content": "<p>另一批次的内容</p>"}
        data = json.dumps({"data": {"respData": {"dataList": [wrong]}}}).encode()
        with patch.object(self.collector, "fetch", side_effect=[data, b'{}']) as fetch:
            entry, = self.collector.calendar_entries("12", self.title, url, "2030-01-01", "2030-11-30", set())
        self.assertEqual(entry.key, "policy-calendar:12")
        self.assertNotIn("另一批次的内容", entry.attachments[0].content.decode())
        self.assertEqual(fetch.call_count, 2)

    def test_calendar_opc_landing_page(self):
        url = "https://sopc.xy-nova.com/"
        self.assertIn({"url": url, "render_js": True}, self.ctx.config["direct_urls"])
        raw = """<meta charset="utf-8"><title>OPC超级个体创新创业大赛</title>
          <section id="top">2026—2027 · SHANGHAI 报名截止: 2027年1月10日 24:00</section>
          <section id="about">上海OPC创新创业大赛 谁可以报名？ 独立开发者 参赛条件 核心成员原则上不超过5人 查看完整参赛条件</section>
          <section id="tracks">赛道设置 AI智能硬件及设计</section>
          <section id="awards">奖项设置 一等奖 ¥ 50,000 每赛道1名</section>""".encode()
        entry, = self.collector.entries(url, raw, "")
        self.assertEqual(entry.values["申报截止时间"], "2027-01-10")
        self.assertIn("AI智能硬件", entry.values["政策摘要"])
        self.assertIn("50,000", entry.values["资助金额/力度"])
        self.assertEqual(entry.attachments[0].content, raw)

    def test_cloud_source_uses_verified_detail_not_home(self):
        self.ctx.active, self.ctx.dry_run = Mock(), False
        page = "https://shpolicy.ssme.sh.gov.cn/knowledge/#/home?code=cloud-one"
        target = "https://shpolicy.ssme.sh.gov.cn/ssme-mobile/#/knowLedge/all/details/ZZ123"
        def cache(item):
            raw = json.dumps({"data": {"respData": {"dataList": [item]}}}).encode()
            self.collector.snapshot(self.ctx.config["ssme_cloud"]["url"], "list", raw, "application/json", 200)

        cache(self.item | {"id": "ZZ123"})
        with self.db.write() as conn:
            entry = Entry("policies", page, {"政策名称": self.title}, page, policy_reprint=True)
            _, identifier = upsert_entry(conn, self.ctx.source_id, entry, return_id=True)
        register_original(self.db, "policies", identifier, Original("policy_reprint", page, "转载.html", self.raw), self.ctx)
        with self.db.engine.connect() as conn:
            row = dict(conn.execute(select(records["policies"])).mappings().one())
            def url(**extra):
                return record_view("policies", row | extra, db=self.db, conn=conn)["source_url"]
            self.assertEqual(url(), target)
            self.assertEqual(url(locked_fields=["@source_url"]), page)
            self.assertEqual(url(values={"政策名称": "其他公告"}), page)
        self.assertEqual(load_workbook(BytesIO(excel_file(self.db, None, kind="policies"))).active["K2"].hyperlink.target, target)
        path, _ = bundle_file(self.db, None, scope="policies")
        self.addCleanup(path.unlink, missing_ok=True)
        with ZipFile(path) as archive:
            original, = json.loads(archive.read("manifest.json"))["原件"]
            self.assertEqual(original["来源"], target)
            self.assertEqual(original["文件名"], "转载.html")
        cache(self.item | {"id": "ZZ234"})
        with self.db.engine.connect() as conn:
            self.assertEqual(url(), page)

    def test_long_term_funding_is_not_an_application_period(self):
        from app.collectors.policies import archived_policy_values, cutoff

        quote = "支持外商投资企业按规定申请国家超长期特别国债。"
        for line in [quote, "企业可申请长期贷款。", "长期投资项目的申请条件如下。"]:
            self.assertEqual(cutoff([line], "2026-01-06"), "")
        for line in ("项目常年受理。", "网上申报时间：长期。", "本项目实行全年常态化申报。", "常年开展多渠道项目征集。"):
            self.assertEqual(cutoff([line], "2026-01-06"), "长期")
        raw = self.raw.replace(b"</article>", f"<p>{quote}</p></article>".encode())
        values = {"政策名称": self.title, "申报截止时间": "长期", "政策有效性": "有效", "_policy_evidence": {
            "申报截止时间": {"值": "长期", "来源": "通知.html", "原句": quote},
            "政策有效性": {"值": "有效", "来源": "通知.html", "原句": "按申报截止日推定：" + quote}}}
        with self.db.write() as conn:
            _, ident = upsert_entry(conn, self.ctx.source_id, Entry("policies", self.url, {"政策名称": self.title},
                                                                  self.url), return_id=True)
            stored = store_content(self.db, [raw], "text/html", html=True)
            conn.execute(attachments.insert().values(kind="policies", record_id=ident, role="page_html",
                identity=self.url, source_url=self.url, filename="通知.html", fetch_status="downloaded", **stored))
            row = dict(id=ident, values=values, source_url=self.url)
            repaired = archived_policy_values(self.db, conn, row, "2026-12-29")
            self.assertFalse(repaired["申报截止时间"])
            self.assertNotIn("申报截止时间", repaired["_policy_evidence"])
            self.assertNotIn("政策有效性", repaired["_policy_evidence"])
            locked = archived_policy_values(self.db, conn, row | {"locked_fields": ["申报截止时间"]}, "2026-12-29")
            self.assertEqual(locked["申报截止时间"], "长期")

    def test_missing_files_flagged_even_with_deadline(self):
        row = dict(values={"申报截止时间": "2026-11-12"}, missing_policy_attachment=True)
        values = record_view("policies", row, as_of="2026-12-29")["values"]
        self.assertEqual(values["申报状态"], "已截止")
        self.assertIn("附件未取得", values["政策核对提示"])

    def test_archive_rechecks_eligibility_dates_without_overwriting_review(self):
        from app.collectors.policies import archived_policy_values

        old = "旧车应当于2025年1月8日前登记在申请人名下（以最近一次登记在申请人名下的日期为准）。"
        actual = "中签消费者应当于2027年1月10日之前提交补贴申请。"
        raw = self.raw.replace(b"</article>", f"<p>{old}</p><p>{actual}</p></article>".encode())
        values = {"政策名称": self.title, "政策发布时间": "2026-01-29", "申报截止时间": "2025-01-08",
                  "政策有效性": "结束", "_policy_evidence": {
                      "申报截止时间": {"值": "2025-01-08", "来源": "通知.html", "原句": old},
                      "政策有效性": {"值": "结束", "来源": "通知.html", "原句": "按申报截止日推定：" + old}}}
        with self.db.write() as conn:
            _, ident = upsert_entry(conn, self.ctx.source_id, Entry("policies", self.url, {"政策名称": self.title},
                                                                  self.url), return_id=True)
            stored = store_content(self.db, [raw], "text/html", html=True)
            conn.execute(attachments.insert().values(kind="policies", record_id=ident, role="page_html",
                identity=self.url, source_url=self.url, filename="通知.html", fetch_status="downloaded", **stored))
            row = dict(id=ident, values=values, source_url=self.url)
            repaired = archived_policy_values(self.db, conn, row, "2026-12-24")
            self.assertEqual(repaired["申报截止时间"], "2027-01-10")
            self.assertIn(actual, repaired["_policy_evidence"]["申报截止时间"]["原句"])
            reviewed = archived_policy_values(self.db, conn, row | {"locked_fields": ["申报截止时间"]}, "2026-12-24")
            self.assertEqual(reviewed["申报截止时间"], "2025-01-08")

    def test_completion_and_age_dates_are_not_application_windows(self):
        from app.collectors.policies import application_start, archived_policy_values, cutoff

        completion = "2.申报项目的完成时间范围为2025年10月16日至2026年10月15日。"
        online = "线上申报受理时间为2026年10月21日至2026年11月18日，逾期不予受理。"
        age = "2026年东方英才计划申报人年龄的计算，截至2026年1月1日。"
        published = "2026-10-20"
        self.assertEqual(cutoff([age], published, self.title), "")
        self.assertEqual(cutoff([age + online], published, self.title), "2026-11-18")
        self.assertEqual(cutoff([completion, online], published, self.title), "2026-11-18")
        self.assertEqual(application_start([completion, online], published, "2026-11-18"), "2026-10-21")
        raw = self.raw.replace(b"</article>", f"<p>{completion}</p><p>{online}</p></article>".encode())
        values = {"政策名称": self.title, "政策发布时间": published,
                  "申报开始时间": "2025-10-16", "申报截止时间": "2026-10-15",
                  "政策摘要": "申报条件\n\n申报截止日：2026-10-15。",
                  "_policy_evidence": {"申报截止时间": {"值": "2026-10-15", "原句": completion}}}
        with self.db.write() as conn:
            _, ident = upsert_entry(conn, self.ctx.source_id, Entry("policies", self.url, {"政策名称": self.title},
                                                                  self.url), return_id=True)
            stored = store_content(self.db, [raw], "text/html", html=True)
            conn.execute(attachments.insert().values(kind="policies", record_id=ident, role="page_html",
                identity=self.url, source_url=self.url, filename="通知.html", fetch_status="downloaded", **stored))
            row = dict(id=ident, values=values, source_url=self.url)
            fixed = archived_policy_values(self.db, conn, row, published)
            self.assertEqual((fixed["申报开始时间"], fixed["申报截止时间"]), ("2026-10-21", "2026-11-18"))
            self.assertEqual(fixed["政策摘要"], "申报条件\n\n申报截止日：2026-11-18。")
            self.assertIn("线上申报受理时间", fixed["_policy_evidence"]["申报截止时间"]["原句"])
            locked = archived_policy_values(self.db, conn, row | {"locked_fields": ["申报开始时间"]}, published)
            self.assertEqual(locked["申报开始时间"], "2025-10-16")

    def test_official_body_precedes_corrupted_cloud_copy(self):
        entry, = self.cloud()
        self.assertIn("互联网+", entry.values["资助金额/力度"])
        self.assertIn("10万元", entry.values["资助金额/力度"])
        self.assertNotIn("3万元", entry.values["资助金额/力度"])
        self.assertEqual(entry.values["政策发布时间"], "2030-11-01")
        self.assertEqual(entry.attachments[0].content, self.raw)
        self.assertIn("policy-cloud:cloud-one", entry.aliases)

    def test_cloud_wechat_notice_prefix_is_not_a_different_policy(self):
        url = "https://mp.weixin.qq.com/s/ExampleArticle"
        raw = (f'<meta charset="utf-8"><h1 id="activity-name">【通知】{self.title}</h1>'
               '<a id="js_name">普陀科技</a><div id="js_content">'
               '<p>本次申报面向符合条件的科技创新企业，给予最高10万元补助。</p></div>').encode()
        entry, = self.cloud(raw=raw, originalURL=url)
        self.assertFalse(entry.policy_reprint)
        self.assertEqual(entry.url, url)
        self.assertIn("policy-cloud:cloud-one", entry.aliases)
        self.assertIn("10万元", entry.values["资助金额/力度"])
        with self.assertRaises(ValueError):
            list(self.collector.entries(url, raw, ""))
        other, = self.cloud(raw=raw, originalURL=url, name=self.title + "（第二批）")
        self.assertTrue(other.policy_reprint)
        self.assertFalse(other.aliases)

    def test_incremental_404_backoff_requires_a_copy_and_full_scan_retries(self):
        self.ctx.dry_run = False
        self.ctx.active = Mock()
        self.ctx.mode = "incremental"
        self.collector.snapshot(self.url, "gone", b"missing", "text/html", 404)
        with patch.object(self.collector, "fetch", return_value=self.raw) as fetch:
            entry, = self.collector.cloud_entries(self.item, "application")
            self.assertTrue(entry.policy_reprint)
            fetch.assert_not_called()
            self.assertFalse(next(self.collector.cloud_entries(self.item | {"content": ""}, "application")).policy_reprint)
            self.ctx.mode = "full"
            self.assertFalse(next(self.collector.cloud_entries(self.item, "application")).policy_reprint)
            self.assertEqual(fetch.call_count, 2)

    def test_cloud_file_paths_preserve_names_and_exclude_images_and_duplicate_links(self):
        url = "http://single.ssme.sh.gov.cn/api/io/file/data/LOCAL_123.docx?attname=report.docx"
        files = [{"filePath": url, "fileName": "申报指南.docx", "mobileFilePath": url},
                 {"filePath": url, "fileName": "申报指南.docx"},
                 {"filePath": url.split(".docx")[0] + ".jpg", "fileName": "海报.jpg"},
                 {"url": "https://www.shpt.gov.cn/form.pdf", "name": "材料清单"},
                 {"filePath": "javascript:alert(1)", "fileName": "伪造.docx"}]
        entry, = self.collector.cloud_entries(self.item | {"attachments": files}, "application", replay_urls=set())
        self.assertEqual([a.filename for a in entry.attachments[1:]], ["申报指南.docx", "材料清单.pdf"])
        self.assertEqual(entry.attachments[1].url, url)
        self.assertTrue(all(not a.fetchable for a in entry.attachments[1:]))
        self.assertNotIn("海报", entry.values["政策摘要"])
        official, = self.cloud(attachments=files)
        self.assertEqual(official.attachments[0].content, self.raw)
        self.assertEqual([a.url for a in official.attachments[1:]], [a.url for a in entry.attachments[1:]])
        with_form = self.raw.replace(b"</article>", b'<a href="/form.pdf">form.pdf</a></article>')
        original, = self.cloud(raw=with_form, attachments=files)
        self.assertEqual([a.filename for a in original.attachments[1:]], ["form.pdf"])
        copy, = self.collector.cloud_entries(self.item | {"attachments": files, "content":
            self.item["content"] + '<a href="https://www.shpt.gov.cn/form.pdf">清单</a>'},
            "application", replay_urls=set())
        self.assertEqual([a.filename for a in copy.attachments[1:]], ["清单.pdf", "申报指南.docx"])

    def test_cloud_copy_shows_verified_files_without_reimporting_the_mirror(self):
        source = "https://shpolicy.ssme.sh.gov.cn/knowledge/#/home?code=cloud-one"
        broken = "https://single.ssme.sh.gov.cn/old.docx"
        mirror = "https://www.sast.sh.cn/new.docx"
        combined = "https://scjgj.sh.gov.cn/notice.doc"
        self.ctx.config["attachment_mirrors"] = {broken: {"url": mirror, "sha256": "1" * 64}}
        self.ctx.config["verified_attachments"] = {source: {"title": self.title, "files": [
            {"url": combined, "filename": "通知和附表.doc", "sha256": "2" * 64}]}}
        item = self.item | {"attachments": [{"url": broken, "name": "申报表.docx"}]}
        entry, = self.collector.cloud_entries(item, "application", replay_urls=set())
        raw = entry.attachments[0].content
        doc = BeautifulSoup(raw.decode(), "lxml")
        self.assertEqual([a["href"] for a in doc.select("aside a")], [mirror, combined])
        replay, = self.collector.entries(source, raw, "2030-11-02")
        self.assertEqual([f.url for f in replay.attachments[1:]], [broken, combined])

    def test_cloud_404_keeps_a_verified_snapshot_without_replacing_the_working_link(self):
        self.ctx.dry_run = False
        self.ctx.active = Mock()
        self.ctx.mode = "incremental"
        body = ("<p>本市科技创新企业可申报项目补贴，申请单位对材料的真实性负责。</p>"
                "<p>网上申报时间：11月2日至12月18日</p><p>上海市普陀区科学技术委员会</p><p>2030年11月1日</p>")
        raw = (f'<meta charset="utf-8"><h1 class="title-info">{self.title}</h1>'
               f'<div class="titles">2030-11-02</div><article class="wp_articlecontent">{body}</article>').encode()
        self.collector.snapshot(self.url, "gov", raw, "text/html", 200)
        item = self.item | {"content": body}
        with patch.object(self.collector, "fetch", side_effect=FetchError("HTTP 404", 404)):
            entry, = self.collector.cloud_entries(item, "application")
        self.assertTrue(entry.policy_reprint)
        self.assertTrue(entry.url.endswith("code=cloud-one"))
        self.assertEqual([f.role for f in entry.attachments], ["policy_reprint", "page_html"])
        self.assertEqual(entry.attachments[-1].content, raw)
        self.assertIn("快照", entry.attachments[-1].filename)
        self.collector.snapshot(self.url, "gov", b"gone", "text/html", 404)
        collector = PolicyCollector(self.ctx)
        with patch.object(collector, "fetch", side_effect=AssertionError("近期 404 不重复请求")):
            cached, = collector.cloud_entries(item, "application")
            self.assertEqual(cached.attachments, entry.attachments)
            for changed in ({"name": "关于开展其他科技创新企业扶持项目申报的通知"}, {"publishTime": "2030-10-15"},
                            {"content": body.replace("12月18日", "11月30日")}):
                other, = collector.cloud_entries(item | changed, "application")
                self.assertEqual([f.role for f in other.attachments], ["policy_reprint"])
        self.assertTrue(any(self.title in args[1] for args, _ in self.ctx.log.call_args_list))

    def test_replay_obeys_latest_original_status_and_checks_body_before_restoring(self):
        self.ctx.dry_run = False
        self.ctx.active = Mock()
        raw = self.raw.replace(b"</article>", "<p>网上申报时间：11月2日至12月18日</p></article>".encode())
        copy = self.item | {"content": "<p>网上申报时间：11月2日至11月30日</p><p>请申请企业按时提交。</p>"}
        payload = json.dumps({"data": {"respData": {"dataList": [copy]}}}).encode()
        self.collector.snapshot(self.url, "gov", raw, "text/html", 200)
        self.collector.snapshot(self.url, "gov", b"gone", "text/html", 404)
        self.collector.snapshot("https://shpolicy.ssme.sh.gov.cn/api", "cloud", payload, "application/json", 200)
        with patch.object(self.collector, "fetch", side_effect=AssertionError("重放不能联网")):
            self.collector.replay()
            self.ctx.emit.assert_called_once()
            entry = self.ctx.emit.call_args.args[0]
            self.assertTrue(entry.policy_reprint)
            self.assertEqual(entry.values["申报截止时间"], "2030-11-30")
            self.assertEqual([file.role for file in entry.attachments], ["policy_reprint"])
            self.ctx.emit.reset_mock()
            self.collector.snapshot(self.url, "gov", raw, "text/html", 200)
            self.collector.replay()
            self.ctx.emit.assert_called_once()
            self.assertEqual(self.ctx.emit.call_args.args[0].url, self.url)

    def test_snapshot_deadline_review_is_bound_to_both_versions(self):
        self.ctx.active = Mock()
        self.ctx.dry_run = False
        body = "<p>申报企业需符合本市科技创新扶持条件。</p><p>网上申报时间：11月2日至12月18日</p>"
        copy = body.replace("12月18日", "11月30日")
        raw = (f'<meta charset="utf-8"><h1 class="title-info">{self.title}</h1>'
               f'<div class="titles">2030-11-02</div><article class="wp_articlecontent">{body}</article>').encode()
        self.collector.snapshot(self.url, "gov", raw, "text/html", 200)
        self.ctx.config["ssme_cloud"]["verified_deadline_snapshots"] = {"cloud-one": {
            "original_sha256": hashlib.sha256(raw).hexdigest(), "reprint_sha256": hashlib.sha256(copy.encode()).hexdigest()}}
        with patch.object(self.collector, "fetch", side_effect=FetchError("HTTP 404", 404)):
            def read(content):
                entry, = self.collector.cloud_entries(self.item | {"content": content}, "application")
                return entry

            fixed = read(copy)
            self.assertEqual(fixed.values["申报截止时间"], "2030-12-18")
            self.assertEqual(fixed.policy_evidence["申报截止时间"]["来源"], fixed.attachments[-1].filename)
            self.assertEqual(read(copy + "<p>更正通知</p>").values["申报截止时间"], "2030-11-30")
            self.collector.snapshot(self.url, "gov", raw.replace(b"18", b"19"), "text/html", 200)
            self.assertEqual(read(copy).values["申报截止时间"], "2030-11-30")

    def test_cloud_notice_uses_the_exact_science_program_title_variant(self):
        title = "上海市科学技术委员会关于发布2026年度创新生态建设计划“国际科技合作”项目申报指南的通知"
        short = title.replace("生态建设计划", "生态计划")
        body = "<p>支持国际科技合作项目。网上申报时间为2026年5月15日至6月3日。</p><p>上海市科学技术委员会</p><p>2026年5月8日</p>"
        item = self.item | {"name": short, "publishTime": "2026-05-08", "content": body}
        raw = f'<meta charset="utf-8"><h1 class="title-info">{title}</h1><article class="wp_articlecontent">{body}</article>'.encode()
        old, = self.cloud(raw=self.raw, **item)
        current, = self.cloud(raw=raw, **item)
        self.assertFalse(current.policy_reprint)
        self.assertEqual(current.values["政策名称"], title)
        with self.db.write() as conn:
            _, old_id = upsert_entry(conn, self.ctx.source_id, old, return_id=True)
            self.assertEqual(upsert_entry(conn, self.ctx.source_id, current, return_id=True), ("updated", old_id))
        for other in [short.replace("2026", "2027"), short.replace("国际科技合作", "科技服务")]:
            mismatch, = self.cloud(raw=raw, **(item | {"name": other}))
            self.assertTrue(mismatch.policy_reprint)

    def test_combined_notice_only_covers_named_forms_while_the_checked_copy_is_intact(self):
        url = "https://shpolicy.ssme.sh.gov.cn/knowledge/#/home?code=cloud-one"
        combined = "https://www.shpt.gov.cn/forms.doc"
        broken = "http://single.ssme.sh.gov.cn/first.doc"
        data = bytes.fromhex("d0cf11e0a1b11ae1") + b"body"
        self.ctx.config["verified_attachments"] = {url: {"title": self.title, "files": [
            {"url": combined, "filename": "通知（含附表）.doc", "sha256": hashlib.sha256(data).hexdigest(),
             "includes": [broken]}]}}
        item = self.item | {"attachments": [{"url": broken, "name": "表一.doc"}]}
        entry, = self.collector.cloud_entries(item, "application", replay_urls=set())
        with self.db.write() as conn:
            _, ident = upsert_entry(conn, self.ctx.source_id, entry, return_id=True)
            stored = store_content(self.db, [data], "application/msword")
            for link, name, status in [(combined, "通知（含附表）.doc", "downloaded"), (broken, "表一.doc", "failed")]:
                conn.execute(attachments.insert().values(kind="policies", record_id=ident, role="policy_attachment",
                    identity="policy_attachment:" + link, source_url=link, filename=name, fetch_status=status,
                    **(stored if status == "downloaded" else {})))
        sheet = load_workbook(BytesIO(excel_file(self.db, None, kind="policies"))).active
        self.assertEqual(sheet["L2"].value, "通知（含附表）.doc")
        self.assertNotIn("有附件未取得", sheet["Y2"].value or "")
        path, _ = bundle_file(self.db, None, scope="policies")
        self.addCleanup(path.unlink, missing_ok=True)
        with ZipFile(path) as package:
            self.assertNotIn(broken, package.read("manifest.csv").decode("utf-8-sig"))
        (self.db.attachment_root / stored["relative_path"]).write_bytes(b"corrupt")
        sheet = load_workbook(BytesIO(excel_file(self.db, None, kind="policies"))).active
        self.assertIn("表一.doc（未取得）", sheet["L2"].value)
        self.assertIn("有附件未取得", sheet["Y2"].value)

    def test_verified_original_pdf_is_not_a_second_application_form(self):
        source = "https://shpolicy.ssme.sh.gov.cn/knowledge/#/home?code=cloud-one"
        pdf = "https://sheitc.sh.gov.cn/notice.pdf"
        data = b"%PDF-1.4\n%%EOF"
        self.ctx.config["verified_attachments"] = {source: {"title": self.title, "files": [
            {"url": pdf, "filename": "通知原文.pdf", "sha256": hashlib.sha256(data).hexdigest(), "original": True}]}}
        entry, = self.collector.cloud_entries(self.item, "application", replay_urls=set())
        with self.db.write() as conn:
            _, ident = upsert_entry(conn, self.ctx.source_id, entry, return_id=True)
            stored = store_content(self.db, [data], "application/pdf")
            conn.execute(attachments.insert().values(kind="policies", record_id=ident, role="policy_attachment",
                identity="policy_attachment:" + pdf, source_url=pdf, filename="通知原文.pdf", fetch_status="downloaded",
                **stored))
        sheet = load_workbook(BytesIO(excel_file(self.db, None, kind="policies"))).active
        self.assertEqual((sheet["K2"].value, sheet["L2"].value), ("通知原文.pdf", "无"))
        path, _ = bundle_file(self.db, None, scope="policies")
        self.addCleanup(path.unlink, missing_ok=True)
        with ZipFile(path) as package:
            self.assertIn("policy_original", package.read("manifest.csv").decode("utf-8-sig"))
        self.ctx.config["verified_attachments"][source]["files"][0]["sha256"] = "b" * 64
        sheet = load_workbook(BytesIO(excel_file(self.db, None, kind="policies"))).active
        self.assertNotEqual(sheet["K2"].value, "通知原文.pdf")
        path, _ = bundle_file(self.db, None, scope="policies")
        self.addCleanup(path.unlink, missing_ok=True)
        with ZipFile(path) as package:
            bundled = load_workbook(BytesIO(package.read("华东师大扶持政策.xlsx"))).active
            self.assertEqual(sheet["K2"].value, bundled["K2"].value)
            self.assertNotIn("通知原文.pdf", [Path(n).name for n in package.namelist()])

    def test_verified_qr_mirror_is_pinned_without_allowing_the_whole_host(self):
        matches = [(url, file) for url, file in self.ctx.config["attachment_mirrors"].items()
                   if "LOCAL_20260919010530" in url and "ncstatic.clewm.net" in file["url"]]
        self.assertEqual({Path(f["url"]).suffix for _, f in matches}, {".docx", ".pdf", ".xlsx"})
        self.assertNotIn("ncstatic.clewm.net", self.db.config["attachments"]["source_hosts"][self.ctx.source_id])
        self.ctx.active = Mock()
        self.ctx.options["download_attachments"] = True
        with self.db.write() as conn:
            _, ident = upsert_entry(conn, self.ctx.source_id, Entry("policies", self.url, {"政策名称": self.title},
                                                                  self.url), return_id=True)
        for url, mirror in matches:
            with patch("app.attachments.fetch_original", side_effect=ValueError("校验失败")) as fetch:
                register_original(self.db, "policies", ident, Original("policy_attachment", url, "申报材料"), self.ctx)
                self.assertEqual(fetch.call_args.args[1].expected_sha256, mirror["sha256"])
                self.assertEqual(fetch.call_args.kwargs["expected_sha256"], mirror["sha256"])

    def test_qr_hint_only_resolves_for_all_the_pages_verified_mirrors(self):
        data = b"%PDF-1.4\n%%EOF"
        source, pinned = "https://mp.weixin.qq.com/s/testing", "https://ncstatic.clewm.net/file.pdf"
        origin = "http://single.ssme.sh.gov.cn/file.pdf"
        self.ctx.config["attachment_mirrors"] = {origin: {
            "url": pinned, "sha256": hashlib.sha256(data).hexdigest(), "qr_page": source}}
        entry = Entry("policies", source, {"政策名称": self.title, "政策附件": "见原文附件清单（二维码）"}, source)
        with self.db.write() as conn:
            _, ident = upsert_entry(conn, self.ctx.source_id, entry, return_id=True)
            stored = store_content(self.db, [data], "application/pdf")
            conn.execute(attachments.insert().values(kind="policies", record_id=ident, role="policy_attachment",
                identity="policy_attachment:" + origin, source_url=pinned, filename="申报书.pdf", fetch_status="downloaded",
                **stored))

        def index():
            path, _ = bundle_file(self.db, None, scope="policies")
            self.addCleanup(path.unlink, missing_ok=True)
            with ZipFile(path) as package:
                return package.read("manifest.csv").decode("utf-8-sig")

        self.assertNotIn("attachment_hint", index())
        def exported_names():
            return load_workbook(BytesIO(excel_file(self.db, None, kind="policies"))).active["L2"].value

        self.assertEqual(exported_names(), "申报书.pdf")
        (self.db.attachment_root / stored["relative_path"]).write_bytes(b"changed")
        self.assertIn("attachment_hint", index())
        self.assertEqual(exported_names(), "申报书.pdf（未取得）")

    def test_cloud_verified_page_needs_a_matching_title(self):
        corrected = "https://www.shpt.gov.cn/notice.html"
        self.collector.config["ssme_cloud"]["verified_originals"] = {"cloud-one": corrected}
        with patch.object(self.collector, "fetch", return_value=self.raw) as fetch:
            entry, = self.collector.cloud_entries(self.item, "application")
            self.assertEqual(entry.url, corrected)
            fetch.assert_called_once_with(corrected, cache_response=True)
        mismatch, = self.cloud(raw=self.raw.replace(self.title.encode(), "其他项目申报通知".encode()))
        self.assertTrue(mismatch.policy_reprint)

    def test_incremental_cloud_restores_only_missing_documents_for_existing_copy(self):
        self.ctx.dry_run = False
        self.ctx.active = Mock()
        self.ctx.options["download_attachments"] = True
        old, = self.collector.cloud_entries(self.item, "application", replay_urls=set())
        with self.db.write() as conn:
            upsert_entry(conn, self.ctx.source_id, old)
        cfg = self.collector.config["ssme_cloud"]
        target = "http://single.ssme.sh.gov.cn/files/abc.docx"
        item = self.item | {"attachments": [{"filePath": target, "fileName": "项目申请表.docx"}]}
        def page(items):
            return json.dumps({"data": {"respData": {"dataList": items}}}).encode()

        self.collector.snapshot(cfg["url"], "old", page([item, item | {"code": "other"}]), "application/json", 200)
        self.collector.snapshot(cfg["url"], "old", page([]), "application/json", 200)
        with patch.object(self.collector, "fetch", return_value=page([])):
            self.collector.collect_ssme_cloud(cfg)
        self.ctx.emit.assert_called_once()
        recovered = self.ctx.emit.call_args.args[0]
        self.assertEqual(recovered.key, old.key)
        document, = recovered.attachments
        self.assertEqual(document.url, target)
        self.assertTrue(document.fetchable)
        with self.db.write() as conn:
            upsert_entry(conn, self.ctx.source_id, recovered)
            saved = conn.scalar(select(records["policies"].c["values"]))
        self.assertEqual(saved["政策摘要"], old.values["政策摘要"])
        self.assertEqual(saved["政策附件"], "项目申请表.docx")

    def test_summary_uses_substantive_plan_instead_of_notice_cover(self):
        from app.collectors.policies import build_summary
        cover = "《上海市推动中小企业高质量发展行动方案》已经市政府同意，现印发给你们，请认真按照执行。"
        body = "为推动中小企业高质量发展，支持中小企业在要素获取、市场准入、生产经营方面享有平等权利。"
        self.assertEqual(build_summary("", [cover, "上海市人民政府办公厅", body], self.title), body)
        self.assertEqual(build_summary("", [cover], self.title), cover)
        plan = "上海市强化跨部门协同管理 推进知识产权全链条高质量发展行动方案"
        self.assertEqual(build_summary("", [plan, body], f"关于印发《{plan}》的通知"), body)

    def test_policy_portal_title_metadata_and_separate_file_panels(self):
        for host, extra, panel, filename in (
            ("sipa.sh.gov.cn", '<small id="ivs_date">时间：2030-11-02</small>',
             '<div class="be-relevant"><a href="/forms/1.docx">项目申报书.docx</a></div>', "项目申报书.docx"),
            ("www.shanghai.gov.cn", '<p>印发日期：2030-11-02</p><div class="zihao">字号：大 中 小</div>',
             '<ul class="gaoj-list"><li><a href="/cmsres/2.doc">申报指南</a></li></ul>', "申报指南.doc"),
            ("sww.sh.gov.cn", '<i><em id="myList"><a>办事入口</a></em></i>',
             """<div class="pdf-cover"><div class="download" onclick="window.open('/cmsres/3.pdf')">文件下载</div>
             <div class="download" onclick="window.open('https://example.com/unrelated.pdf')">下载</div>
             <div class="download" onclick="run('/cmsres/4.pdf')">下载</div></div>""", self.title + ".pdf"),
        ):
            with self.subTest(host=host):
                raw = (f'<meta charset="utf-8"><div id="ivs_title">{self.title}{extra}</div>'
                       '<div id="ivs_content">上海市扶持科技创新项目，申报企业须提交完整的申请文件及相关证明材料。</div>'
                       + panel).encode()
                url = f"https://{host}/20301102/test.html"
                entry, = self.cloud(raw=raw, originalURL=url)
                self.assertEqual(entry.url, url)
                self.assertEqual([a.filename for a in entry.attachments[1:]], [filename])

    def test_verified_portal_attachments_update_the_previous_disputed_copy(self):
        old, = self.cloud(raw=self.raw.replace(self.title.encode(), "其他申报通知".encode()), publishTime="2030-11-01")
        current, = self.cloud()
        with self.db.write() as conn:
            _, old_id = upsert_entry(conn, self.ctx.source_id, old, return_id=True)
            result, current_id = upsert_entry(conn, self.ctx.source_id, current, return_id=True)
            self.assertEqual((result, current_id), ("updated", old_id))

    def test_verified_portal_recognizes_disputed_copy_after_cloud_url_changed(self):
        old, = self.cloud(raw=self.raw.replace(self.title.encode(), "其他申报通知".encode()), publishTime="2030-11-01")
        current, = self.cloud()
        table = records["policies"]
        with self.db.write() as conn:
            _, old_id = upsert_entry(conn, self.ctx.source_id, old, return_id=True)
            conn.execute(table.update().where(table.c.id == old_id).values(
                source_url=old.url.replace("cloud-one", "cloud-two")))
            result, current_id = upsert_entry(conn, self.ctx.source_id, current, return_id=True)
            self.assertEqual((result, current_id), ("updated", old_id))

    def test_policy_archives_wps_and_checks_binary_signature(self):
        from app.attachments import TYPES, check_signature

        raw = self.raw.replace(b"</article>", '<a href="/file.wps">名单.wps</a></article>'.encode())
        entry, = self.cloud(raw=raw)
        self.assertEqual(entry.attachments[1].filename, "名单.wps")
        self.assertTrue(check_signature(TYPES[".wps"], bytes.fromhex("d0cf11e0a1b11ae1")))
        self.assertFalse(check_signature(TYPES[".wps"], b"<html>error"))

    def test_sheitc_published_layout_uses_official_body_date_and_attachment(self):
        url = "https://www.sheitc.sh.gov.cn/cyfz/20301102/policy.html"
        official = (f'<meta charset="utf-8"><div class="secondary-wrap"><div class="sw-left">'
                    f'<div class="text-tit"><div class="flex-tit">{self.title}</div>'
                    '<span id="ivs_date">发布日期：2030-11-01</span></div><div class="text-main fs-2">'
                    '<p>本次支持在本区依法设立、信用良好且符合相关申报资格的科技型企业，给予最高10万元补助。</p>'
                    '<a href="form.docx">项目申请表</a></div></div></div>').encode()
        entry, = self.cloud(raw=official, originalURL=url)
        self.assertEqual(entry.url, url)
        self.assertEqual(entry.evidence_date, "2030-11-01")
        self.assertIn("10万元", entry.values["资助金额/力度"])
        self.assertEqual(entry.attachments[0].content, official)
        self.assertEqual(entry.attachments[1].filename, "项目申请表.docx")

    def test_same_official_policy_ignores_portal_footers_and_preserves_the_joint_signature_date(self):
        body = ("<p>各单位请按本通知办理，并对照正文列明的支持措施和办理要求开展相关工作。</p>"
                "<p>上海市经济和信息化委员会</p><p>上海市发展和改革委员会</p><p>2026年10月21日</p>"
                "<p>产业行动方案</p><p>加快科技成果转化，支持符合条件的中小企业开展研发创新并提升核心竞争力。</p>"
                "<p>加强重点企业服务，完善产业链对接和项目管理，提升申报流程透明度和服务保障质量。</p>"
                "<p>各有关单位应按职责分工组织实施，重大情况及时报告，推动形成协同创新机制。</p>")
        city = (f'<meta charset="utf-8"><h1>{self.title}</h1><article>{body}</article>').encode()
        agency = (f'<meta charset="utf-8"><div class="secondary-wrap"><div class="text-tit">'
                  f'<span class="flex-tit">{self.title}</span></div><div class="text-main">{body}'
                  '<div class="Message-consultation"><p>只接收对该政策性文件的相关咨询。</p></div>'
                  '<div class="tac"><a class="back" href="/">[返回]</a></div></div></div>').encode()
        first, = self.collector.entries("https://jrj.sh.gov.cn/notice.html", city, "2026-10-28")
        second, = self.collector.entries("https://www.sheitc.sh.gov.cn/notice.html", agency, "2026-10-26")
        self.assertEqual(first.evidence_date, "2026-10-21")
        self.assertEqual(second.evidence_date, first.evidence_date)
        self.assertTrue(any(x.startswith("policy-body:") and x in second.aliases for x in first.aliases))
        with self.db.write() as conn:
            upsert_entry(conn, "shanghai_policies", first)
            upsert_entry(conn, "shanghai_policies", second)
            self.assertEqual(len(conn.execute(select(records["policies"])).all()), 1)

    def test_policy_downloads_outside_body_use_document_boxes_only(self):
        link = '<a href="/cmsres/document.pdf" title="政策原件.pdf">点击查看</a>'
        layouts = {
            "rsj.sh.gov.cn": ('<div id="main"><div class="col-md-3">{}</div></div>', link),
            "www.sheitc.sh.gov.cn": ('<div class="secondary-wrap"><div class="pdf-cover"><div class="wjxz">{}</div></div></div>', link),
            "fgw.sh.gov.cn": ('<div class="pdf-box"><div class="pdf-content">{}</div></div>',
                               link.replace("<a ", '<a class="Gover-file0301" ')),
            "www.shpt.gov.cn": ('<div class="pdf-box"><div class="pdf-content">{}</div></div>',
                                 link.replace("<a ", '<a class="Gover-file0301" ')),
            "jrj.sh.gov.cn": ('<ul id="xgfj"><li>{}</li></ul>', link),
            "jtw.sh.gov.cn": ('<div class="xgfj-upload"><div class="xgfj-upload-btn">{}</div></div>', link),
        }
        for host, (box, document) in layouts.items():
            with self.subTest(host=host):
                url = f"https://{host}/notice.html"
                outside = '<aside><a href="/different-policy.pdf">关联政策</a></aside>'
                foreign = document.replace("/cmsres/document.pdf", "https://example.org/unrelated.pdf")
                raw = self.raw + (outside + box.format(document + document + foreign)).encode()
                entry, = self.collector.entries(url, raw, "2030-11-02")
                page, attachment = entry.attachments
                self.assertEqual(page.role, "page_html")
                self.assertEqual(attachment.url, f"https://{host}/cmsres/document.pdf")
                self.assertIn("政策原件.pdf", attachment.filename)

    def test_an_archived_file_does_not_hide_the_qr_attachment_hint(self):
        raw = self.raw.replace(b"</article>",
            '<p>请扫码下载附件。</p><a href="/document.pdf">政策原件.pdf</a></article>'.encode())
        entry, = self.collector.entries(self.url, raw, "2030-11-02")
        self.assertEqual(entry.values["政策附件"], "政策原件.pdf、见原文附件清单（二维码）")

    def test_official_probe_saves_a_replayable_snapshot(self):
        with patch.object(self.collector, "fetch", return_value=self.raw) as fetch:
            list(self.collector.cloud_entries(self.item, "application"))
        fetch.assert_called_once_with(self.url, cache_response=True)

    def test_official_body_is_used_when_cloud_content_is_empty(self):
        entry, = self.cloud(content="")
        self.assertIn("10万元", entry.values["资助金额/力度"])

    def test_403_falls_back_to_cloud_and_records_the_status(self):
        with patch.object(self.collector, "fetch", side_effect=FetchError("HTTP 403", 403)):
            entry, = self.collector.cloud_entries(self.item, "application")
        self.assertIn("cloud-one", entry.url)
        self.assertIn("3万元", entry.values["资助金额/力度"])
        self.assertTrue(any("HTTP 403" in call.args[1] for call in self.ctx.log.call_args_list))

    def test_broken_official_layout_preserves_cloud_fallback(self):
        entry, = self.cloud(raw=b"<html><title>service unavailable</title></html>")
        self.assertIn("3万元", entry.values["资助金额/力度"])
        self.assertIn("cloud-one", entry.url)
        self.assertEqual(entry.values["状态"], REPRINT_STATUS)
        self.assertIn("企业服务云转载", entry.values["来源"])
        self.assertEqual(entry.attachments[0].role, "policy_reprint")
        self.assertIn(self.url, entry.attachments[0].content.decode())
        self.ctx.log.assert_called()

    def test_reprint_evidence_contains_text_without_active_markup(self):
        entry, = self.cloud(raw=b"<html><title>service unavailable</title></html>", content=(
            '<p>本次扶持科技企业，给予最高3万元补助。</p>'
            '<script>document.title="external"</script><img src="https://example.org/pixel.gif" onload="alert(1)">'))
        html = entry.attachments[0].content.decode()
        self.assertIn("最高3万元", html)
        self.assertNotIn("<script", html)
        self.assertNotIn("pixel.gif", html)

    def test_mismatched_official_title_uses_the_cloud_source_identifier(self):
        entry, = self.cloud(raw=self.raw.replace(self.title.encode(), "另一份完全不同的政策通知".encode()))
        self.assertIn("cloud-one", entry.url)
        self.assertIn("3万元", entry.values["资助金额/力度"])
        self.assertFalse(entry.aliases)

    def test_mismatched_title_is_archived_separately_from_a_verified_official_record(self):
        official, = self.cloud()
        with self.db.write() as conn:
            upsert_entry(conn, "shanghai_policies", official)
            fallback, = self.collector.cloud_entries(self.item, "application", replay_urls=set())
            upsert_entry(conn, "shanghai_policies", fallback)
        mismatched, = self.cloud(raw=self.raw.replace(self.title.encode(), "另一份完全不同的政策通知".encode()))
        with self.db.write() as conn:
            self.assertEqual(upsert_entry(conn, "shanghai_policies", mismatched), "inserted")
            table = records["policies"]
            entries = dict(conn.execute(select(table.c.source_url, table.c["values"])).all())
        self.assertEqual(entries[official.url]["状态"], "已采集")
        self.assertEqual(entries[mismatched.url]["状态"], REPRINT_STATUS)

    def test_identical_disputed_reprints_share_only_a_copy_key_for_the_same_document(self):
        original_id = "ca10d092176d4e85a6c7ff181701513d"
        office = f"https://www.shanghai.gov.cn/nw12344/20301102/{original_id}.html"
        search = f"https://www.shanghai.gov.cn/gwk/search/content/{original_id}"
        raw = self.raw.replace(self.title.encode(), "另一份完全不同的政策通知".encode())
        content = "<p>申报企业须在上海市注册并提供完整的研发项目材料及真实经营数据。</p>" * 5
        first, = self.cloud(raw=raw, originalURL=office, code="first", content=content)
        second, = self.cloud(raw=raw, originalURL=search, code="second", content=content)
        revised, = self.cloud(raw=raw, originalURL=search, code="third", content=content.replace("上海市", "普陀区"))
        self.assertEqual(first.aliases, second.aliases)
        self.assertTrue(first.aliases[0].startswith("policy-reprint-copy:"))
        self.assertNotEqual(first.aliases, revised.aliases)
        with self.db.write() as conn:
            upsert_entry(conn, "shanghai_policies", first)
            upsert_entry(conn, "shanghai_policies", second)
            self.assertEqual(len(conn.execute(select(records["policies"])).all()), 1)
            self.assertEqual(upsert_entry(conn, "shanghai_policies", revised), "inserted")

    def test_newly_verified_official_content_clears_unsupported_reprint_fields(self):
        reprint, = self.collector.cloud_entries(self.item, "application", replay_urls=set())
        self.assertIn("3万元", reprint.values["资助金额/力度"])
        official, = self.cloud(raw=self.raw.replace("，给予最高10万元补助".encode(), "，具体条件请查看申报要求".encode()))
        self.assertFalse(official.values["资助金额/力度"])
        with self.db.write() as conn:
            upsert_entry(conn, "shanghai_policies", reprint)
            upsert_entry(conn, "shanghai_policies", official)
            row = conn.execute(select(records["policies"])).mappings().one()
        self.assertEqual(row["source_url"], self.url)
        self.assertFalse(row["values"]["资助金额/力度"])

    def test_same_cloud_copy_reuses_record_when_original_link_status_changes(self):
        disputed, = self.cloud(raw=self.raw.replace(self.title.encode(), "另一份完全不同的政策通知".encode()))
        fallback, = self.collector.cloud_entries(self.item, "application", replay_urls=set())
        self.assertNotEqual(disputed.key, fallback.key)
        with self.db.write() as conn:
            _, record_id = upsert_entry(conn, "shanghai_policies", disputed, return_id=True)
            result, reopened_id = upsert_entry(conn, "shanghai_policies", fallback, return_id=True)
            self.assertNotEqual(result, "inserted")
            self.assertEqual(record_id, reopened_id)
            self.assertEqual(len(conn.execute(select(records["policies"].c.id)).all()), 1)

    def test_reprint_does_not_set_policy_validity_for_expired_course(self):
        course_url = "https://kjy.ecnu.edu.cn/course.htm"
        common = {"政策名称": "创业课程报名通知", "政策类型": "创业创新活动", "申报截止时间": "2025-12-10"}
        official = Entry("policies", course_url, common, course_url, aliases=("course",))
        copy = Entry("policies", "course-copy", common | {"政策有效性": "结束"}, "https://shpolicy.ssme.sh.gov.cn/course",
                     aliases=("course",), policy_reprint=True)
        with self.db.write() as conn:
            upsert_entry(conn, "shanghai_policies", official)
            upsert_entry(conn, "shanghai_policies", copy)
            values = conn.scalar(select(records["policies"].c["values"]))
            self.assertIsNone(values.get("政策有效性"))
            self.assertEqual(values["申报截止时间"], "2025-12-10")

    def test_mismatched_title_without_a_cloud_identifier_is_rejected(self):
        with self.assertRaises(ValueError):
            self.cloud(raw=self.raw.replace(self.title.encode(), "另一份完全不同的政策通知".encode()), code=None)

    def test_replay_never_replaces_the_official_snapshot_with_a_cloud_copy(self):
        payload = json.dumps({"data": {"respData": {"dataList": [self.item]}}}).encode()
        pages = [(self.url, self.url, self.raw)]
        with patch.object(NoticeCollector, "replay"), \
             patch.object(self.collector, "cached", side_effect=lambda mime, **_: pages if mime == "text/html" else [("https://shpolicy.ssme.sh.gov.cn/api", payload)]), \
             patch.object(self.collector, "fetch", side_effect=AssertionError("不应请求网络")):
            self.collector.replay()
        entry = self.ctx.emit.call_args.args[0]
        self.assertEqual(entry.url, self.url)
        self.assertIn("互联网+", entry.values["资助金额/力度"])
        self.assertEqual(entry.attachments[0].content, self.raw)
        self.assertTrue(all(not original.fetchable for original in entry.attachments))

    def test_signed_official_title_recovers_the_same_disputed_cloud_copy_on_replay(self):
        issuer = "上海市普陀区人民政府办公室"
        url = "https://www.shpt.gov.cn/zhengwu/2030/111/123456.html"
        content = ("<p>支持互联网+旅游企业开展创新研发，给予最高10万元补贴。</p>" * 5
                   + f"<p>{issuer}</p><p>2030年11月1日</p>")
        item = self.item | {"originalURL": url, "content": content.replace("互联网+", "互联网 ")}
        raw = (f'<meta charset="utf-8"><h1 class="title-info">{issuer}{self.title}</h1>'
               f'<article class="wp_articlecontent">{content}</article>').encode()
        disputed, = self.cloud(raw=self.raw.replace(self.title.encode(), "其他项目申报通知".encode()), **item)
        with self.db.write() as conn:
            _, prior_id = upsert_entry(conn, self.ctx.source_id, disputed, return_id=True)

        def save(entry):
            with self.db.write() as conn:
                upsert_entry(conn, self.ctx.source_id, entry)

        self.ctx.emit.side_effect = save
        payload = json.dumps({"data": {"respData": {"dataList": [item]}}}).encode()
        self.ctx.dry_run = False
        self.ctx.active = Mock()
        self.collector.snapshot(url, "official", raw, "text/html", 200)
        self.collector.snapshot("https://shpolicy.ssme.sh.gov.cn/api", "cloud", payload, "application/json", 200)
        self.collector.replay()
        self.ctx.failure.assert_not_called()
        with self.db.engine.connect() as conn:
            row = conn.execute(select(records["policies"])).mappings().one()
        self.assertEqual((row["id"], row["source_url"]), (prior_id, url))
        self.assertEqual(row["values"]["政策名称"], issuer + self.title)
        self.assertEqual(row["values"]["政策发布时间"], "2030-11-01")
        for changed in (raw.replace(b"10", b"20"), raw.replace(issuer.encode(), "上海市科学技术委员会".encode(), 1)):
            with self.subTest(changed=changed):
                other, = self.cloud(raw=changed, **item)
                self.assertTrue(other.policy_reprint)
                self.assertNotIn(url, other.aliases)

    def test_wechat_replay_uses_latest_page_with_manual_source_authorization(self):
        url = "https://mp.weixin.qq.com/s/learning-notice"
        raw = ('<meta charset="utf-8"><h1 id="activity-name">创业培训班开班通知</h1>'
               '<a id="js_name">实验室公众号</a><div id="js_content"><p>报名截止时间：2031年1月20日。</p></div>').encode()
        self.ctx.dry_run = False
        self.ctx.active = Mock()
        self.collector.snapshot(url, "manual", raw, WECHAT_IMPORT_TYPE, 200)
        self.collector.snapshot(url, "latest", raw.replace("1月20日".encode(), "1月22日".encode()), "text/html", 200)
        self.collector.replay()
        self.ctx.emit.assert_called_once()
        entry = self.ctx.emit.call_args.args[0]
        self.assertEqual(entry.values["申报截止时间"], "2031-01-22")
        self.assertEqual(entry.values["发布部门"], "实验室公众号微信公众号")

    def test_cloud_redirect_replay_prefers_newer_direct_snapshot_of_the_same_page(self):
        final = "https://www.shpt.gov.cn/zhengwu/relocated/page.html"
        latest = self.raw.replace(b"10", b"20")
        pages = [(final, final, latest), (final, self.url, self.raw)]
        payload = json.dumps({"data": {"respData": {"dataList": [self.item]}}}).encode()
        with patch.object(self.collector, "cached", side_effect=lambda mime, **_: (
                pages if mime == "text/html" else [("https://shpolicy.ssme.sh.gov.cn/api", payload)])):
            self.collector.replay()
        self.ctx.failure.assert_not_called()
        self.ctx.emit.assert_called_once()
        entry = self.ctx.emit.call_args.args[0]
        self.assertEqual(entry.url, final)
        self.assertIn("20万元", entry.values["资助金额/力度"])
        self.assertEqual(entry.attachments[0].content, latest)

    def test_cloud_redirect_uses_final_attachment_base_on_collection_and_replay(self):
        final = "https://www.shpt.gov.cn/zhengwu/relocated/page.html"
        raw = self.raw.replace(b"</article>", b'<a href="form.pdf">PDF</a></article>')

        def fetch(*args, **kwargs):
            self.collector.response_url = final
            return raw

        with patch.object(self.collector, "fetch", side_effect=fetch):
            live, = self.collector.cloud_entries(self.item, "application")
        self.assertIn(self.url, live.aliases)
        self.assertEqual(live.url, final)
        self.assertEqual(live.attachments[1].url, "https://www.shpt.gov.cn/zhengwu/relocated/form.pdf")
        replay, = self.collector.cloud_entries(self.item, "application", replay_urls=set(), replay_pages={self.url: (final, raw)})
        self.assertEqual(replay.values, live.values)
        self.assertEqual(replay.attachments[1].url, live.attachments[1].url)

    def test_archived_document_looks_up_only_the_current_policy(self):
        attachment = Original("policy_attachment", self.url + "/shared.pdf", "政策.pdf")
        older = Entry("policies", "older", {"政策名称": "旧政策"}, self.url + "?old=1")
        newer = Entry("policies", "newer", {"政策名称": "新政策"}, self.url)
        identity = f"{attachment.role}:{attachment.url}"
        with self.db.write() as conn:
            _, old_id = upsert_entry(conn, "shanghai_policies", older, return_id=True)
            _, new_id = upsert_entry(conn, "shanghai_policies", newer, return_id=True)
            meta = store_content(self.db, [b"%PDF-1.4\n%%EOF\n"], "application/pdf")
            for record_id, status, stored in ((old_id, "downloaded", meta), (new_id, "failed", {})):
                conn.execute(attachments.insert().values(kind="policies", record_id=record_id, identity=identity,
                    filename=attachment.filename, source_url=attachment.url, role=attachment.role, fetch_status=status, **stored))
        self.assertIsNotNone(self.collector.archived_document(older, attachment))
        self.assertIsNone(self.collector.archived_document(newer, attachment))
        (self.db.attachment_root / meta["relative_path"]).write_bytes(b"%PDF-1.5\n%%EOF\n")
        self.assertIsNone(self.collector.archived_document(older, attachment))

    def test_replay_can_still_use_json_when_no_official_snapshot_exists(self):
        entry, = self.collector.cloud_entries(self.item, "application", replay_urls=set(), replay_pages={})
        self.assertIn("cloud-one", entry.url)
        self.assertIn("3万元", entry.values["资助金额/力度"])

    def test_plain_navigation_does_not_change_body_or_identity(self):
        body = "<article>" + "<p>适用于本区依法设立的科技创新企业，支持符合条件的企业申报项目。</p>" * 6
        clean = policy_lines(BeautifulSoup(body + "</article>", "lxml").article)
        decorated = policy_lines(BeautifulSoup(body + '<p>图解：科技扶持政策</p><p>《科技扶持政策》政策解读</p>'
                                             '<p>打印本页</p><p>关闭窗口</p><p>分享：</p></article>', "lxml").article)
        self.assertEqual(clean, decorated)
        aliases = [policy_aliases(url, self.title, lines, "2030-11-01") for url, lines in (("first", clean), ("second", decorated))]
        self.assertEqual([a for a in aliases[0] if a.startswith("policy-body:")],
                         [a for a in aliases[1] if a.startswith("policy-body:")])

    def test_actual_interpretation_responsibility_clause_is_preserved(self):
        text = "第十条 本政策由区科技主管部门负责政策解读"
        self.assertEqual(policy_lines(BeautifulSoup(f"<article><p>{text}</p></article>", "lxml").article), [text])

    def test_navigation_only_page_is_not_a_complete_policy(self):
        raw = (f'<meta charset="utf-8"><h1>{self.title}</h1><article><p>图解：科技扶持政策</p>'
               '<p>《科技扶持政策》政策解读</p><p>打印本页</p></article>').encode()
        self.assertEqual(list(self.collector.entries(self.url, raw, "2030-11-01")), [])

    def test_changed_registration_requirement_is_not_an_identical_body(self):
        common = ["项目牵头单位须具备组织科研和推动项目实施的基础，按照规定提交申请材料。"] * 8
        first = policy_aliases("one", self.title, ["项目牵头单位为上海市的法人组织。", *common], "2030-11-01")
        second = policy_aliases("two", self.title, ["项目牵头单位须为注册在上海市的法人组织。", *common], "2030-11-01")
        self.assertNotEqual([a for a in first if a.startswith("policy-body:")],
                            [a for a in second if a.startswith("policy-body:")])

    def test_project_client_uses_the_configured_request_headers(self):
        with self.collector as client:
            self.assertEqual(client.client.headers["User-Agent"], self.db.config["http"]["user_agent"])
            self.assertNotIn("python-httpx", client.client.headers["User-Agent"])

    def test_known_cloud_source_can_refresh_without_merging_a_historical_peer(self):
        item = self.item | {"content": self.item["content"] * 8}
        entry, = self.collector.cloud_entries(item, "application", replay_urls=set(), replay_pages={})
        body_alias = next(alias for alias in entry.aliases if alias.startswith("policy-body:"))
        table = records["policies"]
        with self.db.write() as conn:
            _, peer_id = upsert_entry(conn, "shanghai_policies", Entry("policies", self.url,
                {"政策名称": self.title, "政策摘要": "另一来源保留的原文摘要"}, self.url, aliases=(body_alias,)), return_id=True)
            _, own_id = upsert_entry(conn, "shanghai_policies", Entry("policies", entry.key,
                entry.values | {"状态": "待补全文"}, entry.url, aliases=(entry.key, "policy-cloud:cloud-one")), return_id=True)
            result = upsert_entry(conn, "shanghai_policies", entry)
            self.assertEqual(result, "updated")
            self.assertEqual(len(conn.execute(select(table.c.id)).all()), 2)
            self.assertEqual(conn.scalar(select(table.c["values"]).where(table.c.id == own_id))["状态"], REPRINT_STATUS)
            self.assertEqual(conn.scalar(select(table.c["values"]).where(table.c.id == peer_id))["政策摘要"], "另一来源保留的原文摘要")
            self.assertEqual(conn.scalar(select(policy_keys.c.record_id).where(policy_keys.c.key == body_alias)), peer_id)

    def test_certificate_end_date_does_not_override_policy_period(self):
        with patch("app.collectors.policies.local_date", return_value="2026-12-04"):
            lines = ["本办法自2026年1月1日起施行，有效期至2028年12月31日。", "企业认定证书有效期至2025年12月31日。"]
            self.assertEqual(policy_validity(lines, "2026-01-01", ""), "有效")

    def test_certificate_start_date_does_not_override_policy_start(self):
        with patch("app.collectors.policies.local_date", return_value="2026-12-04"):
            lines = ["本办法自2026年1月1日起施行，有效期至2028年12月31日。", "企业认定证书自2027年1月1日起生效。"]
            self.assertEqual(policy_validity(lines, "2026-01-01", ""), "有效")

    def test_certificate_period_in_following_sentence_is_not_policy_period(self):
        with patch("app.collectors.policies.local_date", return_value="2026-12-04"):
            lines = ["本办法自2026年1月1日起施行，有效期至2028年12月31日。", "企业应提交认定证书。有效期至2025年12月31日。"]
            self.assertEqual(policy_validity(lines, "2026-01-01", ""), "有效")

    def test_explicit_policy_subject_can_extend_the_previous_period(self):
        with patch("app.collectors.policies.local_date", return_value="2026-12-04"):
            lines = ["本办法自2024年1月1日起施行，有效期至2025年12月31日。", "经评估，本办法继续施行，有效期延长至2028年12月31日。"]
            self.assertEqual(policy_validity(lines, "2024-01-01", ""), "有效")

    def test_cloud_fallback_does_not_downgrade_saved_official_fields(self):
        official, = self.cloud()
        with self.db.write() as conn:
            upsert_entry(conn, "shanghai_policies", official)
        with patch.object(self.collector, "fetch", side_effect=FetchError("HTTP 403", 403)):
            fallback, = self.collector.cloud_entries(self.item | {"content": self.item["content"] * 8}, "application")
        with self.db.write() as conn:
            upsert_entry(conn, "shanghai_policies", fallback)
            row = conn.execute(select(records["policies"])).mappings().one()
            self.assertEqual(row["source_url"], self.url)
            self.assertIn("10万元", row["values"]["资助金额/力度"])
            self.assertEqual(row["values"]["状态"], "已采集")
            self.assertEqual(row["evidence_date"], "2030-11-01")
            fallback_body = next(a for a in fallback.aliases if a.startswith("policy-body:"))
            self.assertNotIn(fallback_body, conn.scalars(select(policy_keys.c.key)))

    def test_cloud_only_record_can_still_refresh_its_fields(self):
        first, = self.collector.cloud_entries(self.item, "application", replay_urls=set())
        second, = self.collector.cloud_entries(self.item | {"content": "<p>给予最高5万元补助。</p>"}, "application", replay_urls=set())
        with self.db.write() as conn:
            upsert_entry(conn, "shanghai_policies", first)
            upsert_entry(conn, "shanghai_policies", second)
            self.assertIn("5万元", conn.scalar(select(records["policies"].c["values"]))["资助金额/力度"])

    def test_reprint_does_not_shorten_an_explicit_policy_term_to_the_application_deadline(self):
        official, = self.cloud()
        official.values.update({"申报截止时间": "2026-11-30", "政策有效性": "有效"})
        official.policy_evidence["政策有效性"] = {"值": "有效", "来源": "正式通知.html",
                                              "原句": "本办法自2026年1月1日起施行，有效期至2028年12月31日。"}
        fallback, = self.collector.cloud_entries(self.item, "application", replay_urls=set())
        with patch("app.store.local_date", return_value="2026-12-14"), self.db.write() as conn:
            upsert_entry(conn, "shanghai_policies", official)
            upsert_entry(conn, "shanghai_policies", fallback)
            values = conn.scalar(select(records["policies"].c["values"]))
            self.assertEqual(values["政策有效性"], "有效")
            self.assertIn("2028年", values["_policy_evidence"]["政策有效性"]["原句"])

    def test_saved_official_deadline_can_expire_during_cloud_fallback(self):
        official, = self.cloud()
        official.values.update({"申报截止时间": "2030-11-30", "政策有效性": "有效"})
        with self.db.write() as conn:
            upsert_entry(conn, "shanghai_policies", official)
        fallback, = self.collector.cloud_entries(self.item, "application", replay_urls=set())
        with patch("app.store.local_date", return_value="2030-12-01"), self.db.write() as conn:
            upsert_entry(conn, "shanghai_policies", fallback)
            values = conn.scalar(select(records["policies"].c["values"]))
            self.assertEqual(values["政策有效性"], "结束")
            self.assertEqual(values["申报截止时间"], "2030-11-30")
            self.assertIn("10万元", values["资助金额/力度"])

    def test_cloud_fallback_can_fill_a_missing_official_field(self):
        official, = self.cloud()
        official.values["支持对象"] = None
        with self.db.write() as conn:
            upsert_entry(conn, "shanghai_policies", official)
        item = self.item | {"content": "<p>一、支持对象</p><p>本区依法注册、经营正常的科技型中小企业。</p><p>二、申报流程</p><p>线上申报。</p>"}
        fallback, = self.collector.cloud_entries(item, "application", replay_urls=set())
        with self.db.write() as conn:
            upsert_entry(conn, "shanghai_policies", fallback)
            row = conn.execute(select(records["policies"])).mappings().one()
            self.assertIn("科技型中小企业", row["values"]["支持对象"])
            self.assertIn("10万元", row["values"]["资助金额/力度"])
            self.assertEqual(row["source_url"], self.url)
