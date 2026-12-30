import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch
from urllib.parse import urlsplit

import httpx
import yaml
from bs4 import BeautifulSoup
from sqlalchemy import select

from app.collectors import startup_sh
from app.collectors.js_browser import JSBrowser
from app.collectors.notices import NoticeCollector
from app.collectors.policies import PolicyCollector, policy_type
from app.db import CONFIG, Database, records
from app.errors import Cancelled
from app.store import record_view, upsert_entry


class PolicySources(TestCase):
    def setUp(self):
        config = yaml.safe_load(CONFIG.read_text(encoding="utf-8"))
        self.config = config["sources"]["shanghai_policies"]
        self.config["industry_wechat_albums"] = {}
        self.ctx = SimpleNamespace(config=self.config, db=SimpleNamespace(config=config), options={"max_policies": 0},
                                   source_id="shanghai_policies", partial=False, log=Mock(), failure=Mock(), heartbeat=Mock(), emit=Mock())
        self.collector = PolicyCollector(self.ctx)

    def listing(self, **extra):
        return {"url": "https://www.tiaozhanbei.net/tzb/notice", "type": "application", **extra}

    def test_donghua_unreachable_primary_falls_back_once_and_keeps_partial_status(self):
        self.config["direct_urls"] = []
        primary = "https://jw.dhu.edu.cn/tzggwxszl/list.htm"
        backup = "https://news.dhu.edu.cn/6411/list.htm"
        second = "https://news.dhu.edu.cn/6411/list2.htm"
        target = "https://news.dhu.edu.cn/2026/0322/c9188a424050/page.htm"
        listing = next(item for item in self.config["listings"] if item["url"] == primary)
        self.config["listings"] = [listing]
        self.ctx.dry_run = True
        self.ctx.wait = Mock()

        def page(body):
            return httpx.Response(200, content=("<ul class='news_UlA'>" + body + "</ul>").encode())

        for blocked in (httpx.ConnectTimeout, httpx.ConnectError, 403):
            with self.subTest(blocked=blocked):
                calls = []
                self.ctx.partial = False
                self.ctx.log.reset_mock()
                self.ctx.failure.reset_mock()

                def respond(request):
                    url = str(request.url)
                    calls.append(url)
                    if url == primary:
                        if blocked == 403:
                            return httpx.Response(403)
                        raise blocked("fixture", request=request)
                    if url == backup:
                        return page("<li><h3><a href='/other.htm'>普通公示</a></h3></li>"
                                    "<li><a class='next' href='list2.htm'>下一页</a></li>")
                    self.assertEqual(url, second)
                    return page(f"<li><h3><a href='{target}'>关于开展2026年上海市女大学生创新创业大赛的通知</a></h3>2026-03-22</li>")

                with httpx.Client(transport=httpx.MockTransport(respond)) as self.collector.client:
                    result = list(NoticeCollector.articles(self.collector))
                if blocked == 403:
                    self.assertEqual(calls, [primary])
                    self.assertEqual(result, [])
                    self.ctx.failure.assert_called_once()
                    self.assertFalse(self.ctx.partial)
                else:
                    self.assertEqual(calls, [primary, backup, second])
                    self.assertEqual(result, [(target, "2026-03-22")])
                    self.ctx.failure.assert_not_called()
                    self.assertTrue(self.ctx.partial)
                    self.assertIn("原栏目覆盖仍不完整", self.ctx.log.call_args[0][1])

    def test_hai_ju_uses_detail_headline_and_excludes_launch_coverage(self):
        url = "https://www.sh-italent.com/Article/202604/202604150004.shtml"
        listing = next(item for item in self.config["listings"] if "sh-italent.com" in item["url"])
        signup = '普陀 | 第六届“海聚英才”全球创新创业大赛普陀区选拔赛报名正式启动！'

        def raw(title):
            return (f'<meta charset="utf-8"><title>{title}_上海国际人才网</title>'
                    f'<div class="news-details-title">{title}</div>'
                    '<div class="news-details-write"><img src="/poster.png"></div>').encode()

        entry, = self.collector.entries(url, raw(signup), "2026-04-15")
        self.assertEqual(entry.values["政策名称"], signup)
        self.assertEqual(entry.values["政策类型"], "大赛政策")
        for title in (signup.replace("普陀", "闵行"), '闵行 | 第六届“海聚英才”全球创新创业大赛深圳分赛区正式启动',
                      '第六届“海聚英才”全球创新创业大会专业观众报名开启'):
            with self.subTest(title=title):
                self.assertFalse(self.collector.matches(title, listing))
                self.assertEqual(list(self.collector.entries(url, raw(title), "2026-04-15")), [])

    def links(self, html, listing=None):
        listing = listing or self.listing()
        return list(self.collector.listing_links(listing["url"], BeautifulSoup(html, "lxml"), listing))

    def articles(self, pages, listing=None):
        self.collector.config = self.config | {"listings": [listing or self.listing()], "direct_urls": [], "cqc_news": None, "startup_sh": False}
        with patch.object(self.collector, "html", side_effect=lambda url: BeautifulSoup(pages[url], "lxml")):
            return list(self.collector.articles())

    def test_active_entries_are_columns_and_do_not_pin_a_year(self):
        for item in self.config.get("direct_urls", []):
            self.assertEqual(urlsplit(item["url"]).path, "/")
            self.assertNotIn("year=", item["url"])
        for listing in self.config["listings"]:
            with self.subTest(url=listing["url"]):
                if urlsplit(listing["url"]).hostname != "site.maybe88.com":
                    self.assertNotRegex(urlsplit(listing["url"]).path, r"/(?:19|20)\d{2}(?:/|\d{4}/)")
                self.assertNotIn("gaoxiao.tiaozhanbei.net/d18", listing["url"])
                self.assertNotIn("chuangt.sjtu.edu.cn", listing["url"])
        self.assertIn("https://www.tiaozhanbei.net/tzb/notice", [x["url"] for x in self.config["listings"]])

    def test_leye_putuo_public_policy_list_and_undated_detail(self):
        listing = next(row for row in self.config["listings"] if "site.maybe88.com" in row["url"])
        root = listing["url"].split("?")[0]
        html = ('<a href="?id=22">创业赛事补贴（区级）</a><a href="?id=5">创业前创业担保贷款（市级）</a>'
                '<a href="?id=22">创业赛事补贴（区级）</a><a href="/other?id=3">其他</a>')
        self.assertEqual(self.articles({listing["url"]: html}, listing), [(root + "?id=22", ""), (root + "?id=5", "")])
        for code, level, area in [(22, "区级", "普陀区"), (5, "市级", "上海市")]:
            title = f"创业补贴（{level}）"
            raw = (f'<meta charset="utf-8"><div class="panel-heading"><div class="panel-title">{title}</div></div>'
                   '<div class="panel-body"><p>1、申请对象</p><p>自2023年1月1日起注册的创业组织。</p>'
                   '<p>2、补贴标准</p><p>给予一次性补贴8000元。</p></div>').encode()
            entry, = self.collector.entries(root + f"?id={code}", raw, "")
            self.assertEqual(entry.values["所属区域"], area)
            self.assertFalse(entry.values["政策发布时间"])
            self.assertIn("乐业普陀", entry.values["来源"])
            self.assertIn("8000", entry.values["政策摘要"])
            self.assertEqual(entry.attachments[0].content, raw)

    def test_relative_guide_deadlines_do_not_assume_a_calendar_date(self):
        for clause in ("在创业组织注册登记之日起18个月内提出申请", "自贷款到期之日起6个月内申请",
                       "自办理个体工商户登记当月起3年（36个月）内提出申请"):
            row = record_view("policies", {"values": {"政策摘要": f"（2）{clause}。"}})["values"]
            self.assertEqual(row["申报状态"], "待确认")
            self.assertIn(clause, row["待确认原因"])
        row = record_view("policies", {"values": {"政策摘要": "补贴期限最长不超过注册登记之日起的36个月。"}})
        self.assertNotIn("36个月", row["values"]["待确认原因"])

    def test_cqc_poster_host_is_available_only_for_archiving(self):
        config = self.ctx.db.config
        host = "cmpmatch-files.oss-cn-beijing.aliyuncs.com"
        self.assertIn(host, config["attachments"]["source_hosts"]["shanghai_policies"])
        self.assertNotIn("aliyuncs.com", config["attachments"]["source_hosts"]["shanghai_policies"])
        self.assertNotIn(host, config["http"]["source_hosts"]["shanghai_policies"])

    def test_policy_collection_scope(self):
        url = "https://kjy.ecnu.edu.cn/notice.htm"
        def entries(title, published, body="申报企业应当符合申请条件。"):
            raw = f'<meta charset="utf-8"><h1>{title}</h1><article><p>{body}</p></article>'.encode()
            return list(self.collector.entries(url, raw, published))
        for name, stamp in (("普陀区创业扶持政策", "2025-12-31"), ("2025年上海市创业补贴申报通知", ""),
                            ("上海市徐汇区创业扶持政策", "2026-02-01"), ("浙江省创业补贴申报通知", "2026-02-01"),
                            ("全国创业大赛深圳分赛区报名通知", "2026-02-01"), ("静安 | 创业大赛报名通知", "")):
            with self.subTest(name=name):
                self.assertFalse(entries(name, stamp))
        self.assertFalse(entries("创业补贴申报通知", "2026-01-01", "申请企业须在浦东新区注册。"))
        self.assertFalse(entries("创业补贴申报通知", "2026-01-01", "在杭州市注册的企业可以申请。"))
        self.assertTrue(entries("市级创业补贴申报通知", "2026-01-01",
                                "申请企业须在上海市注册，培训地点为徐汇区。"))
        self.assertFalse(entries("创业补贴申报通知", "2026-01-01",
                                 "培训地点在普陀区，企业须在徐汇区注册。"))
        for areas in ("上海市、江苏省、浙江省、安徽省", "江苏省、上海市或浙江省", "江苏省、浙江省和上海市"):
            with self.subTest(areas=areas):
                self.assertTrue(entries("长三角联合创新项目申报通知", "2026-01-01", f"申报企业须注册在{areas}。"))
        self.assertFalse(entries("联合创新项目申报通知", "2026-01-01", "企业须注册在江苏省、浙江省。"))
        self.assertFalse(entries("上海市创业补贴申报通知", "2026-01-01",
                                 "申报企业须在上海市徐汇区注册。"))
        for name in ("全国创新创业大赛报名通知", "普陀区创业扶持政策", "上海市创新创业补贴申报通知"):
            self.assertTrue(entries(name, "2026-01-01", "可提交2025年财务报告，活动地址为徐汇区。"))
        for value in ({"area": "上海市闵行区"}, {"area": "江苏"}, {"department": "南京市科学技术局"}, {"publishTime": "2025-12-31"}):
            item = {"name": "科技创新项目申报通知", "code": "abc", "content": "支持科技创新", **value}
            with patch.object(self.collector, "_resolve_ssme_page", side_effect=AssertionError("不请求范围外的原文")):
                self.assertFalse(list(self.collector.cloud_entries(item, "application")))

    def test_attachment_download_button_uses_title_and_keeps_filename(self):
        raw = ('<meta charset="utf-8"><h1>上海市创新项目申报通知</h1><article>'
               '<p>请下载申报表。</p><a href="file.pdf" title="申报指南.pdf">附件下载</a>'
               '<a href="info.docx">点击下载附件</a><a href="info.docx">项目申请表</a></article>').encode()
        _, _, _, files = self.collector.parts("https://kjy.ecnu.edu.cn/notice.htm", raw, "2026-12-01")
        self.assertEqual([f.filename for f in files[1:]], ["申报指南.pdf", "项目申请表.docx"])

    def dipa_detail(self):
        return ('<meta charset="utf-8"><title>赛事官网 - 通知公告</title>'
                '<div class="gp-article"><div id="shareTitle" class="gp-title">全国颠覆性技术创新大赛征集通知</div>'
                '<div class="gp-info"><span>发布时间：2026-06-01</span></div>'
                '<div class="gp-content"><section><p>赛事介绍</p></section>'
                '<p>参赛条件：项目团队须提交技术方案和可验证的样机说明，并提供核心技术来源、试验数据和项目成员分工。</p>'
                '<p>项目申报截止时间：2026年6月20日。</p>'
                '<a href="/files/form.docx">参赛申报表</a>'
                '<div class="adjacent"><a href="/files/unrelated.pdf">上一篇的资料</a></div>'
                '<div class="article-bt"><button>转发</button></div></div></div>').encode()

    def test_dipa_detail_preserves_full_text_date_and_attachments(self):
        url = "https://www.dipa.cn/qgdfxjscxds/dstzgg/notice.htm"
        raw = self.dipa_detail()
        self.collector._js_urls = {url}
        with patch.object(self.collector, "fetch", return_value=raw) as fetch, \
             patch.object(self.collector, "_js_browser", side_effect=AssertionError("详情页正文已在 HTTP 响应中")):
            entry, = self.collector.entries(url, self.collector.article_html(url), "")
        fetch.assert_called_once_with(url, follow_redirects=False)
        self.assertEqual(entry.values["政策名称"], "全国颠覆性技术创新大赛征集通知")
        self.assertEqual(entry.values["政策发布时间"], "2026-06-01")
        self.assertEqual(entry.values["申报截止时间"], "2026-06-20")
        self.assertIn("可验证的样机说明", entry.values["政策摘要"])
        self.assertNotIn("上一篇", entry.values["政策摘要"])
        self.assertEqual([(a.role, a.filename) for a in entry.attachments], [
            ("page_html", "全国颠覆性技术创新大赛征集通知.html"), ("policy_attachment", "参赛申报表.docx"),
        ])
        with self.assertRaisesRegex(ValueError, "未命中有标题和正文"):
            list(self.collector.entries("https://example.com/notice.htm", raw, ""))

    def test_attachment_referrals_preserve_the_public_source_page(self):
        url = "https://www.dipa.cn/tzgg/notice.htm"
        target = "https://kjj.hefei.gov.cn/zwgk/tzgg/15158029.html"
        other = "https://kjj.hefei.gov.cn/other.html"
        raw = self.dipa_detail().replace(b'<section>', '<p>本文转载自合肥市科学技术局官网</p><section>'.encode()).replace(b'<div class="adjacent">', (
            f'<p>更多赛事详情及附件下载请关注：</p><p>合肥市科学技术局官网：</p><p><a href="{target}">{target}</a></p>'
            f'<p><a href="{other}">活动报道</a></p><div class="adjacent">').encode())
        item, = self.collector.entries(url, raw, "")
        hint, = (a for a in item.attachments if a.role == "attachment_hint")
        self.assertEqual(hint.url, target)
        self.assertFalse(hint.fetchable)
        self.assertIn("见原发布页附件", item.values["政策附件"])
        self.assertEqual(item.values["状态"], "赛事转载，原文待核对")
        self.assertIn("请核对原发布页", item.values["政策摘要"])

    def test_dipa_uses_title_matched_government_original_and_keeps_the_repost(self):
        self.config.pop("collection_scope")  # Historical Wuhan fixture tests original/reprint matching.
        url = "https://www.dipa.cn/tzgg/notice.htm"
        official = "https://kjj.wuhan.gov.cn/wmfw/tzgg/202406/t20240619_2418215.html"
        title = "关于征集2024年全国颠覆性技术创新大赛参赛项目的通知"
        repost = (f'<meta charset="utf-8"><div class="gp-article"><div class="gp-title">【武汉】{title}</div>'
                  '<div class="gp-content"><p>本文转载自武汉市科学技术创新局官网。</p>'
                  '<p>报名截止时间：2024年6月26日。</p>'
                  f'<p>更多赛事详情及附件下载请关注：</p><p>{official}</p></div></div>').encode()
        government = (f'<meta charset="utf-8"><div class="news_point"><div class="art_title"><h4>{title}</h4>'
                      '<div class="info">2024-06-19</div></div><div class="art_content">'
                      '<p>报名截止时间：2024年6月28日。</p><a href="./form.docx">参赛材料.docx</a></div></div>').encode()
        entries = []
        for matches in (True, False):
            with self.subTest(matches=matches):
                raw = government if matches else government.replace(title.encode(), "其他项目申报通知".encode())
                with patch.object(self.collector, "fetch", side_effect=lambda target, **_: {url: repost, official: raw}[target]) as fetch:
                    item, = self.collector.entries(url, self.collector.article_html(url), "2024-06-19")
                self.assertEqual([c.args[0] for c in fetch.call_args_list], [url, official])
                self.assertEqual(item.key, url)
                self.assertEqual(item.values["申报截止时间"], "2024-06-28" if matches else "2024-06-26")
                self.assertEqual(item.url, official if matches else url)
                self.assertEqual([f.role for f in item.attachments],
                                 ["page_html", "policy_attachment", "contest_reprint"] if matches else ["contest_reprint", "attachment_hint"])
                if matches:
                    self.assertEqual(item.attachments[1].url, "https://kjj.wuhan.gov.cn/wmfw/tzgg/202406/form.docx")
                    self.assertIn(official, item.aliases)
                entries.append(item)
        db = Database(Path(self.enterContext(TemporaryDirectory())) / "dipa.sqlite3")
        self.addCleanup(db.engine.dispose)
        db.initialize()
        with db.write() as conn:
            for item in entries:
                upsert_entry(conn, "shanghai_policies", item)
            row = conn.execute(select(records["policies"])).mappings().one()
        self.assertEqual(row["source_url"], official)
        self.assertEqual(row["values"]["申报截止时间"], "2024-06-28")

    def test_dipa_detail_replays_from_cached_http_response(self):
        folder = self.enterContext(TemporaryDirectory())
        db = Database(Path(folder) / "dipa.sqlite3")
        self.addCleanup(db.engine.dispose)
        db.initialize()
        self.ctx.db = db
        url = "https://www.dipa.cn/tzgg/notice.htm"
        with patch.object(self.collector, "cached", side_effect=lambda mime, **_: [(url, url, self.dipa_detail())] if mime == "text/html" else []), \
             patch.object(self.collector, "fetch", side_effect=AssertionError("回放应保持离线")):
            self.collector.replay()
        entry, = [call.args[0] for call in self.ctx.emit.call_args_list]
        self.assertEqual(entry.values["政策发布时间"], "2026-06-01")
        self.assertFalse(entry.attachments[1].fetchable)
        self.ctx.failure.assert_not_called()

    def test_startup_official_discovery_preserves_edition_and_filters_result_notice(self):
        event = {"name": "类脑智能专业赛", "type": "professional", "extend": json.dumps({"href": "/competition/brain"})}
        notice = {"id": "100", "title": "2040年创·在上海大赛征集通知", "publishDate": "2040-05-02", "linkType": 0}
        result = notice | {"id": "101", "title": "创·在上海大赛入围名单公示"}
        venue = notice | {"id": "102", "title": "关于征集创·在上海国际创新创业大赛复赛分赛点的通知"}
        feeds = {
            startup_sh.ANNOUNCEMENTS: {"list": [notice, result, venue], "total": 3},
            startup_sh.PROFESSIONAL: [event | {"year": 2040}, event | {"year": 2041},
                                      event | {"year": 2042, "extend": '{"href":"https://example.com/"}'}],
        }
        with patch.object(self.collector, "fetch", side_effect=lambda url, **_: json.dumps({"code": 0, "data": feeds[url]})):
            articles = list(self.collector.startup_articles())
        self.assertEqual(articles, [(startup_sh.SITE + "/cyds/article?id=100", "2040-05-02"),
                                    (startup_sh.SITE + "/cyds/competition/brain?year=2041", "")])
        self.ctx.failure.assert_not_called()

    def test_browser_checks_each_redirect_destination(self):
        browser = JSBrowser({"max_response_bytes": 4096})
        url = "https://example.com/policy"
        session = Mock()
        initial = {"requestId": "1", "resourceType": "Document", "request": {"url": url, "method": "GET"}}
        redirected = initial | {"requestId": "2", "redirectedRequestId": "1",
                                "request": {"url": "https://example.org/other", "method": "GET"}}
        with patch("app.collectors.js_browser.checked_addresses", return_value=["93.184.216.34"]) as check_dns:
            browser.check_request(session, initial, urlsplit(url))
            browser.check_request(session, redirected, urlsplit(url))
        self.assertEqual([call.args for call in session.send.call_args_list], [
            ("Fetch.continueRequest", {"requestId": "1"}),
            ("Fetch.failRequest", {"requestId": "2", "errorReason": "BlockedByClient"}),
        ])
        check_dns.assert_called_once_with("example.com", 443, ())

    def test_browser_rejects_error_html_before_rendered_snapshot(self):
        browser = JSBrowser({"max_response_bytes": 4096})
        page = Mock()
        page.goto.return_value = SimpleNamespace(ok=False, status=404)
        browser._context = Mock(new_page=Mock(return_value=page))
        with patch.object(browser, "_ensure_open"), self.assertRaisesRegex(ValueError, "404"):
            browser.fetch_html("https://example.com/policy")
        session = browser._context.new_cdp_session.return_value
        session.on.assert_called_once()
        session.send.assert_called_once_with("Fetch.enable", {"patterns": [{"urlPattern": "*", "requestStage": "Request"}]})
        page.content.assert_not_called()

    def test_browser_ignores_queued_request_events_when_closing_the_page(self):
        browser = JSBrowser({"max_response_bytes": 4096}, wait_ms=0)
        url = "https://example.com/policy"
        page = Mock(url=url, content=Mock(return_value="<article>公开通知</article>"))
        page.goto.return_value = SimpleNamespace(ok=True)
        browser._context = Mock(new_page=Mock(return_value=page))
        session = browser._context.new_cdp_session.return_value
        request = {"requestId": "queued", "resourceType": "Script", "request": {"url": url, "method": "GET"}}
        page.close.side_effect = lambda: session.on.call_args.args[1](request)
        with patch.object(browser, "_ensure_open"), patch.object(browser, "check_request") as check:
            self.assertEqual(browser.fetch_html(url), page.content.return_value)
        check.assert_not_called()

    def test_wechat_direct_connection_error_falls_back_without_masking_both_errors(self):
        from app.collectors.base import FetchError

        url = "https://mp.weixin.qq.com/s/venture-course"
        self.collector.options["wechat_links"] = url
        with patch.object(self.collector, "fetch", side_effect=FetchError("网络请求失败（ConnectTimeout）")), \
             patch.object(self.collector, "_js_browser") as browser:
            render = browser.return_value.fetch_html
            render.return_value = "<div>rendered</div>"
            self.assertEqual(self.collector.article_html(url), b"<div>rendered</div>")
            render.side_effect = RuntimeError("浏览器未能加载公开页面")
            with self.assertRaisesRegex(RuntimeError, "ConnectTimeout.*浏览器未能加载公开页面"):
                self.collector.article_html(url)

    def test_wechat_browser_accepts_tracking_changes_and_rejects_other_articles(self):
        browser = JSBrowser({"max_response_bytes": 4096}, wait_ms=0)
        url = "https://mp.weixin.qq.com/s?__biz=account&mid=1234&idx=1&sn=check"
        page = Mock(content=Mock(return_value="<article>公开通知</article>"))
        page.goto.return_value = SimpleNamespace(ok=True)
        browser._context = Mock(new_page=Mock(return_value=page))
        with patch.object(browser, "_ensure_open"):
            page.url = "https://mp.weixin.qq.com/s?mid=1234&sn=check&idx=1&__biz=account&chksm=token&from=timeline"
            self.assertEqual(browser.fetch_html(url), page.content.return_value)
            page.url = page.url.replace("mid=1234", "mid=5678")
            with self.assertRaisesRegex(ValueError, "其他地址"):
                browser.fetch_html(url)

    def test_startup_browser_waits_for_public_details_after_login_callback(self):
        browser = JSBrowser({"max_response_bytes": 4096}, wait_ms=0)
        url = startup_sh.SITE + "/cyds/competition/zhangjiang-cup-silicon-photonics?year=2026"
        page = Mock(url=startup_sh.SITE + "/cyds/sso-callback?error=login_required")
        page.goto.return_value = SimpleNamespace(ok=True)
        page.content.return_value = "<article>张江杯硅光创新创业大赛</article>"
        browser._context = Mock(new_page=Mock(return_value=page))

        def return_to_details(match, **_):
            self.assertFalse(match(page.url))
            self.assertFalse(match(url.replace("2026", "2025")))
            self.assertFalse(match(url.replace("zhangjiang-cup-silicon-photonics", "ai-instrument-innovation")))
            self.assertTrue(match(url))
            page.url = url

        page.wait_for_url.side_effect = return_to_details
        with patch.object(browser, "_ensure_open"):
            self.assertEqual(browser.fetch_html(url), page.content.return_value)
        page.wait_for_url.assert_called_once()

    def test_startup_browser_keeps_rejecting_a_different_final_page(self):
        browser = JSBrowser({"max_response_bytes": 4096}, wait_ms=0)
        url = startup_sh.SITE + "/cyds/competition/zhangjiang-cup-silicon-photonics?year=2026"
        for address in (startup_sh.SITE + "/cyds/home", url.replace("2026", "2025"),
                        url.replace("www.startup-sh.cn", "example.org")):
            with self.subTest(address=address):
                page = Mock(url=address)
                page.goto.return_value = SimpleNamespace(ok=True)
                browser._context = Mock(new_page=Mock(return_value=page))
                with patch.object(browser, "_ensure_open"), self.assertRaisesRegex(ValueError, "返回了其他地址"):
                    browser.fetch_html(url)
                page.wait_for_url.assert_not_called()
                page.content.assert_not_called()

    def test_startup_callback_timeout_retries_once_in_a_fresh_browser_session(self):
        url = startup_sh.SITE + "/cyds/competition/guangming-cup-agri-food?year=2026"
        callback = startup_sh.SITE + "/cyds/sso-callback?error=login_required"
        rendered = "<article>光明杯智汇农业食创未来创新创业大赛</article>"
        for recovered in (True, False):
            with self.subTest(recovered=recovered):
                browser = JSBrowser({"max_response_bytes": 4096}, wait_ms=0)
                first = Mock(url=callback)
                second = Mock(url=url if recovered else callback)
                for page in (first, second):
                    page.goto.return_value = SimpleNamespace(ok=True)
                    page.wait_for_url.side_effect = TimeoutError("赛事回调未返回")
                second.content.return_value = rendered
                contexts = [Mock(new_page=Mock(return_value=p)) for p in (first, second)]

                def ensure_open():
                    browser._context = contexts[browser._ensure_open.call_count - 1]

                with patch.object(browser, "_ensure_open", side_effect=ensure_open), \
                     patch.object(self.collector, "_js_browser", return_value=browser), \
                     patch.object(self.collector, "snapshot") as snapshot:
                    if recovered:
                        self.assertEqual(self.collector.article_html(url), rendered.encode())
                        snapshot.assert_called_once()
                        self.assertEqual(snapshot.call_args.args[2], rendered.encode())
                    else:
                        with self.assertRaisesRegex(ValueError, "等待赛事官网返回原详情页失败"):
                            self.collector.article_html(url)
                        snapshot.assert_not_called()
                for page in (first, second):
                    page.goto.assert_called_once_with(url, wait_until="domcontentloaded", timeout=browser.timeout_ms)
                    page.close.assert_called_once()
                contexts[0].close.assert_called_once()
                contexts[1].close.assert_not_called()
                first.content.assert_not_called()

    def test_policy_listings_and_cloud_share_the_configured_cap(self):
        self.collector.options["max_policies"] = 1
        url = "https://kjy.ecnu.edu.cn/policy/page.htm"
        raw = ('<meta charset="utf-8"><h1>扶持政策申报通知</h1><article>'
               '<p>请符合本区注册条件的中小企业按规定提交申请材料，项目团队须提供申报书和佐证资料。</p></article>').encode()
        with patch.object(self.collector, "articles", return_value=[(url, "2040-02-01")]), \
             patch.object(self.collector, "article_html", return_value=raw), \
             patch.object(self.collector, "fetch", side_effect=AssertionError("网页入口已用完采集限额")):
            self.collector.collect()
        self.ctx.emit.assert_called_once()
        self.assertTrue(self.ctx.partial)

    def test_startup_recognizes_closed_signup_without_inventing_a_date(self):
        url = startup_sh.SITE + "/cyds/competition/sinan-4th-semiconductor?year=2026"
        title = "司南杯第四代半导体创新创业大赛"
        self.collector.startup_events[url] = (title, "2026", {"registrationTime": "2026年5月中旬-7月初"})
        html = ("<meta charset='utf-8'><button>报名已结束</button><div><div id='intro'>"
                "<p>参赛团队须提交完整的技术方案和项目说明，报名时间以官网显示为准。</p></div></div>").encode()
        entry, = self.collector.entries(url, html, "")
        values = record_view("policies", {"values": entry.values}, as_of="2026-12-11")["values"]
        self.assertFalse(values["申报开始时间"])
        self.assertFalse(values["申报截止时间"])
        self.assertEqual(values["申报状态"], "已截止")
        self.assertIn("官网报名已结束", values["状态"])

    def test_cancelled_policy_discovery_does_not_count_a_source_failure(self):
        self.collector.config = self.config | {"listings": [self.listing()], "cqc_news": None, "startup_sh": False}
        with patch.object(self.collector, "html", side_effect=Cancelled), self.assertRaises(Cancelled):
            list(self.collector.articles())
        self.ctx.failure.assert_not_called()

    def test_cancelled_cloud_request_does_not_count_a_source_failure(self):
        with patch.object(self.collector, "fetch", side_effect=Cancelled), self.assertRaises(Cancelled):
            self.collector.collect_ssme_cloud(self.config["ssme_cloud"])
        self.ctx.failure.assert_not_called()

    def test_cancelled_cloud_emission_does_not_count_a_source_failure(self):
        body = json.dumps({"data": {"respData": {"dataList": [{"name": "创业政策"}]}}})
        with patch.object(self.collector, "fetch", return_value=body), \
             patch.object(self.collector, "cloud_entries", side_effect=Cancelled), self.assertRaises(Cancelled):
            self.collector.collect_ssme_cloud(self.config["ssme_cloud"])
        self.ctx.failure.assert_not_called()

    def test_startup_professional_uses_posted_registration_and_archives_template(self):
        url = startup_sh.SITE + "/cyds/competition/brain?year=2040"
        pdf = "https://content.westartglobal.com/2040/template.pdf"
        title = "创在上海国际创新创业大赛类脑智能专业赛"
        self.collector.startup_events[url] = (title, "2040", {"registrationTime": "2040.5.24-7.20",
                                                                "templateUrl": {"promise": {"team": pdf}}})
        html = ('<title>创在上海国际创新创业大赛官网</title><div><div id="intro"><h2>赛题设置（5+1）</h2>'
                '<p>1个综合应用赛道，面向智慧城市和具身智能等领域开展项目征集。</p></div>'
                '<div id="participants"><h2>参赛对象</h2><p>申报人须为境内依法注册的企业并提交完整的项目资料。</p></div>'
                '<div id="policy"><h2>奖项设置</h2><p>获一等奖的团队给予10万元奖励。</p></div></div>').encode()
        entry, = self.collector.entries(url, html, "")
        self.assertEqual(entry.values["政策名称"], title)
        self.assertEqual(entry.values["政策类型"], "大赛政策")
        self.assertEqual(entry.values["政策发布时间"], "")
        self.assertEqual(entry.values["申报开始时间"], "2040-05-24")
        self.assertEqual(entry.values["申报截止时间"], "2040-07-20")
        self.assertIn("赛道与组别", entry.values["政策摘要"])
        self.assertEqual(entry.attachments[0].content, html)
        self.assertEqual(entry.attachments[1].url, pdf)
        self.collector.startup_events[url][2]["registrationTime"] = "2040年5月24日-7月初"
        fuzzy, = self.collector.entries(url, html, "")
        self.assertEqual(fuzzy.values["申报截止时间"], "")
        self.collector.startup_events[url][2]["registrationTime"] = "2040.5.24-7.20"
        layout = '<div><span>报名日期</span><span>2040年5月-6月</span></div><div class="lg:col-span-9"><div>'
        variant = html.decode().replace('<div><div id="intro">', layout).replace("赛题设置（5+1）", "（2）赛道安排 — 两大赛道")
        detail, = self.collector.entries(url, variant.encode(), "")
        self.assertIn("赛道与组别", detail.values["政策摘要"])
        self.assertEqual(detail.values["申报截止时间"], "")

    def test_startup_collects_named_competition_templates_once(self):
        url = startup_sh.SITE + "/cyds/competition/sensing-innovation?year=2026"
        root = "https://content.westartglobal.com/2026/"
        details = {"commitmentTemplateFile": {"path": root + "a.doc", "name": "大赛承诺书.doc"},
                   "bpTemplateFiles": [{"path": root + "b.pptx", "name": "大赛PPT模板.pptx"},
                                       {"path": root + "c.doc", "name": "商业计划书建议大纲.doc"},
                                       {"path": "https://example.org/wrong.doc", "name": "其他文档.doc"}],
                   "applicationTemplateFile": root + "a.doc"}
        self.collector.startup_events[url] = ("国际智能传感新质创新大赛", "2026", details)
        raw = '<meta charset="utf-8"><div><div id="intro">参赛团队应如实填报大赛报名材料。</div></div>'.encode()
        entry, = self.collector.entries(url, raw, "")
        self.assertEqual([a.filename for a in entry.attachments[1:]],
                         ["大赛承诺书.doc", "大赛PPT模板.pptx", "商业计划书建议大纲.doc"])
        self.assertNotIn("商业计划书建议大纲", entry.values["政策摘要"])

    def test_startup_topic_dialogs_are_distinct_replayable_attachments(self):
        url = startup_sh.SITE + "/cyds/competition/brain-like-intelligence?year=2026"
        template = "https://content.westartglobal.com/template.docx"
        self.collector.startup_events[url] = ("创在上海类脑智能专业赛", "2026", {"applicationTemplateFile": template})
        page = Mock(url=url)
        page.goto.return_value = SimpleNamespace(ok=True)
        page.content.return_value = ('<html><body><div><div id="intro">参赛对象为有意在上海创业的团队，'
                                     '请按赛题要求报名参赛并提交完整的项目资料。</div>'
                                     '<div id="attachments">赛题附件</div></div></body></html>')
        cards, dialog = Mock(), Mock()
        page.locator.side_effect = lambda selector: cards if selector == "#attachments button" else dialog
        cards.all_inner_texts.return_value = [f"附件 {n}\n课题{n}\n查看详情" for n in range(1, 7)]
        details = [f'<h2>附件 {n}：课题{n}</h2><p onclick="bad()">独立正文{n}</p><button>我已了解</button>'
                   for n in range(1, 7)]
        details[1] += ('<img src="/IMG_DEFAULT.webp" data-topic-src="//content.westartglobal.com/a.png"><script>bad()</script>'
                       '<a href="https://example.org/data">数据集</a><a href="javascript:bad()">危险链接</a>')
        browser = JSBrowser(self.collector.http, wait_ms=0)
        browser._context = Mock(new_page=Mock(return_value=page))
        fetch = Mock(return_value=httpx.Response(200, content=b"\x89PNG\r\n\x1a\nimage"))
        with patch.object(self.collector, "_js_browser", return_value=browser), patch.object(self.collector, "snapshot"), \
             httpx.Client(transport=httpx.MockTransport(fetch)) as self.collector.client:
            dialog.inner_html.side_effect = details
            raw = self.collector.article_html(url)
            entry, = self.collector.entries(url, raw, "")
            self.assertEqual(len(entry.attachments), 8)
            self.assertEqual(entry.attachments[1].url, template)
            self.assertEqual(len({item.url for item in entry.attachments}), 8)
            self.assertNotIn("独立正文", entry.values["政策摘要"])
            for n, item in enumerate(entry.attachments[2:], 1):
                self.assertEqual(item.role, "policy_attachment")
                self.assertEqual(item.filename, f"附件{n} 课题{n}.html")
                self.assertIn(item.filename, entry.values["政策附件"])
                self.assertIn(f"独立正文{n}", item.content.decode())
                self.assertNotIn("bad()", item.content.decode())
                self.assertNotIn("我已了解", item.content.decode())
            self.assertIn(b"data:image/png;base64,", entry.attachments[3].content)
            self.assertIn(b"https://example.org/data", entry.attachments[3].content)
            replay, = self.collector.entries(url, raw, "")
            self.assertEqual(replay.attachments, entry.attachments)
            fetch.assert_called_once()
            self.assertEqual(str(fetch.call_args.args[0].url), "https://content.westartglobal.com/a.png")
            dialog.inner_html.side_effect = [details[0], details[0], TimeoutError(), *details[3:]]
            partial, = self.collector.entries(url, self.collector.article_html(url), "")
            self.assertEqual([item.filename for item in partial.attachments[2:]],
                             [f"附件{n} 课题{n}.html" for n in (1, 4, 5, 6)])
            self.assertEqual(self.ctx.log.call_count, 2)

    def test_leye_putuo_validates_public_link_author_and_policy_content(self):
        url = "https://mp.weixin.qq.com/s/example"
        self.collector.config = self.config | {"listings": [], "direct_urls": [], "cqc_news": None, "startup_sh": False,
                                             "leye_putuo_articles": [url + "?from=timeline", url, "https://example.com/login"]}
        self.assertEqual(list(self.collector.articles()), [(url, "")])
        self.ctx.failure.assert_called_once()
        raw = ('<meta charset="utf-8"><h1 id="activity-name">普陀区创业场地补贴申请通知</h1>'
               '<a id="js_name">乐业普陀</a><em id="publish_time">2040年4月1日 17:15</em>'
               '<div id="js_content"><p>申请条件：申请企业须在普陀区注册并实际经营满两年。</p>'
               '<p>申请截止时间：2040年4月30日。</p><a href="/forms/template.pdf">申报表</a></div>')
        entry, = self.collector.entries(url, raw.encode(), "")
        self.assertEqual(entry.values["来源"], "乐业普陀微信公众号")
        self.assertEqual(entry.values["发布部门"], "乐业普陀微信公众号")
        self.assertEqual(entry.values["政策发布时间"], "2040-04-01")
        self.assertEqual(entry.values["申报截止时间"], "2040-04-30")
        self.assertEqual(entry.attachments[1].filename, "申报表.pdf")
        with self.assertRaisesRegex(ValueError, "其他公众号"):
            list(self.collector.entries(url, raw.replace("乐业普陀", "另一个账号").encode(), ""))
        result = raw.replace("普陀区创业场地补贴申请通知", "喜报｜上海市级重点创业孵化载体名单出炉")
        self.assertEqual(list(self.collector.entries(url, result.encode(), "")), [])

    def test_wechat_notice_extracts_latest_submission_day_and_signed_issuer(self):
        url = "https://mp.weixin.qq.com/s/subsidy-deadline"
        title = "关于普陀区有关就业补贴申报截止时间的通知"
        raw = (f'<meta charset="utf-8"><h1 id="activity-name">{title}</h1>'
               '<a id="js_name">乐业普陀</a><em id="publish_time">2026年12月11日</em><div id="js_content">'
               '<p>按照原有就业促进规定，现将本次补贴申报截止时间及办理事项通知如下。</p>'
               '<p>三、上述补贴应在各项目规定的申报期限内提出申请，最迟不得晚于2026年12月31日（含当日）'
               '提交完整、符合要求的申请材料并完成补正。</p>'
               '<p>普陀区就业促进中心</p><p>2026年11月10日</p><p>咨询电话：12345</p></div>').encode()
        entry, = self.collector.entries(url, raw, "", metadata={"manual_wechat": True})
        self.assertEqual(entry.values["政策发布时间"], "2026-12-11")
        self.assertEqual(entry.values["申报截止时间"], "2026-12-31")
        self.assertEqual(entry.values["发布部门"], "普陀区就业促进中心")
        self.assertEqual(entry.values["来源"], "乐业普陀微信公众号")
        self.assertIn("最迟不得晚于", entry.policy_evidence["申报截止时间"]["原句"])
        self.assertIn("2026-12-31", entry.values["政策摘要"])

    def test_wechat_results_and_consultation_ads_are_skipped_before_archive(self):
        cases = (("公示 | 普陀区高技能人才培训补贴", "经审核，现对补贴个人予以公示，接受社会监督。"),
                 ("公示｜见习实践补贴公示名单", "现将补贴名单予以公示，接受社会监督。"),
                 ("创业指导专家“面对面”诚邀各位创业者报名！", "将组织开展国际志愿者日活动，欢迎报名。"))
        for title, body in cases:
            with self.subTest(title=title):
                raw = (f'<meta charset="utf-8"><h1 id="activity-name">{title}</h1><a id="js_name">乐业普陀</a>'
                       f'<div id="js_content"><p>{body}</p></div>').encode()
                self.assertEqual(list(self.collector.entries("https://mp.weixin.qq.com/s/article", raw, "",
                                                            metadata={"manual_wechat": True})), [])

    def test_learning_notice_links_are_discovered_in_configured_official_listings(self):
        url = "https://www.shpt.gov.cn/bm-ms/index.html"
        listing = next(item for item in self.config["listings"] if item["url"] == url)
        page = BeautifulSoup(
            '<a href="/bm-ms/202612/001.html">科技成果转化实务讲座</a>'
            '<a href="/bm-ms/202612/002.html">第六期公益课开课通知</a>'
            '<a href="/bm-ms/202612/003.html">活动回顾｜创业讲堂</a>'
            '<a href="/bm-ms/202612/004.html">市级招聘会公告</a>'
            '<a href="https://other.example/bm-ms/202612/006.html">创业公开课</a>', "lxml")
        links = list(self.collector.listing_links(url, page, listing))
        self.assertEqual([target for target, _ in links], [
            "https://www.shpt.gov.cn/bm-ms/202612/001.html", "https://www.shpt.gov.cn/bm-ms/202612/002.html",
        ])
        course = ('<meta charset="utf-8"><h1>第六期公益课开课通知</h1><article>'
                  '<p>本期公益课主题为科技创业与成果转化。欢迎有意创业的学生参加并与主讲人交流。</p>'
                  '<p>课程安排</p><p>时 间</p><p>2026年12月23日。</p><p>地 点</p><p>科技园报告厅。</p></article>')
        entry, = self.collector.entries(links[-1][0], course.encode(), "2026-12-01")
        self.assertEqual(entry.values["政策类型"], "创业创新活动")
        self.assertFalse(entry.values["申报截止时间"])
        self.assertIn("科技园报告厅", entry.values["政策摘要"])
        unrelated = course.replace("科技创业与成果转化。欢迎有意创业的学生参加", "日常运动与健康。欢迎学生参加")
        self.assertEqual(list(self.collector.entries(links[-1][0], unrelated.encode(), "2026-12-01")), [])

    def test_course_catalogs_and_past_training_reports_do_not_become_learning_activities(self):
        url = "https://www.shpt.gov.cn/bm-ms/202612/011.html"
        catalog = ("关于征集上海中青年工程师创新创业大赛专题讲座课程和专业指导基地的通知",
                   "<p>请各单位推荐课程目录与指导基地，作为后续培育资源。</p>")
        report = ("科技园举办创业实务专题培训", "<p>日前，科技园举办创业实务培训，活动共有多家企业参加。</p>")
        for title, body in (catalog, report):
            with self.subTest(title=title):
                raw = f'<meta charset="utf-8"><h1>{title}</h1><article>{body}</article>'.encode()
                entries = list(self.collector.entries(url, raw, "2026-12-01"))
                self.assertFalse(any(row.values["政策类型"] == "创业创新活动" for row in entries))

    def test_training_recap_and_next_session_are_distinct(self):
        url = "https://kjy.ecnu.edu.cn/1f/b4/c46020a794548/page.htm"
        raw = ('<meta charset="utf-8"><h1>科技园举办年末财税风险防控专题培训</h1><article>'
               '<p>为帮助创业企业了解财税政策，科技园主办的年末财税风险防控与实操精讲成功举办。</p>')
        self.assertEqual(list(self.collector.entries(url, (raw + "</article>").encode(), "2026-11-19")), [])
        notice = raw + "<p>下一期开始报名，欢迎创业者参与。</p></article>"
        entry, = self.collector.entries(url, notice.encode(), "2026-11-19")
        self.assertEqual(entry.values["政策类型"], "创业创新活动")

    def test_course_project_solicitation_uses_submission_deadline(self):
        self.config["collection_scope"]["from_year"] = 2025
        url = "https://rsj.sh.gov.cn/trsrc_17739/20250820/t0035_1434982.html"
        raw = ('<meta charset="utf-8"><h1>关于征集2025年专业技术人员能力提升项目公需科目课程和专业科目课程的通知</h1>'
               '<article><p>专业科目课程包括科技创新等领域，课程开发项目资助不超过10万元。</p>'
               '<p>可推荐2025年1月1日以来已开发的课程，并于9月15日前报送选题征集表（见附件1）。</p></article>')
        entry, = self.collector.entries(url, raw.encode(), "2025-08-18")
        self.assertNotEqual(entry.values["政策类型"], "创业创新活动")
        self.assertEqual(entry.values["申报截止时间"], "2025-09-15")
        self.assertIn("报送选题征集表", entry.policy_evidence["申报截止时间"]["原句"])

    def test_wechat_learning_uses_explicit_registration_and_preserves_the_original(self):
        url = "https://mp.weixin.qq.com/s/venture-class"
        title = "创业扶持政策宣讲会暨实战课程报名"
        raw = (f'<meta charset="utf-8"><h1 id="activity-name">{title}</h1><a id="js_name">乐业普陀</a>'
               '<div id="js_content"><p>本期活动面向在校大学生和早期创业团队，围绕市场验证及创业支持方案开展线下分享。</p>'
               '<p>报名时间：</p><p>2026年12月10日至12月18日。</p><p>课程时间：2026年12月21日。</p>'
               '<p>课程地点：大学科技园。</p><p>主讲人：李老师。</p>'
               '<p><a href="https://[invalid">点击报名</a></p>'
               '<p><a href="https://kjy.ecnu.edu.cn/registration">点击报名</a></p>'
               '<a href="/courses/outline.pdf">课程大纲</a></div>').encode()
        for metadata in (None, {"manual_wechat": True}):
            with self.subTest(metadata=metadata):
                entry, = self.collector.entries(url, raw, "2026-12-02", metadata=metadata)
                self.assertEqual(entry.values["政策类型"], "创业创新活动")
                self.assertEqual(entry.values["申报开始时间"], "2026-12-10")
                self.assertEqual(entry.values["申报截止时间"], "2026-12-18")
                self.assertIsNone(entry.values["政策有效性"])
                for expected in ("2026年12月21日", "大学科技园", "李老师", "https://kjy.ecnu.edu.cn/registration"):
                    self.assertIn(expected, entry.values["政策摘要"])
                self.assertEqual(entry.attachments[0].content, raw)
                self.assertEqual(entry.attachments[1].filename, "课程大纲.pdf")

    def test_wechat_training_keeps_both_sessions_and_numbered_audience(self):
        url = "https://mp.weixin.qq.com/s/venture-class"
        raw = ('<meta charset="utf-8"><h1 id="activity-name">普陀创业培训创始人训练营正在招募中</h1>'
               '<a id="js_name">乐业普陀</a><div id="js_content"><p>02 培训对象</p>'
               '<p>1. 科技型企业创始人；</p><p>2. 科创类项目联合创始人。</p><p>03 课程安排</p>'
               '<p>培训时间：</p><p>10月23日-25日 9:00-16:30</p><p>10月29日-11月1日 9:00-16:30</p>'
               '<p>培训地址：普陀区（录取后另行通知）</p></div>').encode()
        entry, = self.collector.entries(url, raw, "2026-10-13")
        self.assertIn("科技型企业创始人", entry.values["支持对象"])
        self.assertIn("联合创始人", entry.values["支持对象"])
        self.assertNotIn("课程安排", entry.values["支持对象"])
        self.assertIn("10月29日-11月1日", entry.values["政策摘要"])
        self.assertFalse(entry.values["申报截止时间"])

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

    def test_government_numbered_pages_continue_without_next_anchor(self):
        url = "https://www.shpt.gov.cn/bm-ms/index.html"
        listing = self.listing(numbered_pages=True) | {"url": url}
        page = '<script>$(".pagination").pagination({totalPage: 2});</script>'
        result = self.articles({url: '<a href="/bm-ms/a.html">创业星报名通知</a>' + page,
                               url.replace("index.html", "index_2.html"): '<a href="/bm-ms/b.html">女性创新创业大赛报名通知</a>' + page}, listing)
        self.assertEqual([target for target, _ in result], ["https://www.shpt.gov.cn/bm-ms/a.html", "https://www.shpt.gov.cn/bm-ms/b.html"])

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
        self.assertEqual(result, [])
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

    def test_requested_competitions_have_rolling_discovery_paths(self):
        cases = (
            ("/kyjhxm/xmsb/", "2040年创・在上海国际创新创业大赛征集通知", "/zwgk/kyjhxm/xmsb/20400304/notice.html"),
            ("matchDynamic.do", "创客上海2040赛事及权益说明", "/public/news!loadNewsDetail.do?id=2040"),
            ("/tzb/notice", "第四十届挑战杯中国大学生创业计划竞赛报名通知", "/article/40/"),
            ("/Article/Search.aspx", "2040年海聚英才全球创新创业大赛正式开启报名", "/Article/204004/204004080001.shtml"),
            ("/tgwyrsb_17088/", "第四十届中国创翼创业创新大赛上海选拔赛报名通知", "/tgwyrsb_17088/20400409/t0035_2000000.html"),
            ("/nw17239/", "创青春上海青年创新创业大赛普陀赛区开启报名", "/nw17239/20400409/notice.html"),
            ("dipa.cn", "2040全国颠覆性技术创新大赛征集通知", "/tzgg/4c2f02a9c5d441efac88.htm"),
            ("fwh.shnu.edu.cn", "关于开展2040年上海市女大学生创新创业大赛的通知", "/0c/e6/c16613a855270/page.htm"),
            ("/bm-ms/", "普陀区创业星选拔计划正式报名啦！", "/bm-ms/20400409/000001.html"),
            ("/bm-ms/", "普陀区女性创业大赛开启，欢迎来赛！", "/bm-ms/20400409/000002.html"),
            ("/bm-ms/", "乐业普陀来解惑！初创企业如何申请创业补贴？", "/bm-ms/20400409/000003.html"),
        )
        for source, title, href in cases:
            with self.subTest(source=source, title=title):
                listing = next(item for item in self.config["listings"] if source in item["url"])
                self.assertEqual(len(self.links(f'<li><a href="{href}">{title}</a>2040-04-09</li>', listing)), 1)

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

    def test_cloud_page_override_stops_on_total_and_repeated_page(self):
        cfg = self.config["ssme_cloud"] | {"max_pages": 1, "areas": ["上海市"], "categories": ["申报通知"], "page_size": 1}
        self.collector.options["policy_page_limit"] = 4

        def page(code, total):
            return json.dumps({"data": {"respData": {"dataList": [{"code": code}], "total": total}}}).encode()

        with patch.object(self.collector, "fetch", side_effect=[page("x", 2), page("y", 2)]) as fetch:
            self.collector.collect_ssme_cloud(cfg)
            self.assertEqual(fetch.call_count, 2)
            self.assertFalse(self.ctx.partial)
        with patch.object(self.collector, "fetch", return_value=page("x", 8)) as fetch:
            self.collector.collect_ssme_cloud(cfg)
            self.assertEqual(fetch.call_count, 2)
            self.assertTrue(self.ctx.partial)

    def test_cloud_discovery_does_not_send_year_or_date_filters(self):
        cfg = self.config["ssme_cloud"] | {"max_pages": 1, "areas": ["上海市"], "categories": ["申报通知"]}
        raw = json.dumps({"data": {"respData": {"dataList": []}}}).encode()
        with patch.object(self.collector, "fetch", return_value=raw) as fetch:
            self.collector.collect_ssme_cloud(cfg)
        body = fetch.call_args.kwargs["json_body"]
        self.assertIsNone(body["name"])
        self.assertFalse(any("year" in key.lower() or "date" in key.lower() for key in body))

    def test_cqc_public_announcements_discover_details_and_replay_offline(self):
        cfg = self.config["cqc_news"]
        title = "第二十九届中国青年创青春大赛报名通知"
        listing = json.dumps({"code": 1, "data": [{"id": 40, "title": title},
                             {"id": 41, "title": "中国青年创青春大赛获奖名单"}]}).encode()
        data = json.dumps({"code": 1, "data": {"title": title, "publish_time": 1787980436,
            "content": "<p>一、赛道设置</p><p>数字经济赛道。</p><p>二、参赛要求</p><p>团队人数须不超过5人。</p>"}}).encode()
        url = cfg["detail_url"] + "?id=40"
        with patch.object(self.collector, "fetch", return_value=listing):
            self.assertEqual(list(self.collector.cqc_articles(cfg)), [(url, "")])
        notice, = self.collector.entries(url, data, "")
        self.assertEqual(notice.values["政策发布时间"], "2026-08-29")
        self.assertIn("数字经济赛道", notice.values["政策摘要"])
        directory = self.enterContext(TemporaryDirectory())
        db = Database(Path(directory) / "cqc.sqlite3")
        self.addCleanup(db.engine.dispose)
        db.initialize()
        self.ctx.db = db
        cache = [(cfg["list_url"] + "?search=", listing), (url, data)]
        with patch.object(self.collector, "cached", side_effect=lambda mime, **_: cache if mime == "application/json" else []), \
             patch.object(self.collector, "fetch", side_effect=AssertionError("快照重解析应保持离线")):
            self.collector.replay()
        self.ctx.failure.assert_not_called()
        recovered, = [call.args[0] for call in self.ctx.emit.call_args_list]
        self.assertEqual(recovered.values, notice.values)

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
        with patch.object(self.collector, "cached", side_effect=lambda mime, **_: [(u, u, raw) for u, raw in cache] if mime == "text/html" else []), \
             patch.object(self.collector, "fetch", side_effect=AssertionError("不应请求网络")):
            self.collector.replay()
        self.ctx.emit.assert_called_once()
        self.assertEqual(self.ctx.emit.call_args.args[0].values["政策发布时间"], "2030-05-23")
