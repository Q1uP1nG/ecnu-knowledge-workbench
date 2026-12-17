import gzip
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

from sqlalchemy import select

from app.collectors.notices import NoticeCollector
from app.collectors.policies import PolicyCollector, cutoff, extract_support_tags, publisher
from app.db import Database, digest, now, records, snapshots
from app.runner import RunManager


class PolicyCompleteness(TestCase):
    def setUp(self):
        directory = self.enterContext(TemporaryDirectory())
        self.db = Database(Path(directory) / "complete.sqlite3")
        self.addCleanup(self.db.engine.dispose)
        self.db.initialize()
        self.ctx = SimpleNamespace(db=self.db, options={}, source_id="shanghai_policies",
                                   config=self.db.config["sources"]["shanghai_policies"],
                                   emit=Mock(), heartbeat=Mock(), failure=Mock(), log=Mock(), partial=False)
        self.collector = PolicyCollector(self.ctx)

    def item(self, **overrides):
        return {"code": "cloud-one", "name": "科技创新项目申报通知", "publishTime": "2026-11-01",
                "newsCategory": "申报通知", "department": "普陀区文化和旅游局",
                "content": "<p>申报截止时间为2026年12月20日。</p>", **overrides}

    def payload(self, items, total=None):
        return json.dumps({"data": {"respData": {"dataList": items, "total": total}}}).encode()

    def cloud(self, items, **overrides):
        config = {"url": "https://shpolicy.ssme.sh.gov.cn/test", "categories": ["申报通知"],
                  "areas": ["上海市"], "max_pages": 1, **overrides}
        with patch.object(self.collector, "fetch", return_value=self.payload(items, overrides.get("total"))):
            self.collector.collect_ssme_cloud(config)

    def test_labelled_online_window_is_not_lost(self):
        lines = ["三、受理时间、地点", "1.受理时间：", "线上申报：2026年9月1日至9月18日",
                 "纸质材料提交：2026年9月21日至9月25日"]
        self.assertEqual(cutoff(lines, "2026-09-01", "项目申报通知"), "2026-09-18")

    def test_paper_only_window_is_a_deadline(self):
        self.assertEqual(cutoff(["纸质材料提交：2026年9月21日至9月25日"], "2026-09-01"), "2026-09-25")

    def test_comma_between_before_date_and_submission_does_not_hide_cutoff(self):
        line = "请于2026年9月30日前，向所在区主管部门提交申报材料电子版。同一单位不得通过多个渠道重复申报。"
        self.assertEqual(cutoff([line], "2026-09-01", "人工智能服务商征集通知"), "2026-09-30")

    def test_eligibility_registration_window_is_not_an_application_window(self):
        self.assertEqual(cutoff(["申报对象：2025年1月1日至2025年12月31日注册的企业。"], "2026-09-01"), "")

    def test_specific_object_section_precedes_broad_industry_scope(self):
        lines = ["一、支持范围", "文化、设计和软件等行业。", "（一）产业研究", "研究项目目录一。",
                 "二、申报对象", "本市依法注册的独立法人企业。", "三、申报流程", "提交申请材料。"]
        self.assertEqual(extract_support_tags(lines), "本市依法注册的独立法人企业。")

    def test_object_and_funding_caption_is_not_returned_as_object_value(self):
        lines = ["一、申报对象和扶持标准", "支持依法设立、信用记录良好的法人或非法人组织。", "二、申报方式", "网上提交。"]
        self.assertEqual(extract_support_tags(lines), "支持依法设立、信用记录良好的法人或非法人组织。")

    def test_sibling_beneficiary_types_are_kept_together(self):
        lines = ["二、申报要求", "（一）服务商申报条件。申报单位须是在境内注册的法人组织。",
                 "（二）服务团申报条件。应由一家服务商牵头、至少两家成员联合参与。", "三、申报方式", "网上申报。"]
        result = extract_support_tags(lines)
        self.assertIn("服务商申报条件", result)
        self.assertIn("服务团申报条件", result)
        self.assertNotIn("网上申报", result)

    def test_joint_title_keeps_an_unlisted_long_agency_name(self):
        title = "上海市商务委员会上海市人民政府外事办公室关于印发产业发展行动方案的通知"
        self.assertEqual(publisher([], title), "上海市商务委员会、上海市人民政府外事办公室")

    def test_partial_signature_is_completed_from_an_explicit_joint_title(self):
        title = "上海市商务委员会中共上海市委宣传部上海市文化和旅游局上海市人民政府外事办公室印发产业行动方案的通知"
        signed = ["上海市文化和旅游局", "上海市人民政府外事办公室", "2026年6月2日"]
        self.assertEqual(publisher(signed, title), "上海市商务委员会、中共上海市委宣传部、上海市文化和旅游局、上海市人民政府外事办公室")

    def test_single_publisher_title_does_not_override_a_conflicting_body_signature(self):
        self.assertEqual(publisher(["普陀区财政局", "2026年6月2日"], "普陀区科学技术委员会关于相关政策的通知"), "普陀区财政局")

    def test_attachment_instructions_are_not_eligibility_and_catalog_is_not_object(self):
        lines = ["一、支持范围", "支持文化、设计和软件等行业。", "（一）产业研究类", "项目研究目录。",
                 "三、申报条件与申报材料", "在建项目申报单位应提交申请表，具体申报条件详见附件。",
                 "四、申报流程", "网上提交。"]
        self.assertEqual(extract_support_tags(lines), "支持文化、设计和软件等行业。")

    def test_cloud_department_metadata_fills_missing_signature(self):
        self.cloud([self.item()])
        self.assertEqual(self.ctx.emit.call_args.args[0].values["发布部门"], "普陀区文化和旅游局")

    def test_body_signature_takes_precedence_over_cloud_department(self):
        self.cloud([self.item(content="<p>申报截止日期为2026年12月20日。</p><p>普陀区财政局</p><p>2026年11月1日</p>")])
        self.assertEqual(self.ctx.emit.call_args.args[0].values["发布部门"], "普陀区财政局")

    def test_cloud_industry_tags_are_not_support_objects_or_departments(self):
        self.cloud([self.item(department="信息化/工业互联网", qualification='["信息化/工业互联网"]')])
        row = self.ctx.emit.call_args.args[0]
        self.assertFalse(row.values["发布部门"])
        self.assertFalse(row.values["支持对象"])

    def test_cloud_code_is_a_stable_source_alias(self):
        self.cloud([self.item()])
        self.assertIn("policy-cloud:cloud-one", self.ctx.emit.call_args.args[0].aliases)

    def test_full_cloud_last_page_is_reported_as_incomplete(self):
        self.cloud([self.item(code="one"), self.item(code="two")], page_size=2, total=100)
        self.assertTrue(self.ctx.partial)
        self.assertTrue(self.ctx.log.called)

    def test_short_cloud_page_does_not_mark_collection_incomplete(self):
        self.cloud([self.item()], page_size=2, total=1)
        self.assertFalse(self.ctx.partial)

    def test_full_last_page_with_exact_total_is_complete(self):
        self.cloud([self.item(code="one"), self.item(code="two")], page_size=2, total=2)
        self.assertFalse(self.ctx.partial)

    def test_cloud_reaches_page_six_and_stops_at_out_of_scope_year(self):
        cfg = self.ctx.config["ssme_cloud"] | {"page_size": 1, "areas": ["上海市"], "categories": ["申报通知"]}
        pages = [self.payload([self.item(code=str(i))], 300) for i in range(6)]
        pages.append(self.payload([self.item(code="expired", publishTime="2025-12-30")], 300))
        with patch.object(self.collector, "fetch", side_effect=pages) as fetch:
            self.collector.collect_ssme_cloud(cfg)
        self.assertEqual(fetch.call_count, 7)
        self.assertEqual(self.ctx.emit.call_count, 6)
        self.assertFalse(self.ctx.partial)
        self.ctx.failure.assert_not_called()

    def test_cloud_stops_after_exact_full_page_and_keeps_undated_items(self):
        cfg = self.ctx.config["ssme_cloud"] | {"page_size": 1, "areas": ["上海市"], "categories": ["申报通知"]}
        pages = [self.payload([self.item(code="first", publishTime="")], 2),
                 self.payload([self.item(code="second")], 2)]
        with patch.object(self.collector, "fetch", side_effect=pages) as fetch:
            self.collector.collect_ssme_cloud(cfg)
        self.assertEqual(fetch.call_count, 2)
        self.ctx.failure.assert_not_called()

    def test_only_incremental_skips_known_deep_pages_without_file_metadata(self):
        from app.store import upsert_entry

        entry, = self.collector.cloud_entries(self.item(), "application", replay_urls=set())
        with self.db.write() as conn:
            upsert_entry(conn, self.ctx.source_id, entry)
        cfg = self.ctx.config["ssme_cloud"] | {"page_size": 1, "areas": ["上海市"], "categories": ["申报通知"]}
        self.ctx.config["page_limit"] = 1
        pages = [self.payload([self.item(code="new")], 2), self.payload([self.item()], 2)]
        for mode, count in (("incremental", 1), ("full", 2)):
            self.ctx.mode = mode
            self.ctx.emit.reset_mock()
            with patch.object(self.collector, "fetch", side_effect=pages):
                self.collector.collect_ssme_cloud(cfg)
            self.assertEqual(self.ctx.emit.call_count, count)
            self.ctx.failure.assert_not_called()

    def test_department_hint_survives_html_archive_reparse(self):
        self.cloud([self.item()])
        entry = self.ctx.emit.call_args.args[0]
        repeated, = self.collector.entries(entry.url, entry.attachments[0].content, entry.evidence_date)
        self.assertEqual(repeated.values["发布部门"], "普陀区文化和旅游局")

    def test_missing_source_identity_is_reported_without_inserting_empty_url(self):
        self.cloud([self.item(code=None, originalURL="https://outside.invalid/policy")])
        self.ctx.failure.assert_called_once()
        self.ctx.emit.assert_not_called()

    def test_leye_replay_distinguishes_list_from_details_on_the_same_path(self):
        listing = next(row["url"] for row in self.ctx.config["listings"] if row.get("type") == "leye_putuo")
        root = listing.split("?")[0]
        raw = ('<meta charset="utf-8"><div class="panel-heading"><div class="panel-title">创业赛事补贴（区级）</div>'
               '<div class="publish-time">2026-03-01</div></div><div class="panel-body"><p>申请对象</p>'
               '<p>在普陀区注册的创业组织。</p></div>').encode()
        pages = [(listing, listing, b'<a href="?id=22">guide</a>'), (root+"?id=22", root+"?id=22", raw),
                 (root+"?id=23", root+"?id=23", raw.replace(b"2026", b"2025"))]
        with patch.object(self.collector, "cached", side_effect=lambda mime, **_: pages if mime == "text/html" else []):
            self.collector.replay()
        self.ctx.failure.assert_not_called()
        self.ctx.emit.assert_called_once()
        self.assertEqual(self.ctx.emit.call_args.args[0].url, root+"?id=22")

    def test_cloud_cannot_reimport_excluded_original_as_a_new_reprint(self):
        item = self.item(originalURL="https://www.shpt.gov.cn/notice.html")
        raw = (f'<meta charset="utf-8"><h1>{item["name"]}</h1><article><p>申报通知</p>'
               '<p>2025年12月12日</p></article>').encode()
        with patch.object(self.collector, "_resolve_ssme_page", return_value=(item["originalURL"], raw)):
            self.assertFalse(list(self.collector.cloud_entries(item, "application")))

    def test_cloud_replay_preserves_metadata_and_never_requests_network(self):
        raw = self.payload([self.item()])
        with patch.object(NoticeCollector, "replay") as html_replay, \
             patch.object(self.collector, "cached", side_effect=lambda mime, **_: [("https://shpolicy.ssme.sh.gov.cn/test", raw)] if mime == "application/json" else []), \
             patch.object(self.collector, "fetch", side_effect=AssertionError("不应请求网络")):
            self.collector.replay()
        html_replay.assert_called_once()
        self.ctx.emit.assert_called_once()
        row = self.ctx.emit.call_args.args[0]
        self.assertEqual(row.values["发布部门"], "普陀区文化和旅游局")
        self.assertTrue(all(not original.fetchable for original in row.attachments))

    def test_cloud_replay_deduplicates_repeated_api_pages(self):
        raw = self.payload([self.item()])
        with patch.object(NoticeCollector, "replay"), \
             patch.object(self.collector, "cached", side_effect=lambda mime, **_: [("page1", raw), ("page2", raw)] if mime == "application/json" else []), \
             patch.object(self.collector, "fetch", side_effect=AssertionError("不应请求网络")):
            self.collector.replay()
        self.ctx.emit.assert_called_once()

    def test_malformed_cached_api_page_does_not_abort_other_pages(self):
        raw = self.payload([self.item()])
        with patch.object(NoticeCollector, "replay"), \
             patch.object(self.collector, "cached", side_effect=lambda mime, **_: [("bad", b"not json"), ("good", raw)] if mime == "application/json" else []):
            self.collector.replay()
        self.ctx.failure.assert_called_once()
        self.ctx.emit.assert_called_once()

    def test_null_cached_data_list_is_an_empty_page(self):
        raw = json.dumps({"data": {"respData": {"dataList": None}}}).encode()
        with patch.object(NoticeCollector, "replay"), \
             patch.object(self.collector, "cached", side_effect=lambda mime, **_: [("empty", raw)] if mime == "application/json" else []):
            self.collector.replay()
        self.ctx.failure.assert_not_called()
        self.ctx.emit.assert_not_called()

    def test_cached_api_replays_through_real_run_and_storage_without_downloading(self):
        item = self.item(attachments=[{"url": "https://www.shpt.gov.cn/guide.pdf", "name": "申报指南.pdf"}])
        raw = self.payload([item])
        with self.db.write() as conn:
            conn.execute(snapshots.insert().values(source_id="shanghai_policies", url="https://shpolicy.ssme.sh.gov.cn/test",
                         request_key=digest("api-page"), content_hash=digest(raw.decode()), content_type="application/json",
                         http_status=200, fetched_at=now(), last_seen_at=now(), content_gzip=gzip.compress(raw)))
        with patch.object(PolicyCollector, "fetch", side_effect=AssertionError("不应请求网络")), \
             patch("app.attachments.fetch_original", side_effect=AssertionError("不应下载原件")):
            result = RunManager(self.db).execute("shanghai_policies", overrides={"replay_cache": True, "download_attachments": True})
        self.assertEqual((result["inserted"], result["failed"]), (1, 0), result)
        with self.db.engine.connect() as conn:
            values = conn.execute(select(records["policies"].c["values"])).scalar_one()
            self.assertEqual(values["发布部门"], "普陀区文化和旅游局")

    def test_sample_news_is_rejected_and_pointer_pages_are_not_claimed_as_full_text(self):
        self.assertFalse(self.collector.matches("样例新闻-关于组织开展创业竞赛的通知", {"type": "application"}))
        raw = ('<meta charset="utf-8"><h1 class="title-info">创业竞赛报名通知</h1>'
               '<article class="wp_articlecontent"><div class="news_text"><p>详情请点击官网的新闻链接'
               '<a href="https://www.tiaozhanbei.net/article/1227/">查看原文</a></p></div>'
               '<div><p>相关推荐：旧竞赛报名，最高补助100万元。</p></div></article>').encode()
        self.assertFalse(list(self.collector.entries("https://gaoxiao.tiaozhanbei.net/test", raw, "2013-04-22")))
        row, = self.collector.entries("https://gaoxiao.tiaozhanbei.net/test", raw, "2026-04-22")
        self.assertEqual(row.values["状态"], "待补全文")
        self.assertFalse(row.values["资助金额/力度"])
        self.assertNotIn("相关推荐", row.values["政策摘要"])

    def test_real_body_with_additional_link_does_not_become_pointer_only(self):
        raw = ('<meta charset="utf-8"><h1 class="title-info">企业扶持申报通知</h1>'
               '<article class="wp_articlecontent"><p>本项目支持符合本区产业发展方向、依法设立且信用记录良好的科技创新企业。</p>'
               '<p>其他参考事项详情请见相关通知。</p></article>').encode()
        row, = self.collector.entries("https://www.shpt.gov.cn/test", raw, "2026-11-01")
        self.assertEqual(row.values["状态"], "已采集")
