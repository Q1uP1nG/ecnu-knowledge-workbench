import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

from bs4 import BeautifulSoup
from sqlalchemy import select

from app.collectors.base import FetchError
from app.collectors.notices import NoticeCollector
from app.collectors.policies import PolicyCollector, policy_lines, policy_validity
from app.db import Database, policy_keys, records
from app.policy_identity import policy_aliases
from app.store import Entry, upsert_entry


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

    def test_official_body_precedes_corrupted_cloud_copy(self):
        entry, = self.cloud()
        self.assertIn("互联网+", entry.values["资助金额/力度"])
        self.assertIn("10万元", entry.values["资助金额/力度"])
        self.assertNotIn("3万元", entry.values["资助金额/力度"])
        self.assertEqual(entry.values["政策发布时间"], "2030-11-01")
        self.assertEqual(entry.attachments[0].content, self.raw)
        self.assertIn("policy-cloud:cloud-one", entry.aliases)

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
        self.ctx.log.assert_called()

    def test_mismatched_official_title_uses_the_cloud_source_identifier(self):
        entry, = self.cloud(raw=self.raw.replace(self.title.encode(), "另一份完全不同的政策通知".encode()))
        self.assertIn("cloud-one", entry.url)
        self.assertIn("3万元", entry.values["资助金额/力度"])

    def test_mismatched_title_without_a_cloud_identifier_is_rejected(self):
        with self.assertRaises(ValueError):
            self.cloud(raw=self.raw.replace(self.title.encode(), "另一份完全不同的政策通知".encode()), code=None)

    def test_replay_never_replaces_the_official_snapshot_with_a_cloud_copy(self):
        payload = json.dumps({"data": {"respData": {"dataList": [self.item]}}}).encode()
        pages = [(self.url, self.raw)]
        with patch.object(NoticeCollector, "replay"), \
             patch.object(self.collector, "cached", side_effect=lambda mime: pages if mime == "text/html" else [("https://shpolicy.ssme.sh.gov.cn/api", payload)]), \
             patch.object(self.collector, "fetch", side_effect=AssertionError("不应请求网络")):
            self.collector.replay()
        entry = self.ctx.emit.call_args.args[0]
        self.assertEqual(entry.url, self.url)
        self.assertIn("互联网+", entry.values["资助金额/力度"])
        self.assertEqual(entry.attachments[0].content, self.raw)
        self.assertTrue(all(not original.fetchable for original in entry.attachments))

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
            self.assertEqual(conn.scalar(select(table.c["values"]).where(table.c.id == own_id))["状态"], "已采集")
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
