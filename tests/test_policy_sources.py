import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch
from urllib.parse import urlsplit

import yaml
from bs4 import BeautifulSoup

from app.collectors.policies import PolicyCollector, policy_type
from app.db import CONFIG, Database


class PolicySources(TestCase):
    def setUp(self):
        config = yaml.safe_load(CONFIG.read_text(encoding="utf-8"))
        self.config = config["sources"]["shanghai_policies"]
        self.ctx = SimpleNamespace(config=self.config, db=SimpleNamespace(config=config), options={"max_policies": 0},
                                   source_id="shanghai_policies", partial=False, log=Mock(), failure=Mock(), heartbeat=Mock(), emit=Mock())
        self.collector = PolicyCollector(self.ctx)

    def listing(self, **extra):
        return {"url": "https://www.tiaozhanbei.net/tzb/notice", "type": "application", **extra}

    def links(self, html, listing=None):
        listing = listing or self.listing()
        return list(self.collector.listing_links(listing["url"], BeautifulSoup(html, "lxml"), listing))

    def articles(self, pages, listing=None):
        self.collector.config = self.config | {"listings": [listing or self.listing()]}
        with patch.object(self.collector, "html", side_effect=lambda url: BeautifulSoup(pages[url], "lxml")):
            return list(self.collector.articles())

    def test_active_entries_are_columns_and_do_not_pin_a_year(self):
        self.assertFalse(self.config.get("direct_urls"))
        for listing in self.config["listings"]:
            with self.subTest(url=listing["url"]):
                self.assertNotRegex(urlsplit(listing["url"]).path, r"/(?:19|20)\d{2}(?:/|\d{4}/)")
                self.assertNotIn("gaoxiao.tiaozhanbei.net/d18", listing["url"])
                self.assertNotIn("chuangt.sjtu.edu.cn", listing["url"])
        self.assertIn("https://www.tiaozhanbei.net/tzb/notice", [x["url"] for x in self.config["listings"]])

    def test_government_articles_from_2030_and_later_are_discovered(self):
        html = ('<ul><li><a href="/20300301/policy.html">2030年科技项目申报通知</a><span>2030-03-01</span></li>'
                '<li><a href="/2041/0401/policy.html">2041年科技项目申报通知</a><span>2041-04-01</span></li></ul>')
        result = self.links(html)
        self.assertEqual([date for _, date in result], ["2030-03-01", "2041-04-01"])

    def test_university_htm_and_psp_links_do_not_depend_on_the_decade(self):
        html = ('<a href="/2030/0401/c9979a123/page.htm">2030年女大学生创新创业大赛报名通知</a>'
                '<a href="/2050/0401/c9979a125/page.psp">2050年女大学生创新创业大赛报名通知</a>')
        self.assertEqual(len(self.links(html)), 2)

    def test_yearless_article_urls_are_discovered(self):
        result = self.links('<a href="/policies/new-policy.html">科技企业申报通知</a>')
        self.assertEqual(result, [("https://www.tiaozhanbei.net/policies/new-policy.html", "")])

    def test_column_navigation_is_not_treated_as_an_article(self):
        self.assertEqual(self.links('<a href="/policies/index.html">科技扶持政策</a>', self.listing(type="guidance")), [])

    def test_new_annual_notice_is_discovered_without_changing_config(self):
        url = self.listing()["url"]
        for year in (2027, 2030, 2040):
            result = self.articles({url: f'<a href="/article/{year}/">{year}年挑战杯竞赛报名通知</a>'})
            self.assertEqual(result[0][0], f"https://www.tiaozhanbei.net/article/{year}/")

    def test_rel_next_with_an_icon_continues_pagination(self):
        url = self.listing()["url"]
        result = self.articles({url: '<a href="/article/2030/">挑战杯报名通知</a><a rel="next" href="?page=2"><svg></svg></a>',
                               url + "?page=2": '<a href="/article/2031/">下一届挑战杯报名通知</a>'})
        self.assertEqual(len(result), 2)

    def test_accessible_next_page_label_is_supported(self):
        listing = self.listing(next_page="a[aria-label]")
        url = listing["url"]
        result = self.articles({url: '<a href="/article/1/">挑战杯报名通知</a><a aria-label="Next page" href="?page=2"></a>',
                               url + "?page=2": '<a href="/article/2/">挑战杯竞赛征集通知</a>'}, listing)
        self.assertEqual(len(result), 2)

    def test_per_column_selector_controls_both_discovery_and_health_check(self):
        listing = self.listing(list_link="a.notice")
        result = self.articles({listing["url"]: '<a class="notice" href="/detail/100">挑战杯报名通知</a>'}, listing)
        self.assertEqual(len(result), 1)
        self.ctx.failure.assert_not_called()

    def test_div_card_publication_date_is_read(self):
        html = '<div><div><a href="/article/100/">挑战杯报名通知</a></div><div>2026.05.23</div></div>'
        self.assertEqual(self.links(html)[0][1], "2026-05-23")

    def test_date_is_not_borrowed_from_another_card(self):
        html = ('<div><div><a href="/article/100/">挑战杯报名通知</a></div>'
                '<div><a href="/article/101/">挑战杯征集通知</a><span>2026-05-23</span></div></div>')
        self.assertEqual(self.links(html)[0][1], "")
        self.assertEqual(self.links(html)[1][1], "2026-05-23")

    def test_frozen_column_is_reported_as_partial(self):
        listing = self.listing(stale_after_days=730)
        with patch("app.collectors.notices.local_date", return_value="2026-12-04"):
            result = self.articles({listing["url"]: '<li><a href="/article/100/">挑战杯报名通知</a>2013-04-22</li>'}, listing)
        self.assertEqual(len(result), 1)
        self.assertTrue(self.ctx.partial)
        self.assertTrue(any("停更" in call.args[1] for call in self.ctx.log.call_args_list))

    def test_current_column_does_not_raise_staleness_warning(self):
        listing = self.listing(stale_after_days=730)
        with patch("app.collectors.notices.local_date", return_value="2026-12-04"):
            self.articles({listing["url"]: '<li><a href="/article/100/">挑战杯报名通知</a>2026-05-23</li>'}, listing)
        self.assertFalse(self.ctx.partial)
        self.ctx.log.assert_not_called()

    def test_layout_change_with_no_article_links_is_a_failure(self):
        listing = self.listing()
        self.assertEqual(self.articles({listing["url"]: '<nav><a href="/">首页</a></nav>'}), [])
        self.ctx.failure.assert_called_once()

    def test_contest_filters_reject_unrelated_content_and_result_news(self):
        listing = next(item for item in self.config["listings"] if "nw17239" in item["url"])
        self.assertTrue(self.collector.matches("2030年普陀区创业星选拔计划报名通知", listing))
        self.assertTrue(self.collector.matches("2031年女性创新创业大赛开启报名", listing))
        for title in ("2030年汽车补贴申报通知", "普陀区举行女性创新创业大赛决赛", "女大学生创新创业大赛获奖名单发布"):
            self.assertFalse(self.collector.matches(title, listing), title)

    def test_official_challenge_notices_accept_new_event_branding(self):
        listing = next(item for item in self.config["listings"] if "/tzb/notice" in item["url"])
        self.assertTrue(self.collector.matches("2030年度中国青年科技创新揭榜挂帅擂台赛重磅启幕", listing))
        self.assertFalse(self.collector.matches("第二十届挑战杯联合发起高校名单", listing))
        self.assertFalse(self.collector.matches("DAY1丨第二十届挑战杯终审决赛，开赛！", listing))

    def test_branding_contests_are_not_entrepreneur_support_notices(self):
        listing = next(item for item in self.config["listings"] if "/tzb/notice" in item["url"])
        for title in ("第十七届挑战杯主题口号、会徽、吉祥物、主题歌征集启事", "挑战杯宣传内容征集启事"):
            self.assertFalse(self.collector.matches(title, listing), title)

    def test_open_challenge_projects_are_not_automatically_competitions(self):
        self.assertEqual(policy_type("科技企业揭榜挂帅项目申报通知"), "扶持政策")

    def test_cloud_discovery_does_not_send_year_or_date_filters(self):
        cfg = self.config["ssme_cloud"] | {"max_pages": 1, "areas": ["上海市"], "categories": ["申报通知"]}
        raw = json.dumps({"data": {"respData": {"dataList": []}}}).encode()
        with patch.object(self.collector, "fetch", return_value=raw) as fetch:
            self.collector.collect_ssme_cloud(cfg)
        body = fetch.call_args.kwargs["json_body"]
        self.assertIsNone(body["name"])
        self.assertFalse(any("year" in key.lower() or "date" in key.lower() for key in body))

    def test_replay_recognizes_extensionless_column_and_preserves_listing_date(self):
        directory = self.enterContext(TemporaryDirectory())
        db = Database(Path(directory) / "replay.sqlite3")
        self.addCleanup(db.engine.dispose)
        db.initialize()
        listing = self.listing(list_link='a[href^="/article/"]')
        self.collector.ctx.db = db
        self.collector.config = self.config | {"listings": [listing]}
        url = "https://www.tiaozhanbei.net/article/100/"
        html = ('<meta charset="utf-8"><h1>挑战杯竞赛报名通知</h1><article>'
                '<p>本次大赛面向符合条件的大学生创新创业团队，具体申报要求以通知正文为准。</p></article>').encode()
        cache = [(listing["url"], '<li><a href="/article/100/">挑战杯竞赛报名通知</a>2030-05-23</li>'.encode()), (url, html)]
        with patch.object(self.collector, "cached", side_effect=lambda mime: cache if mime == "text/html" else []), \
             patch.object(self.collector, "fetch", side_effect=AssertionError("不应请求网络")):
            self.collector.replay()
        self.ctx.emit.assert_called_once()
        self.assertEqual(self.ctx.emit.call_args.args[0].values["政策发布时间"], "2030-05-23")
