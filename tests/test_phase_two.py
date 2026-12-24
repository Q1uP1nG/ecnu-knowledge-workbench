import hashlib
import json
import time
import unittest
from io import BytesIO
from itertools import chain, repeat
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from unittest.mock import call, patch
from urllib.parse import unquote
from zipfile import ZIP_STORED, ZipFile

import anyio
from fastapi.testclient import TestClient
from openpyxl import load_workbook
from starlette.requests import ClientDisconnect, Request

from app.attachments import TYPES, store_content
from app.collectors import COLLECTORS
from app.collectors.base import clean
from app.collectors.faculty import profile_key
from app.collectors.js_browser import DetailAddressMismatch, JSBrowser
from app.collectors.notices import NoticeCollector
from app.collectors.openalex import OpenAlexCollector
from app.collectors.policies import PolicyCollector
from app.db import Database, attachments, snapshots
from app.importer import import_xlsx, parse_workbook
from app.export import EXCEL_SHEETS, SCHOOL_KINDS, column_names, policy_excel_values, policy_file_evidence
from app.main import create_app
from app.runner import RunManager
from app.store import Entry, Unit, sync_units, units, upsert_entry
from test_policy_documents import policy_pdf

PAPERS = "ecnu_openalex_papers"
PARK = "ecnu_science_park"


class PhaseTwo(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "test.sqlite3"
        self.app = create_app(self.path)
        self.client = TestClient(self.app)
        self.client.__enter__()
        self.addCleanup(self.client.__exit__, None, None, None)
        self.db = self.app.state.db

    def api(self, method, path, **kwargs):
        return self.client.request(method, "/api/" + path, **kwargs)

    def test_policy_page_limit_is_scoped_to_one_full_run(self):
        endpoint = "sources/shanghai_policies/run"
        with patch.object(self.app.state.scheduler, "enqueue", return_value=17) as enqueue:
            for body in ({"mode": "full", "policy_page_limit": 101}, {"policy_page_limit": 5},
                         {"mode": "full", "policy_page_limit": 5, "replay_cache": True}):
                self.assertEqual(self.api("POST", endpoint, json=body).status_code, 422)
            enqueue.assert_not_called()
            response = self.api("POST", endpoint, json={"mode": "full", "policy_page_limit": 20})
            self.assertEqual(response.status_code, 202)
            self.assertEqual(enqueue.call_args.kwargs["overrides"], {"policy_page_limit": 20})
        self.assertNotIn("policy_page_limit", self.db.source("shanghai_policies")["options"])

    def test_wechat_batch_uses_verified_public_html_even_when_browser_times_out(self):
        urls = [f"https://mp.weixin.qq.com/s/article-{i}" for i in range(5)]

        def direct(collector, url, **options):
            self.assertFalse(options["follow_redirects"])
            self.assertFalse(options["cache_response"])
            collector.response_url = url
            number = urls.index(url)
            return (f'<html><head><meta charset="utf-8"><meta property="og:url" content="{url}"></head>'
                    f'<body><h1 id="activity-name">普陀区创业补贴第{number}批申报通知</h1>'
                    '<a id="js_name">乐业普陀</a><em id="publish_time">2026年10月1日</em>'
                    f'<div id="js_content"><p>第{number}批科技创业企业可在2026年12月20日前提交申报材料。</p>'
                    '</div></body></html>').encode()

        with patch.object(PolicyCollector, "fetch", autospec=True, side_effect=direct), \
             patch.object(JSBrowser, "fetch_html", side_effect=RuntimeError("浏览器未能加载公开页面")) as browser:
            result = RunManager(self.db).execute("shanghai_policies", overrides={"wechat_links": "\n".join(urls)})
        self.assertEqual((result["failed"], result["inserted"]), (0, 5), result)
        browser.assert_not_called()
        with self.db.engine.connect() as conn:
            archived = conn.execute(attachments.select().where(attachments.c.role == "page_html")).mappings().all()
        self.assertEqual({row["source_url"] for row in archived}, set(urls))
        for row in archived:
            self.assertIn(row["source_url"].encode(), (self.db.attachment_root / row["relative_path"]).read_bytes())

    def test_wechat_import_deduplicates_continues_and_archives_policies(self):
        first = "https://mp.weixin.qq.com/s/first-article"
        alias = "https://mp.weixin.qq.com/s?__biz=account&mid=2039&idx=1&sn=other"
        blocked = "https://mp.weixin.qq.com/s/verification"
        second = "https://mp.weixin.qq.com/s?__biz=account&mid=2040&idx=1&sn=signature&chksm=check"
        news = "https://mp.weixin.qq.com/s/news"
        course = "https://mp.weixin.qq.com/s/venture-course"
        title = "关于开展创新型企业项目申报工作的通知"
        course_title = "第六期公益课开课通知"
        pdf = policy_pdf([title, "申报截止时间：2040年5月20日。", "符合条件的单位应按要求提交申报材料。" * 6])

        def article(name, account, body):
            return (f'<html><head><meta charset="utf-8"></head><body><h1 id="activity-name">{name}</h1>'
                    f'<a id="js_name">{account}</a><em id="publish_time">2040年4月1日 17:15</em>'
                    f'<div id="js_content">{body}</div></body></html>')

        pages = {
            blocked: DetailAddressMismatch("浏览器详情页返回了其他地址"),
            second: article(title, "创新项目服务号", f'<a href="/forms/notice.pdf">{title}.pdf</a>'),
            news: article("喜报｜重点创业孵化载体名单出炉", "创新项目服务号", "<p>活动圆满结束。</p>"),
            course: article(course_title, "乐业普陀", "<p>本期公益课为青年创业团队讲解市场验证和科技成果转化的实务方法。</p>"
                            "<p>活动时间：2040年4月20日。</p><p>报名截止时间：2040年4月18日。</p>"),
        }

        def render(url):
            html = pages[url]
            if isinstance(html, Exception):
                raise html
            return html

        def fetch_public(collector, url, *, follow_redirects, cache_response, **options):
            self.assertFalse(follow_redirects)
            self.assertFalse(cache_response)
            collector.response_url = url
            if url not in (first, blocked):
                return b"<html><body>Loading</body></html>"
            html = article("普陀区创业场地补贴申请通知", "乐业普陀", "<p>申请截止时间：12月20日。</p>")
            return html.replace(
                "</head>", f'<link rel="canonical" href="{alias}"><meta property="og:url" content="{first}"></head>'
            ).replace(
                "2040年4月1日 17:15", ""
            ).replace(
                "</body>", '<script>var create_time = "1796721300" * 1;</script></body>'
            ).encode()

        def archive_original(db, original, filename, _context):
            self.assertEqual(original.url, "https://mp.weixin.qq.com/forms/notice.pdf")
            return store_content(db, [pdf], "application/pdf"), filename

        text = "\n".join((f"【创业补贴】{first}?from=timeline。", first, "https://mp.weixin.qq.com.example.com/s/fake",
                          blocked, second, "https://mp.weixin.qq.com/s?idx=1&mid=2040&sn=signature&__biz=account",
                          news, alias, course))
        source_before = self.db.source("shanghai_policies")
        with patch.object(JSBrowser, "fetch_html", side_effect=render) as fetch, \
             patch.object(PolicyCollector, "fetch", autospec=True, side_effect=fetch_public), \
             patch("app.attachments.fetch_original", side_effect=archive_original) as download, \
             patch.object(NoticeCollector, "articles", side_effect=AssertionError("批量导入只处理用户提交的网址")), \
             patch.object(PolicyCollector, "collect_ssme_cloud", side_effect=AssertionError("批量导入不请求服务云")):
            response = self.api("POST", "sources/shanghai_policies/run", json={"wechat_links": text})
            self.assertEqual(response.status_code, 202, response.text)
            run_id = response.json()["id"]
            for _ in range(120):
                result = self.api("GET", f"runs/{run_id}/logs").json()
                if result["run"]["status"] != "running":
                    break
                time.sleep(0.025)
            run = result["run"]
            self.assertEqual(run["mode"], "wechat")
            self.assertEqual((run["status"], run["inserted"], run["failed"], run["skipped"]), ("partial", 3, 2, 4), result)
            self.assertEqual(fetch.call_args_list, [call(blocked), call(second), call(news), call(course)])
            download.assert_called_once()
        self.assertTrue(any(log["level"] == "error" and log["url"] == blocked for log in result["logs"]))
        self.assertTrue(any(log["level"] == "info" and "已从原链接读取" in log["message"] for log in result["logs"]))
        self.assertTrue(any(log["url"] == news and "已读取" in log["message"] and "筛选" in log["message"]
                            for log in result["logs"]))
        self.assertTrue(any(log["level"] == "error" and "第 3 行" in log["message"] for log in result["logs"]))
        source_after = self.db.source("shanghai_policies")
        for key in ("options", "cursor_json", "last_batch_at", "last_synced_at"):
            self.assertEqual(source_before[key], source_after[key])
        records = {row["values"]["政策名称"]: row["values"] for row in self.api("GET", "records/policies").json()["items"]}
        self.assertEqual(set(records), {"普陀区创业场地补贴申请通知", title, course_title})
        self.assertEqual(records["普陀区创业场地补贴申请通知"]["政策发布时间"], "2026-12-08")
        self.assertEqual(records["普陀区创业场地补贴申请通知"]["申报截止时间"], "2026-12-20")
        self.assertEqual(records[title]["来源"], "创新项目服务号微信公众号")
        self.assertEqual(records[title]["发布部门"], "创新项目服务号微信公众号")
        self.assertEqual(records[title]["申报截止时间"], "2040-05-20")
        self.assertEqual(records[course_title]["政策类型"], "创业创新活动")
        self.assertEqual(records[course_title]["申报截止时间"], "2040-04-18")
        bundle = self.api("GET", "export/bundle?scope=policies")
        with ZipFile(BytesIO(bundle.content)) as archive:
            manifest = json.loads(archive.read("manifest.json"))["原件"]
            self.assertEqual([item["种类"] for item in manifest].count("page_html"), 3)
            course_original, = (item for item in manifest if item["标题"] == course_title)
            self.assertEqual(archive.read(course_original["包内"]).decode(), pages[course])
            attachment, = (item for item in manifest if item["种类"] == "policy_attachment")
            self.assertEqual(archive.read(attachment["包内"]), pdf)
        with patch.object(JSBrowser, "fetch_html", side_effect=AssertionError("本地快照重解析无需联网")):
            replay = RunManager(self.db).execute("shanghai_policies", overrides={"replay_cache": True})
        self.assertEqual(replay["failed"], 0, replay)
        self.assertEqual(self.api("GET", "records/policies").json()["total"], 3)

    def test_wechat_import_rejects_empty_oversized_and_wrong_source_batches(self):
        url = "https://mp.weixin.qq.com/s/article"
        for source, payload in ((PARK, {"wechat_links": url}),
                                ("shanghai_policies", {"wechat_links": " \n "}),
                                ("shanghai_policies", {"wechat_links": "\n".join([url] * 51)}),
                                ("shanghai_policies", {"wechat_links": url, "replay_cache": True})):
            with self.subTest(source=source, payload=payload):
                response = self.api("POST", f"sources/{source}/run", json=payload)
                self.assertEqual(response.status_code, 422, response.text)
        self.assertEqual(self.api("GET", "runs").json(), [])

    def test_wechat_import_tries_an_alternative_article_link_after_a_fetch_failure(self):
        url = "https://mp.weixin.qq.com/s?__biz=account&mid=2040&idx=1&sn=signature"
        wrong = url + "&chksm=obsolete"
        raw = ('<meta charset="utf-8"><h1 id="activity-name">创业公开课报名通知</h1>'
               '<a id="js_name">乐业普陀</a><div id="js_content"><p>课程介绍创业与市场验证。</p></div>')
        with patch.object(PolicyCollector, "fetch", return_value=b"<html>Loading</html>"), \
             patch.object(JSBrowser, "fetch_html", side_effect=[RuntimeError("页面未能加载"), raw]) as fetch:
            result = RunManager(self.db).execute("shanghai_policies", overrides={"wechat_links": f"{wrong}\n{url}\n{wrong}"})
        self.assertEqual((result["failed"], result["inserted"], result["skipped"]), (1, 1, 1), result)
        self.assertEqual(fetch.call_args_list, [call(wrong), call(url)])

    def test_policy_exports_exclude_legacy_wechat_results_and_consultation_ads(self):
        cases = (
            ("公示｜普陀区见习实践补贴公示名单", "现将补贴名单予以公示，接受社会监督。", False),
            ("普陀分团创业指导专家“面对面”诚邀创业者报名", "将组织开展国际志愿者日活动，诚邀创业者参加。", False),
            ("公示｜补贴申报名单及下一批申报安排", "经审核名单予以公示，现开展第二批补贴申报。", True),
        )
        with self.db.write() as conn:
            for number, (title, summary, _) in enumerate(cases, 1):
                url = f"https://mp.weixin.qq.com/s/wechat-{number}"
                _, identifier = upsert_entry(conn, "shanghai_policies", Entry("policies", url, {
                    "政策名称": title, "政策摘要": summary, "来源": "乐业普陀微信公众号"}, url), return_id=True)
                stored = store_content(self.db, [b"<p>Original notice</p>"], "text/html", html=True)
                conn.execute(attachments.insert().values(kind="policies", record_id=identifier,
                    role="page_html", identity=url, source_url=url, filename=f"original-{number}.html",
                    fetch_status="downloaded", **stored))
        self.assertEqual(self.api("GET", "records/policies").json()["total"], len(cases))
        expected = [title for title, _, keep in cases if keep]
        standalone = self.api("GET", "export/xlsx?kind=policies")
        bundle = self.api("GET", "export/bundle?scope=policies")
        with ZipFile(BytesIO(bundle.content)) as archive:
            manifest = json.loads(archive.read("manifest.json"))["原件"]
            self.assertEqual([item["标题"] for item in manifest], expected)
            self.assertEqual([name for name in archive.namelist() if name.startswith("attachments/")],
                             [item["包内"] for item in manifest])
            for data in (standalone.content, archive.read("华东师大扶持政策.xlsx")):
                book = load_workbook(BytesIO(data), read_only=True)
                try:
                    rows = list(book.worksheets[0].values)[1:]
                    self.assertEqual([row[0] for row in rows], expected)
                finally:
                    book.close()
        lines = self.api("GET", "export/jsonl/policies").text.splitlines()
        self.assertEqual([json.loads(line)["政策名称"] for line in lines], expected)

    def test_archived_course_deadline_is_read_only_and_consistent_across_exports(self):
        title = "关于征集2025年公需科目课程和专业科目课程的通知"
        url = "https://rsj.sh.gov.cn/course.html"
        raw = (f'<meta charset="utf-8"><h1>{title}</h1><article>'
               '<p>科技创新课程应于9月15日前报送选题征集表。</p></article>').encode()
        with self.db.write() as conn:
            _, ident = upsert_entry(conn, "shanghai_policies", Entry("policies", url, {
                "政策名称": title, "政策类型": "创业创新活动", "政策发布时间": "2025-08-18"}, url), return_id=True)
            stored = store_content(self.db, [raw], "text/html", html=True)
            conn.execute(attachments.insert().values(kind="policies", record_id=ident, role="page_html", identity=url,
                source_url=url, filename="征集通知.html", fetch_status="downloaded", **stored))
        path = f"records/policies/{ident}"
        detail = self.api("GET", path).json()["values"]
        self.assertEqual(detail["申报截止时间"], "2025-09-15")
        detail = self.api("PATCH", path, json={"values": {"发布部门": "科技处"}}).json()["values"]
        self.assertEqual(detail, self.api("GET", path).json()["values"])
        self.assertIn("报送选题征集表", detail["关键字段提取依据"])
        self.assertEqual(detail["申报状态"], "已截止")
        self.assertEqual(self.api("GET", "records/policies").json()["items"][0]["values"], detail)
        self.assertEqual(self.api("GET", "export/jsonl/policies").json()["申报截止时间"], "2025-09-15")
        with ZipFile(BytesIO(self.api("GET", "export/bundle?scope=policies").content)) as bundle:
            for data in (bundle.read("华东师大扶持政策.xlsx"), self.api("GET", "export/xlsx?kind=policies").content):
                sheet = load_workbook(BytesIO(data)).active
                self.assertEqual((sheet["B2"].value, sheet["I2"].value), ("扶持政策", "2025-09-15"))
        with self.db.engine.connect() as conn:
            values = json.loads(conn.exec_driver_sql('SELECT "values" FROM kb_policies').scalar_one())
            self.assertFalse(values.get("申报截止时间"))
        blob = self.db.attachment_root / stored["relative_path"]
        blob.write_bytes(raw.replace(b"15", b"16"))
        self.assertFalse(self.api("GET", path).json()["values"].get("申报截止时间"))
        with ZipFile(BytesIO(self.api("GET", "export/bundle?scope=policies").content)) as bundle:
            item, = json.loads(bundle.read("manifest.json"))["原件"]
            self.assertEqual((item["状态"], item["包内"]), ("failed", ""))
            self.assertIn("SHA-256", item["原因"])
            self.assertFalse(any(name.startswith("attachments/") for name in bundle.namelist()))
        blob.write_bytes(raw)
        self.assertEqual(self.api("PATCH", path, json={"values": {"申报截止时间": "2025-09-12"}}).status_code, 200)
        self.assertEqual(self.api("GET", path).json()["values"]["申报截止时间"], "2025-09-12")

    def test_archived_wechat_training_repairs_only_unlocked_fields(self):
        title = "普陀创业培训创始人训练营正在招募中"
        url = "https://mp.weixin.qq.com/s/venture-class"
        first = "培训时间：10月23日-25日 9:00-16:30"
        second = "10月29日-11月1日 9:00-16:30"
        raw = (f'<meta charset="utf-8"><h1 id="activity-name">{title}</h1><a id="js_name">乐业普陀</a>'
               '<div id="js_content"><p>02 培训对象</p><p>1. 科技型企业创始人；</p><p>03 课程安排</p>'
               f'<p>{first}</p><p>{second}</p></div>').encode()
        with self.db.write() as conn:
            _, ident = upsert_entry(conn, "shanghai_policies", Entry("policies", url, {
                "政策名称": title, "政策类型": "创业创新活动", "政策摘要": first}, url), return_id=True)
            stored = store_content(self.db, [raw], "text/html", html=True)
            conn.execute(attachments.insert().values(kind="policies", record_id=ident, role="page_html", identity=url,
                source_url=url, filename="课程.html", fetch_status="downloaded", **stored))
        result = self.api("GET", "export/jsonl/policies").json()
        self.assertEqual(result["政策摘要"], first + "\n" + second)
        self.assertIn("科技型企业创始人", result["支持对象"])
        reviewed = {"政策摘要": "经审核的" + first, "支持对象": "人工复核"}
        self.assertEqual(self.api("PATCH", f"records/policies/{ident}", json={"values": reviewed}).status_code, 200)
        revised = self.api("GET", "export/jsonl/policies").json()
        self.assertEqual({key: revised[key] for key in reviewed}, reviewed)

    def test_archived_guide_supplements_fields_without_overwriting_review(self):
        title = "创业组织创业担保贷款（市级）"
        url = "https://site.maybe88.com/cyh/2016/cyh/wxcyh/public/index.php/home/policy?id=9"
        raw = (f'<meta charset="utf-8"><div class="panel-heading"><div class="panel-title">{title}</div></div>'
               '<div class="panel-body"><p>1、申请对象</p><p>（1）本市小微企业</p>'
               '<p>2、贷款标准</p><p>贷款金额最高不超过400万元。</p></div>').encode()
        with self.db.write() as conn:
            _, ident = upsert_entry(conn, "shanghai_policies", Entry("policies", url, {"政策名称": title}, url), return_id=True)
            stored = store_content(self.db, [raw], "text/html", html=True)
            conn.execute(attachments.insert().values(kind="policies", record_id=ident, role="page_html", identity=url,
                source_url=url, filename="指南.html", fetch_status="downloaded", **stored))
        path = f"records/policies/{ident}"
        data = self.api("GET", "export/jsonl/policies").json()
        self.assertEqual(data["支持对象"], "（1）本市小微企业")
        self.assertEqual(data["资助金额/力度"], "贷款金额最高不超过400万元")
        self.assertIn("400万元", data["关键字段提取依据"])
        reviewed = {"支持对象": "人工复核对象", "资助金额/力度": "按合同核定"}
        self.assertEqual(self.api("PATCH", path, json={"values": reviewed}).status_code, 200)
        detail = self.api("GET", path).json()["values"]
        for field in reviewed:
            self.assertEqual(detail[field], reviewed[field])

    def test_legacy_contest_uses_final_track_date_without_losing_the_first(self):
        url = "https://cqc-admin.yeeol.com/api/News/newsDetail?id=126"
        title = "创青春大赛延长报名时间公告"
        first = "科技创新专项：报名截止时间延长至2026年9月14日。"
        second = "消费创新专项：报名截止时间延长至2026年10月8日。"
        raw = f'<meta charset="utf-8"><h1>{title}</h1><article><p>{first}</p><p>{second}</p></article>'.encode()
        with self.db.write() as conn:
            _, ident = upsert_entry(conn, "shanghai_policies", Entry("policies", url, {
                "政策名称": title, "政策类型": "大赛政策", "政策摘要": first, "申报截止时间": "2026-09-14",
                "政策发布时间": "2026-08-28"}, url), return_id=True)
            conn.execute(attachments.insert().values(kind="policies", record_id=ident, role="page_html", identity=url,
                source_url=url, filename="大赛公告.html", fetch_status="downloaded",
                **store_content(self.db, [raw], "text/html", html=True)))
        with patch("app.store.local_date", return_value="2026-09-20"):
            result = self.api("GET", "export/jsonl/policies").json()
        self.assertEqual(result["申报截止时间"], "2026-10-08")
        self.assertEqual(result["申报状态"], "未截止")
        self.assertEqual(result["政策有效性"], "有效")
        for line in (first, second):
            self.assertEqual(result["政策摘要"].count(line), 1)
            self.assertIn(line, result["关键字段提取依据"])
        with self.db.write() as conn:
            upsert_entry(conn, "shanghai_policies", Entry("policies", url, {
                "政策名称": title, "政策类型": "大赛政策", "政策摘要": first + second,
                "申报截止时间": "2026-09-14", "政策发布时间": "2026-08-28"}, url))
        self.assertEqual(self.api("GET", "export/jsonl/policies").json()["申报截止时间"], "2026-10-08")

    def test_archived_extension_overrides_old_term_until_manual_edit(self):
        url = "https://stcsm.sh.gov.cn/extension.html"
        title = "关于延长《上海市科技计划项目管理办法》有效期的通知"
        old = "本办法自2024年7月1日起施行，有效期至2026年6月30日。"
        extension = "经评估，《上海市科技计划项目管理办法》继续施行，有效期延长至2028年6月30日。"
        raw = f'<meta charset="utf-8"><h1>{title}</h1><article><p>{extension}</p><p>{old}</p></article>'.encode()
        with self.db.write() as conn:
            _, ident = upsert_entry(conn, "shanghai_policies", Entry("policies", url, {
                "政策名称": title, "政策有效性": "结束", "政策发布时间": "2026-06-24"}, url,
                policy_evidence={"政策有效性": {"值": "结束", "来源": "公告.html", "原句": old}}), return_id=True)
            conn.execute(attachments.insert().values(kind="policies", record_id=ident, role="page_html", identity=url,
                source_url=url, filename="公告.html", fetch_status="downloaded",
                **store_content(self.db, [raw], "text/html", html=True)))
        for day, expected in (("2028-06-30", "有效"), ("2028-07-01", "结束")):
            with patch("app.store.local_date", return_value=day):
                result = self.api("GET", "export/jsonl/policies").json()
            self.assertEqual(result["政策有效性"], expected)
            self.assertIn(extension, result["关键字段提取依据"])
            self.assertFalse(result["申报截止时间"])
        path = f"records/policies/{ident}"
        self.assertEqual(self.api("PATCH", path, json={"values": {"政策有效性": "有效"}}).status_code, 200)
        with patch("app.store.local_date", return_value="2028-07-01"):
            self.assertEqual(self.api("GET", path).json()["values"]["政策有效性"], "有效")

    def test_designation_filter_keeps_manual_records_and_does_not_orphan_attachments(self):
        title = "关于设立第七批上海市专业技术人员继续教育基地的通知"
        url = "https://rsj.sh.gov.cn/base.html"
        with self.db.write() as conn:
            _, ident = upsert_entry(conn, "shanghai_policies", Entry("policies", url, {
                "政策名称": title, "政策附件": "第七批专业技术人员继续教育基地名单.doc"}, url), return_id=True)
            conn.execute(attachments.insert().values(kind="policies", record_id=ident, role="page_html", identity=url,
                source_url=url, filename="基地通知.html", fetch_status="downloaded",
                **store_content(self.db, [b"base notice"], "text/html", html=True)))
        with ZipFile(BytesIO(self.api("GET", "export/bundle?scope=policies").content)) as bundle:
            self.assertEqual(json.loads(bundle.read("manifest.json"))["原件"], [])
            self.assertFalse(any(name.startswith("attachments/") for name in bundle.namelist()))
        path = f"records/policies/{ident}"
        self.assertEqual(self.api("PATCH", path, json={"values": {"政策摘要": "人工核定保留"}}).status_code, 200)
        self.assertEqual(self.api("GET", "export/jsonl/policies").json()["政策名称"], title)

    def test_legacy_training_recap_excluded_unless_manually_edited(self):
        url = "https://kjy.ecnu.edu.cn/news/1.htm"
        with self.db.write() as conn:
            _, identifier = upsert_entry(conn, "shanghai_policies", Entry("policies", url, {
                "政策名称": "科技园举办创业实务培训", "政策类型": "创业创新活动",
                "政策摘要": "年末财税实务精讲成功举办。"}, url), return_id=True)
        self.assertEqual(self.api("GET", "export/jsonl/policies").text, "")
        response = self.api("PATCH", f"records/policies/{identifier}", json={"values": {"政策摘要": "创业培训成功举办。"}})
        self.assertEqual(response.status_code, 200)
        self.assertIn("创业培训成功举办", self.api("GET", "export/jsonl/policies").text)

    def test_legacy_wechat_department_is_shown_in_details_and_exports_and_can_be_cleared(self):
        account = "乐业普陀微信公众号"
        cases = (
            ("创业补贴申报通知", "https://mp.weixin.qq.com/s/old", None, account),
            ("就业补贴截止时间通知", "https://mp.weixin.qq.com/s/signed", "普陀区就业促进中心", "普陀区就业促进中心"),
            ("其他来源通知", "https://example.org/policy", None, None),
        )
        identifiers = []
        with self.db.write() as conn:
            for title, url, department, _ in cases:
                _, ident = upsert_entry(conn, "shanghai_policies", Entry("policies", url, {
                    "政策名称": title, "发布部门": department, "来源": account}, url), return_id=True)
                identifiers.append(ident)
        expected = {title: department for title, _, _, department in cases}
        for ident, (title, _, _, _) in zip(identifiers, cases):
            values = self.api("GET", f"records/policies/{ident}").json()["values"]
            self.assertEqual(values["发布部门"], expected[title])
        workbook = load_workbook(BytesIO(self.api("GET", "export/xlsx?kind=policies").content), read_only=True)
        try:
            header, *rows = workbook.worksheets[0].values
            self.assertEqual({row[0]: row[header.index("发布部门")] for row in rows}, expected)
        finally:
            workbook.close()
        result = self.api("PATCH", f"records/policies/{identifiers[0]}", json={"values": {"发布部门": None}})
        self.assertEqual(result.status_code, 200, result.text)
        self.assertIsNone(result.json()["values"]["发布部门"])
        self.assertIn("发布部门", result.json()["locked_fields"])

    def test_web_writes_reject_cross_origin_and_zero_update_ids(self):
        body = {"values": {"项目名称": "API 核查"}}
        with self.subTest("cross origin"):
            self.assertEqual(self.api("POST", "records/projects", json=body,
                                      headers={"Origin": "https://external.invalid"}).status_code, 403)
            self.assertEqual(self.api("POST", "records/projects", json=body,
                                      headers={"Sec-Fetch-Site": "cross-site"}).status_code, 403)
        self.assertEqual(self.api("PATCH", "records/projects/0", json=body).status_code, 404)
        self.assertEqual(self.api("PATCH", "units/0", json={"name": "测试学院", "type": "学院"}).status_code, 404)
        self.assertEqual(self.api("GET", "records/projects").json()["total"], 0)
        self.assertEqual(self.api("GET", "units").json(), [])
        self.assertEqual(self.api("POST", "records/projects", json=body,
                                  headers={"Origin": "http://testserver"}).status_code, 201)

    def test_internal_lookup_error_remains_a_server_error(self):
        with patch("app.main.list_records", side_effect=KeyError("fixture")):
            client = TestClient(self.app, raise_server_exceptions=False)
            self.assertEqual(client.get("/api/records/projects").status_code, 500)
        self.assertEqual(self.api("GET", "records/unknown").status_code, 404)

    def test_full_jsonl_export_includes_multiple_libraries(self):
        cases = (("services", "标题", "服务"), ("projects", "项目名称", "项目"))
        for kind, key, title in cases:
            self.assertEqual(self.api("POST", f"records/{kind}", json={"values": {key: title}}).status_code, 201)
        response = self.api("GET", "export/jsonl/all")
        self.assertEqual(response.status_code, 200)
        rows = [json.loads(line)["字段"] for line in response.text.splitlines()]
        self.assertEqual([next(value for value in (row.get("标题"), row.get("项目名称")) if value)
                          for row in rows], ["服务", "项目"])

    def test_policy_application_status_changes_daily_across_reads_and_exports(self):
        policies = {
            "批次": {"申报开始时间": "2026-12-10", "申报截止时间": "2026-12-12", "政策有效性": "有效"},
            "仅截止日": {"申报截止时间": "2026-12-12"},
            "全年": {"申报截止时间": "长期"},
            "缺失": {},
            "日期冲突": {"申报开始时间": "2026-12-13", "申报截止时间": "2026-12-12"},
        }
        for title, dates in policies.items():
            response = self.api("POST", "records/policies", json={"values": {"政策名称": title, **dates}})
            self.assertEqual(response.status_code, 201, response.text)
            if title == "批次":
                record = response.json()

        for date, current, legacy in (("2026-12-09", "未开始", "未截止"), ("2026-12-10", "申报中", "未截止"),
                                      ("2026-12-12", "申报中", "未截止"), ("2026-12-13", "已截止", "已截止")):
            with self.subTest(date=date), patch("app.store.local_date", return_value=date):
                expected = {"批次": current, "仅截止日": legacy, "全年": "长期受理", "缺失": "待确认", "日期冲突": "待确认"}
                rows = self.api("GET", "records/policies").json()["items"]
                self.assertEqual({row["values"]["政策名称"]: row["values"]["申报状态"] for row in rows}, expected)
                reasons = {row["values"]["政策名称"]: row["values"]["待确认原因"] for row in rows}
                self.assertIn("冲突", reasons["日期冲突"])
                self.assertIn("未提取", reasons["缺失"])
                self.assertFalse(reasons["全年"])
                detail = self.api("GET", f"records/policies/{record['id']}").json()
                self.assertEqual(detail["values"]["申报状态"], current)
                self.assertEqual(detail["values"]["政策有效性"], "有效")
                self.assertEqual(detail["updated_at"], record["updated_at"])

        with patch("app.store.local_date", return_value="2026-12-13"), patch("app.main.local_date", return_value="2026-12-13"):
            xlsx = self.api("GET", "export/xlsx?kind=policies")
            bundle = self.api("GET", "export/bundle?scope=policies")
            with ZipFile(BytesIO(bundle.content)) as archive:
                filename, = (name for name in archive.namelist() if name.endswith(".xlsx"))
                paired_xlsx = archive.read(filename)
            for payload in (xlsx.content, paired_xlsx):
                with BytesIO(payload) as stream:
                    workbook = load_workbook(stream, read_only=True)
                    try:
                        fields, *rows = workbook["扶持政策知识库"].values
                        self.assertEqual({row[0]: row[fields.index("申报状态")] for row in rows}, expected)
                        self.assertEqual({row[0]: row[fields.index("待确认原因")] or "" for row in rows}, reasons)
                    finally:
                        workbook.close()
            jsonl = self.api("GET", "export/jsonl/policies")
            self.assertEqual({row["政策名称"]: row["申报状态"] for row in map(json.loads, jsonl.text.splitlines())}, expected)

        errors = []
        rows = list(parse_workbook(xlsx.content, errors))
        self.assertEqual(errors, [])
        self.assertTrue(all("申报状态" not in row.values for row in rows))
        self.assertTrue(all("待确认原因" not in row.values and "关键字段提取依据" not in row.values for row in rows))
        self.assertEqual(rows[0].values["申报开始时间"], "2026-12-10")

    def test_policy_bundle_keeps_one_application_date_across_midnight(self):
        for title in ("甲政策", "乙政策"):
            response = self.api("POST", "records/policies", json={"values": {
                "政策名称": title, "申报截止时间": "2026-12-12", "政策摘要": "说明" * 17000,
            }})
            self.assertEqual(response.status_code, 201, response.text)
        clock = chain(("2026-12-12",), repeat("2026-12-13"))
        with patch("app.store.local_date", side_effect=clock), patch("app.main.local_date", return_value="2026-12-12"):
            response = self.api("GET", "export/bundle?scope=policies")
        self.assertIn("20261212.zip", response.headers["Content-Disposition"])
        with ZipFile(BytesIO(response.content)) as archive:
            workbook_name, = (name for name in archive.namelist() if name.endswith(".xlsx"))
            workbook = load_workbook(BytesIO(archive.read(workbook_name)), read_only=True)
            try:
                fields, *rows = workbook["扶持政策知识库"].values
                self.assertEqual([row[fields.index("申报状态")] for row in rows], ["未截止", "未截止"])
            finally:
                workbook.close()
            rows = map(json.loads, archive.read("完整记录.jsonl").decode().splitlines())
            self.assertEqual([row["申报状态"] for row in rows], ["未截止", "未截止"])

    def test_attachments_bundle_and_long_field(self):
        url = "https://example.org/policy"
        source = self.api("POST", "records/policies", json={
            "values": {"政策名称": "测试政策", "政策摘要": "🀄文本" * 11000, "来源": "政策原文"}, "source_url": url,
        })
        row = source.json()
        path = f"records/policies/{row['id']}"
        pdf = b"%PDF-1.4\n%%EOF\n"
        files = {"file": ("../../资料.pdf", pdf, "application/pdf")}
        upload = self.api("POST", f"{path}/attachments", files=files, data={"expected_updated_at": row["updated_at"]})
        self.assertEqual(upload.status_code, 201, upload.text)
        file, = upload.json()["attachment_list"]
        self.assertEqual(file["filename"], "资料.pdf")
        self.assertEqual(self.api("GET", f'attachments/{file["id"]}').content, pdf)
        self.assertEqual(upload.json()["record"]["values"]["政策附件"], "资料.pdf")
        self.assertEqual(self.api("POST", f"{path}/attachments", files=files,
                                  data={"expected_updated_at": row["updated_at"]}).status_code, 409)
        self.assertEqual(self.api("GET", "export/xlsx?strict=true").status_code, 422)
        rejected_bundle = self.api("POST", "export/bundle/prepare?scope=policies&strict=true")
        self.assertEqual(rejected_bundle.status_code, 422)
        xlsx = self.api("GET", "export/xlsx")
        self.assertEqual(xlsx.headers["X-Truncated-Records"], "1")
        workbook = load_workbook(BytesIO(xlsx.content))
        self.assertEqual(workbook.sheetnames, list(EXCEL_SHEETS.values()))
        policy = workbook["扶持政策知识库"]
        self.assertIn("超长内容已截断", policy["E2"].value)
        self.assertEqual(policy["K2"].hyperlink.target, url)
        workbook.close()
        rejected = self.api("GET", "export/bundle?review=approved")
        with ZipFile(BytesIO(rejected.content)) as archive:
            self.assertFalse(json.loads(archive.read("manifest.json"))["原件"])
        self.assertEqual(self.api("POST", "records/policies/batch-review",
                                 json={"target": "approved", "filtered": True, "q": "测试政策"}).json()["updated"], 1)
        self.assertEqual(self.api("GET", "export/bundle?include_originals=false&strict=true").status_code, 422)
        bundle = self.api("GET", "export/bundle?review=approved")
        with ZipFile(BytesIO(bundle.content)) as archive:
            self.assertIsNone(archive.testzip())
            stamp = unquote(bundle.headers["content-disposition"]).rsplit("_", 1)[1][:8]
            expected = {f"{name}_{stamp}.xlsx": sheets for name, sheets in (
                ("企业信息库", ["企业信息库"]), ("扶持政策库", ["扶持政策知识库", "政策原件与附件"]),
                ("科研成果库", ["师资信息", "专利清单", "论文数据", "学院项目"]),
                ("园区服务知识库", ["园区服务知识库"]),
            )}
            self.assertEqual({name for name in archive.namelist() if name.endswith(".xlsx")}, expected.keys())
            for name, sheets in expected.items():
                book = load_workbook(BytesIO(archive.read(name)), read_only=True)
                self.assertEqual(book.sheetnames, sheets)
                book.close()
            manifest = json.loads(archive.read("manifest.json"))
            item, = manifest["原件"]
            self.assertTrue(archive.read("manifest.csv").startswith(b"\xef\xbb\xbf"))
            self.assertEqual(hashlib.sha256(archive.read(item["包内"])).hexdigest(), item["sha256"])
            self.assertEqual(archive.read(item["包内"]), pdf)
            self.assertIn("🀄文本" * 11000, archive.read("完整记录.jsonl").decode())
        light = self.api("GET", "export/bundle?review=approved&include_originals=false")
        self.assertEqual(light.headers["X-Truncated-Records"], "1")
        with ZipFile(BytesIO(light.content)) as archive:
            self.assertEqual(set(archive.namelist()), set(expected) | {"完整记录.jsonl"})
            self.assertIn("🀄文本" * 11000, archive.read("完整记录.jsonl").decode())
        self.assertEqual(self.api("DELETE", path).status_code, 204)
        self.assertEqual(self.api("GET", f'attachments/{file["id"]}').status_code, 404)

    def test_policy_bundle_pairs_verified_cloud_alias_and_keeps_its_copy(self):
        cloud = "https://shpolicy.ssme.sh.gov.cn/knowledge/#/home?code=one"
        url = "https://www.shanghai.gov.cn/nw12344/20301110/doc.html"
        values = {"政策名称": "上海市中小企业行动方案", "政策摘要": "支持本市中小企业。"}
        with self.db.write() as conn:
            for page, key, role, aliases in (
                (url, url, "page_html", ("policy-cloud:one",)),
                (cloud, "policy-reprint-conflict:" + cloud, "policy_reprint", ()),
            ):
                entry = Entry("policies", key, values, page, aliases=aliases, evidence_date="2030-11-10")
                _, record = upsert_entry(conn, "shanghai_policies", entry, return_id=True)
                meta = store_content(self.db, [f"<p>{page}</p>".encode()], "text/html", html=True)
                conn.execute(attachments.insert().values(kind="policies", record_id=record, identity=role+":"+page,
                    role=role, filename=role+".html", source_url=page, fetch_status="downloaded", **meta))
        with ZipFile(BytesIO(self.api("GET", "export/bundle?scope=policies").content)) as archive:
            sheet = load_workbook(BytesIO(archive.read("华东师大扶持政策.xlsx"))).active
            self.assertEqual(sheet.max_row, 2)
            self.assertEqual(sheet["K2"].hyperlink.target, url)
            files = json.loads(archive.read("manifest.json"))["原件"]
            code_column = [cell.value for cell in sheet[1]].index("记录编号") + 1
            self.assertEqual({x["编号"] for x in files}, {sheet.cell(2, code_column).value})
            self.assertEqual({x["来源"] for x in files}, {cloud, url})

    def test_policy_bundle_links_each_same_title_record_to_its_own_files(self):
        identifiers = []
        with self.db.write() as conn:
            for index in (1, 2):
                url = f"https://kjy.ecnu.edu.cn/policy/{index}.htm"
                entry = Entry("policies", url, {"政策名称": "同名政策", "政策摘要": f"第{index}版"},
                              url)
                _, identifier = upsert_entry(conn, "shanghai_policies", entry, return_id=True)
                identifiers.append(identifier)
            conn.execute(attachments.insert().values(
                kind="policies", record_id=identifiers[-1], identity="missing", role="policy_attachment",
                filename="未下载的申请表.docx", source_url="https://kjy.ecnu.edu.cn/form.docx",
                fetch_status="failed", error_message="暂时无法下载"))
        for index, identifier in enumerate(identifiers, 1):
            filename = f"申报资料 #1{'中文名称' * 20}.pdf"
            response = self.api("POST", f"records/policies/{identifier}/attachments", files={
                "file": (filename, f"%PDF-1.4\n%版{index}\n%%EOF\n".encode(), "application/pdf")})
            self.assertEqual(response.status_code, 201, response.text)
        self.api("POST", "records/companies", json={"values": {"企业名称": "其他库"}})
        bundle = self.api("GET", "export/bundle?scope=policies")
        self.assertEqual(bundle.status_code, 200, bundle.text[:300])
        with ZipFile(BytesIO(bundle.content)) as archive:
            manifest = json.loads(archive.read("manifest.json"))
            self.assertEqual(manifest["范围"], "policies")
            workbook_name, = (name for name in archive.namelist() if name.endswith(".xlsx"))
            workbook = load_workbook(BytesIO(archive.read(workbook_name)))
            self.assertEqual(workbook.sheetnames, ["扶持政策知识库", "政策原件与附件"])
            policies, index = workbook.worksheets
            self.assertEqual(policies.max_row, 3)
            for version, row in enumerate(list(policies.iter_rows(min_row=2)), 1):
                number, link = row[-2:]
                self.assertEqual(row[4].value, f"第{version}版")
                target = int(link.hyperlink.location.split("!A")[1])
                self.assertEqual(index.cell(target, 1).value, number.value)
                matches = [item for item in manifest["原件"] if item["编号"] == number.value]
                file, = [item for item in matches if item["包内"]]
                self.assertIn(f"/{number.value}/", file["包内"])
                self.assertEqual(file["文件名"], Path(file["包内"]).name)
                self.assertIn(file["文件名"], row[11].value)
                self.assertLess(len(file["包内"].encode("utf-8")), 260)
                self.assertTrue(file["包内"].endswith(".pdf"))
                self.assertIn(f"%版{version}".encode(), archive.read(file["包内"]))
                links = [row[5].hyperlink for row in index.iter_rows(min_row=2) if row[0].value == number.value]
                self.assertEqual([link.target for link in links if link], [file["包内"]])
                self.assertTrue(Path(file["包内"]).name.startswith("申报资料 ＃1中文名称"))
                self.assertNotIn("#", file["包内"])
            missing, = [row for row in index.iter_rows() if row[2].value == "未下载的申请表.docx"]
            self.assertEqual(missing[4].value, "未取得")
            self.assertIn("未下载的申请表.docx（未取得）", policies["L3"].value)
            self.assertIsNone(missing[5].hyperlink)
            self.assertEqual(missing[6].hyperlink.target, "https://kjy.ecnu.edu.cn/form.docx")

    def test_policy_bundle_shares_identical_files_within_each_record_and_keeps_sources(self):
        contents = b"%PDF-1.4\n%%EOF\n"
        other = b"%PDF-1.4\n%Other version\n%%EOF\n"
        files = [(0, "guide-a.pdf", contents), (0, "guide-b.pdf", contents),
                 (0, "guide-c.pdf", other), (1, "guide-b.pdf", contents)]
        with self.db.write() as conn:
            ids = []
            for i in (1, 2):
                url = f"https://kjy.ecnu.edu.cn/policies/{i}.htm"
                _, ident = upsert_entry(conn, "shanghai_policies", Entry("policies", url, {"政策名称": f"申报通知{i}"}, url),
                                        return_id=True)
                ids.append(ident)
            for index, name, data in files:
                url = f"https://kjy.ecnu.edu.cn/{name}"
                conn.execute(attachments.insert().values(
                    kind="policies", record_id=ids[index], identity=f"policy_attachment:{url}", role="policy_attachment",
                    filename="申报指南.pdf", source_url=url, fetch_status="downloaded",
                    **store_content(self.db, [data], "application/pdf")))

        response = self.api("GET", "export/bundle?scope=policies")
        self.assertEqual(response.status_code, 200)
        with ZipFile(BytesIO(response.content)) as bundle:
            manifest = json.loads(bundle.read("manifest.json"))
            first, second, distinct, other_record = manifest["原件"]
            self.assertEqual(bundle.getinfo(first["包内"]).compress_type, ZIP_STORED)
            self.assertEqual(bundle.read(first["包内"]), contents)
            self.assertNotEqual(first["来源"], second["来源"])
            self.assertEqual(first["包内"], second["包内"])
            self.assertEqual(Path(first["包内"]).name, "申报指南.pdf")
            self.assertEqual(Path(distinct["包内"]).name, "申报指南 (2).pdf")
            self.assertEqual(distinct["文件名"], "申报指南 (2).pdf")
            self.assertEqual(bundle.read(distinct["包内"]), other)
            self.assertEqual(Path(other_record["包内"]).name, "申报指南.pdf")
            self.assertNotEqual(first["包内"], distinct["包内"])
            self.assertNotEqual(first["包内"], other_record["包内"])
            self.assertEqual(manifest["包内归档文件数"], 3)
            self.assertEqual(len([path for path in bundle.namelist() if path.startswith("attachments/")]), 3)
            name, = (name for name in bundle.namelist() if name.endswith(".xlsx"))
            index = load_workbook(BytesIO(bundle.read(name)))["政策原件与附件"]
            self.assertEqual(unquote(index["F2"].hyperlink.target), unquote(index["F3"].hyperlink.target))
            self.assertNotEqual(index["G2"].hyperlink.target, index["G3"].hyperlink.target)
            self.assertEqual(index.parent.worksheets[0]["L2"].value, "1. 申报指南.pdf\n2. 申报指南 (2).pdf")

    def test_policy_bundle_reports_corrupted_file_in_both_sheets(self):
        page = "https://www.shpt.gov.cn/test.html"
        stored = store_content(self.db, [b"%PDF-1.4\n%%EOF\n"], "application/pdf")
        with self.db.write() as conn:
            _, record = upsert_entry(conn, "shanghai_policies", Entry(
                "policies", page, {"政策名称": "科技创新申报通知"}, page), return_id=True)
            conn.execute(attachments.insert().values(kind="policies", record_id=record,
                identity="guide", role="policy_attachment", filename="指南.pdf",
                source_url=page + "/guide.pdf", fetch_status="downloaded", **stored))
        (self.db.attachment_root / stored["relative_path"]).write_bytes(b"broken")
        with ZipFile(BytesIO(self.api("GET", "export/bundle?scope=policies").content)) as archive:
            book = load_workbook(BytesIO(archive.read("华东师大扶持政策.xlsx")))
            self.assertEqual(book.worksheets[1]["E2"].value, "未取得")
            self.assertEqual(book.active["L2"].value, "指南.pdf（未取得）")

    def test_policy_spreadsheet_uses_original_and_attachment_filenames(self):
        root = "https://kjy.ecnu.edu.cn/policies"
        cases = (
            ("新产品申报通知", {"来源": "沪科发〔2026〕12号", "政策附件": "指南、细则.pdf、见原发布页附件"},
             "申报政策原件.html", "1. 指南、细则.pdf（未取得）\n2. 申请表.docx"),
            ("园区项目征集通知", {"来源": "园区公众号", "文件信息": "征集通知.html（HTML，123 字节）"},
             "征集通知.html", "无"),
            ("创新人才申报通知", {"来源": "原发布机构", "政策附件": "见原文附件清单（二维码）"},
             "待核实", "待核实"),
            ("企业扶持通知", {"来源": "沪科发文件", "政策附件": "上报要求.pdf"},
             "待核实", "上报要求.pdf"),
        )
        with self.db.write() as conn:
            for index, (title, fields, _, _) in enumerate(cases):
                url = f"{root}/{index}.htm"
                _, ident = upsert_entry(conn, "shanghai_policies", Entry(
                    "policies", url, {"政策名称": title, **fields}, url), return_id=True)
                if index == 0:
                    for role, filename, source, status, meta in (
                        ("page_html", "转载页.html", f"{root}/mirror.htm", "failed", {}),
                        ("page_html", "申报政策原件.html", url, "downloaded",
                         store_content(self.db, [b"<html></html>"], "text/html", html=True)),
                        ("policy_attachment", "指南、细则.pdf", f"{root}/guide.pdf", "failed", {}),
                        ("manual_upload", "申请表.docx", "", "manual",
                         store_content(self.db, [b"PK\x03\x04form"], TYPES[".docx"])),
                    ):
                        conn.execute(attachments.insert().values(
                            kind="policies", record_id=ident, identity=role+filename, role=role,
                            filename=filename, source_url=source, fetch_status=status, **meta))

        def check_workbook(contents):
            with BytesIO(contents) as stream:
                book = load_workbook(stream)
                self.addCleanup(book.close)
                sheet = book["扶持政策知识库"]
                fields = {cell.value: cell.column for cell in sheet[1]}
                self.assertEqual((fields["来源"], fields["政策附件"]), (11, 12))
                for index, (title, _, source_name, attachment_names) in enumerate(cases):
                    number = index + 2
                    self.assertEqual(sheet.cell(number, 1).value, title)
                    source = sheet.cell(number, fields["来源"])
                    self.assertEqual(source.value, source_name)
                    self.assertEqual(source.hyperlink.target, f"{root}/{index}.htm")
                    self.assertEqual(sheet.cell(number, fields["政策附件"]).value, attachment_names)
                return book

        direct = self.api("GET", "export/xlsx?kind=policies")
        self.assertEqual(direct.status_code, 200, direct.text[:300])
        exported = check_workbook(direct.content)
        preview = import_xlsx(self.db, BytesIO(direct.content))
        self.assertEqual(preview["errors"], [])
        self.assertEqual(preview["tables"]["policies"]["will_skip"], len(cases))
        exported.active["L2"] = "补充材料.docx"
        edited = BytesIO()
        exported.save(edited)
        edited.seek(0)
        preview = import_xlsx(self.db, edited)
        self.assertEqual(preview["errors"], [])
        self.assertEqual(preview["tables"]["policies"]["will_update"], 1)
        self.assertEqual(preview["match_details"][0]["fields"], ["政策附件"])
        for include_originals in ("true", "false"):
            with self.subTest(include_originals=include_originals):
                bundle = self.api("GET", f"export/bundle?scope=policies&include_originals={include_originals}")
                self.assertEqual(bundle.status_code, 200, bundle.text[:300])
                with ZipFile(BytesIO(bundle.content)) as archive:
                    name, = (name for name in archive.namelist() if name.endswith(".xlsx"))
                    book = check_workbook(archive.read(name))
                    self.assertEqual("政策原件与附件" in book.sheetnames, include_originals == "true")
        raw = self.api("GET", "export/jsonl/policies")
        self.assertEqual(json.loads(raw.text.splitlines()[0])["来源"], cases[0][1]["来源"])

    def test_policy_file_labels_preserve_numbers_and_ignore_unlinked_snapshot(self):
        url = "https://stcsm.sh.gov.cn/notice.html"
        files = [{"role": "page_html", "filename": "通知.html", "source_url": url}]
        for name in ("1.pdf", "2026.03.指南.pdf", "1.申请表.docx", "2．2026年申报表.doc"):
            files.append({"role": "policy_attachment", "filename": name, "source_url": url + "/" + name})
        evidence = ({url: {url + "/later.pdf": "另一版原文.pdf"}}, {})
        result = policy_excel_values({}, url, files, evidence)
        self.assertEqual(result["政策附件"], "1. 1.pdf\n2. 2026.03.指南.pdf\n3. 申请表.docx\n4. 2026年申报表.doc")
        self.assertEqual(result["来源"], "通知.html")

    def test_policy_delivery_names_strip_encoded_line_breaks_and_trailing_spaces(self):
        url = "https://www.shanghai.gov.cn/notice.html"
        files = [dict(id=i, role=role, source_url=url if i == 1 else url + "/form",
                      filename=name, fetch_status="downloaded", mime_type=None, sha256=None)
                 for i, role, name in [(1, "page_html", "通知 .html"), (2, "policy_attachment", "申请%0D%0A表 .doc")]]
        values = policy_excel_values({}, url, files, ({}, {}))
        self.assertEqual((values["来源"], values["政策附件"]), ("通知.html", "申请表.doc"))

    def test_policy_round_trip_skips_only_exact_matches_with_duplicate_titles(self):
        with self.db.write() as conn:
            for i in (1, 2):
                url = f"https://kjy.ecnu.edu.cn/{i}.htm"
                upsert_entry(conn, "shanghai_policies", Entry("policies", url, {
                    "政策名称": "联合攻关申报通知", "政策摘要": f"第{i}批项目",
                    "文件信息": f"公告.html（HTML，{i}000 字节）", "来源": "市科委"}, url))
        data = self.api("GET", "export/xlsx?kind=policies").content
        preview = import_xlsx(self.db, BytesIO(data))
        self.assertEqual(preview["errors"], [])
        self.assertEqual(preview["tables"]["policies"]["will_skip"], 2)
        book = load_workbook(BytesIO(data))
        book.active["E2"] = "人工修改的摘要"
        edited = BytesIO()
        book.save(edited)
        book.close()
        edited.seek(0)
        preview = import_xlsx(self.db, edited)
        self.assertEqual([e["row"] for e in preview["errors"]], [2])
        self.assertEqual(preview["tables"]["policies"]["will_update"], 0)

    def test_policy_export_evidence_classifies_originals_and_names_opaque_attachments(self):
        import gzip

        notice = "https://stcsm.sh.gov.cn/test/page.html"
        startup = "https://www.startup-sh.cn/cyds/competition/metaverse?year=2026"
        api_url = "https://www.startup-sh.cn/wic-pub/competition/professional/list"
        dhu = "https://jw.dhu.edu.cn/2026/1214/c9979a386489/page.htm"
        embedded = "https://jw.dhu.edu.cn/_upload/article/files/" + "f"*32 + ".pdf"
        root = "https://content.westartglobal.com/2026/05/14/"
        team, enterprise, unknown, unknown2 = (root + token * 32 + ".pdf" for token in "abcd")
        stamp = "2026-12-15T12:00:00+00:00"
        with self.db.write() as conn:
            for page, title, entries in (
                (notice, "项目申报通知", [
                    ("https://stcsm.sh.gov.cn/test/body.pdf", "项目申报通知.pdf"),
                    ("https://stcsm.sh.gov.cn/form.docx", "1.申请表.docx"),
                    ("https://stcsm.sh.gov.cn/second/form.docx", "2、申报说明.docx"),
                    ("https://stcsm.sh.gov.cn/real_attachment.pdf", "项目申报通知.pdf"),
                ]),
                (startup, "元宇宙专业赛申报通知", [(url, url.rsplit("/", 1)[-1])
                                               for url in (team, enterprise, unknown, unknown2)]),
                (dhu, "东华校内参赛通知", [(embedded, embedded.rsplit("/", 1)[-1])]),
            ):
                _, record = upsert_entry(conn, "shanghai_policies", Entry("policies", page, {
                    "政策名称": title, "文件信息": title + ".html", "政策附件": "、".join(name for _, name in entries)
                }, page), return_id=True)
                for target, name in entries:
                    stored = store_content(self.db, [b"%PDF-1.4\n%" + target.encode() + b"\n%%EOF\n"], "application/pdf") if name.endswith(".pdf") else {}
                    conn.execute(attachments.insert().values(kind="policies", record_id=record,
                        identity="policy_attachment:"+target, role="policy_attachment", filename=name,
                        source_url=target, fetch_status="downloaded" if stored else "link_only", **stored))
            official = """<div class="xgfj_wrap"><div>【相关附件】</div>
            <a href="/real_attachment.pdf">项目申报通知.pdf</a></div>
            <div class="xgfj_wrap"><div>【原文下载】</div>
            <a href="/test/body.pdf ">项目申报通知.pdf</a></div>"""
            metadata = {"code": 0, "data": [{"type": "professional", "year": "2026", "name": "元宇宙专业赛",
                "extend": json.dumps({"href": "/competition/metaverse",
                    "templateUrl": {"promise": {"team": team, "company": enterprise}}})}]}
            player = (f'<div class="wp_articlecontent"><div class="wp_pdf_player" pdfsrc="{embedded}" '
                      'sudyfile-attr="{&apos;title&apos;:&apos;东华校内参赛通知.pdf&apos;}"></div></div>')
            for url, mime, raw in [(notice, "text/html", official.encode()),
                                   (api_url, "application/json", json.dumps(metadata).encode()),
                                   (dhu, "text/html", player.encode())]:
                conn.execute(snapshots.insert().values(source_id="shanghai_policies", url=url, request_url=url,
                    request_key=url, content_hash=hashlib.sha256(raw).hexdigest(), content_type=mime,
                    http_status=200, fetched_at=stamp, last_seen_at=stamp, content_gzip=gzip.compress(raw)))

        xlsx = self.api("GET", "export/xlsx?kind=policies")
        self.assertEqual(xlsx.status_code, 200, xlsx.text[:300])
        with BytesIO(xlsx.content) as stream:
            workbook = load_workbook(stream)
            sheet = workbook["扶持政策知识库"]
            self.assertEqual(sheet["K2"].value, "项目申报通知.pdf")
            self.assertEqual(sheet["K2"].hyperlink.target, notice)
            self.assertEqual(sheet["L2"].value, "1. 申请表.docx（未取得）\n2. 申报说明.docx（未取得）\n3. 项目申报通知 (2).pdf")
            self.assertEqual(sheet["L3"].value,
                             "1. 承诺书（团队）.pdf\n2. 承诺书（企业）.pdf\n3. 名称待核实（PDF）.pdf\n4. 名称待核实（PDF） (2).pdf")
            self.assertGreater(sheet.row_dimensions[3].height, 65)
            self.assertEqual((sheet["K4"].value, sheet["L4"].value), ("东华校内参赛通知.pdf", "无"))
            workbook.close()
        with patch("app.export.policy_file_evidence", wraps=policy_file_evidence) as lookup:
            bundled = self.api("GET", "export/bundle?scope=policies")
            self.assertEqual(lookup.call_count, 1)
        self.assertEqual(bundled.status_code, 200, bundled.text[:300])
        with ZipFile(BytesIO(bundled.content)) as archive:
            files = json.loads(archive.read("manifest.json"))["原件"]
            original = next(f for f in files if f["来源"].endswith("/body.pdf"))
            self.assertEqual((original["种类"], original["文件名"]), ("policy_original", "项目申报通知.pdf"))
            attach = next(f for f in files if f["来源"].endswith("/real_attachment.pdf"))
            self.assertEqual(attach["种类"], "policy_attachment")
            self.assertEqual(Path(original["包内"]).name, "项目申报通知.pdf")
            self.assertEqual(Path(attach["包内"]).name, "项目申报通知 (2).pdf")
            for url, expected in ((team, "承诺书（团队）.pdf"), (enterprise, "承诺书（企业）.pdf"),
                                  (embedded, "东华校内参赛通知.pdf"), (unknown, "名称待核实（PDF）.pdf"),
                                  (unknown2, "名称待核实（PDF） (2).pdf")):
                item = next(f for f in files if f["来源"] == url)
                self.assertEqual(Path(item["包内"]).name, expected)
                self.assertIn(url.encode(), archive.read(item["包内"]))

    def test_city_pdf_cover_uses_policy_title_and_leaves_related_files_as_attachments(self):
        import gzip

        url = "https://www.shanghai.gov.cn/nw12344/20261029/abc.html"
        title = "上海市人民政府办公厅关于印发《上海市推动中小企业高质量发展行动方案》的通知"
        body = (f'<meta charset="utf-8"><div id="ivs_title">{title}<p>印发日期：2026-10-26</p></div>'
                '<div class="pdf-box"><div class="pdf-content"><a class="Gover-file0301" '
                'href="/cmsres/1.pdf" title="hfbf2627b.pdf"></a></div></div>'
                '<a href="/cmsres/2.pdf">申请表.pdf</a>').encode()
        with self.db.write() as conn:
            upsert_entry(conn, "shanghai_policies", Entry("policies", url, {"政策名称": title}, url))
            conn.execute(snapshots.insert().values(source_id="shanghai_policies", url=url, request_url=url,
                request_key=url, content_hash=hashlib.sha256(body).hexdigest(), content_type="text/html",
                http_status=200, fetched_at="2026-10-29", last_seen_at="2026-10-29", content_gzip=gzip.compress(body)))
            primary, _ = policy_file_evidence(conn)
            self.assertEqual(primary[url], {"https://www.shanghai.gov.cn/cmsres/1.pdf": title + ".pdf"})

    def test_agency_notice_pdf_is_original_but_form_is_not(self):
        import gzip

        title = "关于组织申报科技项目的通知"
        with self.db.write() as conn:
            for host, container, name in [
                ("rsj.sh.gov.cn", '<div id="main"><div class="col-md-3">', f"沪人社专〔2026〕14号（{title}）"),
                ("sipa.sh.gov.cn", '<div id="ivs_content">', title),
            ]:
                page = f"https://{host}/notice.html"
                upsert_entry(conn, "shanghai_policies", Entry("policies", page, {"政策名称": title}, page))
                raw = (f'<meta charset="utf-8"><title>{title}_上海市</title>{container}'
                       f'<a href="/cmsres/body.pdf" title="{name}.pdf">点击下载</a>'
                       '<a href="/cmsres/form.pdf" title="申报表.pdf">点击下载</a></div>').encode()
                conn.execute(snapshots.insert().values(source_id="shanghai_policies", url=page, request_url=page,
                    request_key=page, content_hash=hashlib.sha256(raw).hexdigest(), content_type="text/html",
                    http_status=200, fetched_at="2026-12-24", last_seen_at="2026-12-24", content_gzip=gzip.compress(raw)))
                primary, _ = policy_file_evidence(conn)
                self.assertEqual(primary[page], {f"https://{host}/cmsres/body.pdf": name + ".pdf"})

    def test_policy_pdf_download_panels_and_identical_mirrors_are_originals(self):
        import gzip

        title = "关于开展创新产品项目申报的通知"
        panels = {
            "sdb.sh.gov.cn": '<div class="pdf-cont"><a href="/cmsres/1.pdf" title="关于开展创新产品项目申报的通知.pdf">'
                             '<button><span>文件下载</span></button></a></div>',
            "www.sheitc.sh.gov.cn": '<div class="secondary-wrap"><div class="pdf-cover"><div class="wjxz">'
                                     '<a href="/cmsres/1.pdf">文件下载</a></div></div></div>',
            "sww.sh.gov.cn": """<div class="pdf-cover"><div class="download"
                                onclick="window.open('/cmsres/1.pdf')">文件下载</div></div>""",
            "fgw.sh.gov.cn": '<div class="pdf-box"><div class="pdf-content">'
                             '<a class="Gover-file0301" href="/cmsres/1.pdf"></a></div></div>',
        }
        with self.db.write() as conn:
            for host, panel in panels.items():
                page = f"https://{host}/notice.html"
                _, record = upsert_entry(conn, "shanghai_policies", Entry(
                    "policies", page, {"政策名称": title}, page), return_id=True)
                body = (f'<meta charset="utf-8"><div id="ivs_title">{title}</div>' + panel).encode()
                conn.execute(snapshots.insert().values(source_id="shanghai_policies", url=page, request_url=page,
                    request_key=page, content_hash=hashlib.sha256(body).hexdigest(), content_type="text/html",
                    http_status=200, fetched_at="2026-12-17", last_seen_at="2026-12-17", content_gzip=gzip.compress(body)))
                for path in ("1", "mirror", "form"):
                    original = path != "form"
                    meta = store_content(self.db, [b"%PDF-1.4\n" + (b"body" if original else b"form")], "application/pdf")
                    conn.execute(attachments.insert().values(kind="policies", record_id=record, identity=path,
                        role="policy_attachment", filename=title + ".pdf" if original else "申请表.pdf",
                        source_url=f"https://{host}/cmsres/{path}.pdf", fetch_status="downloaded", **meta))
        with ZipFile(BytesIO(self.api("GET", "export/bundle?scope=policies").content)) as archive:
            book = load_workbook(BytesIO(archive.read("华东师大扶持政策.xlsx")))
            self.assertEqual([row[10:12] for row in list(book.active.values)[1:]], [(title + ".pdf", "申请表.pdf")] * len(panels))
            for item in json.loads(archive.read("manifest.json"))["原件"]:
                expected = "policy_attachment" if item["来源"].endswith("form.pdf") else "policy_original"
                self.assertEqual(item["种类"], expected)

    def test_startup_topics_survive_repeat_collection_and_both_exports(self):
        url = "https://www.startup-sh.cn/cyds/competition/brain-like-intelligence?year=2026"
        title = "创在上海国际创新创业大赛类脑智能专业赛"
        topics = "".join(f'<template data-startup-topic="{n}">&lt;h2&gt;附件 {n}：题目{n}&lt;/h2&gt;'
                         f'&lt;p&gt;赛题内容{n}&lt;/p&gt;</template>' for n in range(1, 7))
        html = ('<html><body><div><div id="intro">参赛对象为有意在上海创业的团队，'
                '请按赛题要求报名参赛并提交完整的项目资料。</div></div>' + topics + '</body></html>')

        def articles(collector):
            collector.startup_events[url] = (title, "2026", {})
            yield url, ""

        with patch.object(PolicyCollector, "articles", articles), patch.object(JSBrowser, "fetch_html", return_value=html), \
             patch.object(PolicyCollector, "collect_ssme_cloud"), \
             patch.object(PolicyCollector, "collect_public_calendar"):
            for action in ("inserted", "skipped"):
                result = RunManager(self.db).execute("shanghai_policies")
                self.assertEqual((result[action], result["failed"]), (1, 0), result)
        names = [f"附件{n} 题目{n}.html" for n in range(1, 7)]
        standalone = load_workbook(BytesIO(self.api("GET", "export/xlsx?kind=policies").content))
        with ZipFile(BytesIO(self.api("GET", "export/bundle?scope=policies").content)) as archive:
            files = [item for item in json.loads(archive.read("manifest.json"))["原件"] if item["种类"] == "policy_attachment"]
            self.assertEqual([item["文件名"] for item in files], names)
            bundled = load_workbook(BytesIO(archive.read("华东师大扶持政策.xlsx")))
            for book in (standalone, bundled):
                self.assertEqual(book.active["L2"].value.splitlines(), [f"{n}. {name}" for n, name in enumerate(names, 1)])
            for n, item in enumerate(files, 1):
                self.assertEqual(bundled["政策原件与附件"][f"F{n+2}"].hyperlink.target, item["包内"])
                self.assertIn(f"赛题内容{n}", archive.read(item["包内"]).decode())

    def test_policy_with_only_a_qr_hint_has_one_manifest_entry(self):
        url = "https://kjy.ecnu.edu.cn/notice.htm"
        with self.db.write() as conn:
            upsert_entry(conn, "shanghai_policies", Entry("policies", url, {
                "政策名称": "政策申报通知", "政策附件": "见原文附件清单（二维码）"}, url))
        response = self.api("GET", "export/bundle?scope=policies")
        self.assertEqual(response.status_code, 200)
        with ZipFile(BytesIO(response.content)) as archive:
            index = json.loads(archive.read("manifest.json"))
            self.assertEqual(index["取得状态汇总"], {"link_only": 1})
            item, = index["原件"]
            self.assertEqual((item["种类"], item["来源"], item["包内"]), ("attachment_hint", url, ""))
            name, = (name for name in archive.namelist() if name.endswith(".xlsx"))
            workbook = load_workbook(BytesIO(archive.read(name)))
            self.assertEqual(workbook.worksheets[1].max_row, 2)
            self.assertEqual(workbook.worksheets[1]["E2"].value, "仅有入口")

    def test_missing_attachment_reason_updates_on_detail_list_and_json_export(self):
        url = "https://kjy.ecnu.edu.cn/notice.htm"
        with self.db.write() as conn:
            _, identifier = upsert_entry(conn, "shanghai_policies", Entry("policies", url,
                {"政策名称": "项目申报", "政策附件": "申报指南.pdf"}, url), return_id=True)
            conn.execute(attachments.insert().values(kind="policies", record_id=identifier, identity="guide",
                role="policy_attachment", filename="申报指南.pdf", fetch_status="failed", source_url=url+"/guide.pdf"))
        for values in (self.api("GET", f"records/policies/{identifier}").json()["values"],
                       self.api("GET", "records/policies").json()["items"][0]["values"],
                       json.loads(self.api("GET", "export/jsonl/policies").text)):
            self.assertIn("附件", values["待确认原因"])
        response = self.api("PATCH", f"records/policies/{identifier}", json={"values": {"申报截止时间": "2026-12-12"}})
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.json()["values"]["待确认原因"])

    def test_bundle_releases_zip_when_download_disconnects(self):
        endpoint = next(route.endpoint for route in self.app.routes if route.path == "/api/export/bundle")

        async def disconnect(response, spec_version):
            started = anyio.Event()

            async def receive():
                await started.wait()
                return {"type": "http.disconnect"}

            async def send(message):
                if message["type"] == "http.response.body" and message["body"]:
                    started.set()
                    if spec_version == "2.4":
                        raise BrokenPipeError("client disconnected")
                    await anyio.sleep_forever()

            scope = {"type": "http", "asgi": {"spec_version": spec_version}}
            with anyio.fail_after(3):
                if spec_version == "2.4":
                    with self.assertRaises(ClientDisconnect):
                        await response(scope, receive, send)
                else:
                    await response(scope, receive, send)
            self.assertTrue(started.is_set())

        prepared = next(route.endpoint for route in self.app.routes if route.path == "/api/export/download/{token}")
        for spec_version, use_token in (("2.0", False), ("2.4", False), ("2.0", True), ("2.4", True)):
            with self.subTest(spec_version=spec_version, use_token=use_token):
                path = self.path.with_name(f"bundle-{spec_version}.zip")
                path.write_bytes(b"x" * (2 * 1024 * 1024))
                with patch("app.main.bundle_file", return_value=(path, 0)):
                    if use_token:
                        info = self.app.state.prepared_exports.register(path, "交付包.zip", "application/zip")
                        response = prepared(info["url"].split("/")[-1])
                    else:
                        response = endpoint(Request({"type": "http", "method": "GET"}), scope="policies")
                try:
                    anyio.run(disconnect, response, spec_version)
                    self.assertFalse(path.exists())
                finally:
                    anyio.run(response.body_iterator.aclose)

    def test_policy_bundle_excludes_images_and_ocr_from_files_and_indexes(self):
        url = "https://kjy.ecnu.edu.cn/policy.htm"
        samples = (
            ("page_html", "原文.html", "text/html", b"<p>policy text</p>"),
            ("policy_attachment", "申请表.pdf", "application/pdf", b"%PDF-1.4\n%%EOF\n"),
            ("page_image", "正文图片.png", "image/png", b"\x89PNG\r\n\x1a\n"),
            ("policy_ocr", "OCR核对稿.html", "text/html", b"<p>ocr text</p>"),
            ("manual_upload", "手动上传图片.png", "image/png", b"\x89PNG\r\n\x1a\n"),
        )
        with self.db.write() as conn:
            _, identifier = upsert_entry(
                conn, "shanghai_policies", Entry("policies", url, {"政策名称": "含图片的政策"}, url), return_id=True)
            for index, (role, filename, mime, data) in enumerate(samples):
                stored = store_content(self.db, [data], mime, html=mime == "text/html")
                conn.execute(attachments.insert().values(kind="policies", record_id=identifier, identity=str(index),
                    role=role, filename=filename, source_url=url, fetch_status="downloaded", **stored))
        for scope in ("policies", "all"):
            with self.subTest(scope=scope):
                response = self.api("GET", f"export/bundle?scope={scope}")
                self.assertEqual(response.status_code, 200)
                with ZipFile(BytesIO(response.content)) as archive:
                    manifest = json.loads(archive.read("manifest.json"))["原件"]
                    self.assertEqual([item["种类"] for item in manifest], ["page_html", "policy_attachment"])
                    self.assertEqual([archive.read(item["包内"]) for item in manifest], [row[3] for row in samples[:2]])
                    self.assertEqual({name for name in archive.namelist() if name.startswith("attachments/")},
                                     {item["包内"] for item in manifest})
                    self.assertNotIn("核对稿", archive.read("manifest.csv").decode("utf-8-sig"))
                    name, = (name for name in archive.namelist() if "扶持政策" in name and name.endswith(".xlsx"))
                    book = load_workbook(BytesIO(archive.read(name)))
                    self.assertEqual(book["扶持政策知识库"]["L2"].value, "申请表.pdf")
                    index = book["政策原件与附件"]
                    self.assertEqual([row[2].value for row in index.iter_rows(min_row=2)], ["原文.html", "申请表.pdf"])
                    for row, item in zip(index.iter_rows(min_row=2), manifest, strict=True):
                        self.assertEqual(row[5].hyperlink.target, item["包内"])
                        self.assertEqual(row[8].value, item["包内"])
                        self.assertEqual(item["包内"], f'attachments/policy/{item["编号"]}/{item["文件名"]}')
        saved = self.api("GET", f"records/policies/{identifier}/attachments").json()
        self.assertEqual(len(saved), len(samples))

    def test_bundle_labels_reprint_and_keeps_missing_attachment_reason(self):
        url = "https://shpolicy.ssme.sh.gov.cn/knowledge/#/home?code=copy"
        with self.db.write() as conn:
            _, identifier = upsert_entry(conn, "shanghai_policies", Entry("policies", url,
                {"政策名称": "政策转载", "状态": "服务云转载，原文待核对", "来源": "企业服务云转载"}, url), return_id=True)
            stored = store_content(self.db, [b"<p>Reprint</p>"], "text/html", html=True)
            conn.execute(attachments.insert().values(kind="policies", record_id=identifier, identity="old-copy",
                role="page_html", filename="旧版.html", source_url=url, fetch_status="downloaded", **stored))
            conn.execute(attachments.insert().values(kind="policies", record_id=identifier, identity="copy",
                role="policy_reprint", filename="转载.html", source_url=url, fetch_status="downloaded", **stored))
            conn.execute(attachments.insert().values(kind="policies", record_id=identifier, identity="missing",
                role="policy_attachment", filename="旧附件.pdf", source_url="https://example.com/form.pdf", fetch_status="failed",
                error_message="附件链接已失效（HTTP 404）"))
        response = self.api("GET", "export/bundle?scope=policies")
        self.assertEqual(response.status_code, 200)
        with ZipFile(BytesIO(response.content)) as archive:
            copy, missing = json.loads(archive.read("manifest.json"))["原件"]
            self.assertEqual(copy["种类"], "policy_reprint")
            self.assertEqual(archive.read(copy["包内"]), b"<p>Reprint</p>")
            self.assertEqual((missing["状态"], missing["包内"], missing["原因"]), ("failed", "", "附件链接已失效（HTTP 404）"))
            name, = (name for name in archive.namelist() if name.endswith(".xlsx"))
            self.assertEqual(load_workbook(BytesIO(archive.read(name)))["政策原件与附件"]["D2"].value, "服务云转载")

    def test_bundle_keeps_legacy_reprint_until_replacement_file_exists(self):
        examples = {
            "policy_reprint": "https://shpolicy.ssme.sh.gov.cn/knowledge/#/home?code=legacy",
            "contest_reprint": "https://www.dipa.cn/tzgg/notice.htm",
        }
        legacy = b"<p>Archived reprint</p>"
        with self.db.write() as conn:
            for role, url in examples.items():
                _, identifier = upsert_entry(conn, "shanghai_policies", Entry(
                    "policies", url, {"政策名称": f"旧版政策转载 {role}"}, url), return_id=True)
                conn.execute(attachments.insert().values(kind="policies", record_id=identifier, identity="old-copy",
                    role="page_html", filename="旧版.html", source_url=url, fetch_status="downloaded",
                    **store_content(self.db, [legacy], "text/html", html=True)))
                conn.execute(attachments.insert().values(kind="policies", record_id=identifier, identity="copy",
                    role=role, filename="新版.html", source_url=url, fetch_status="link_only"))
        for status, relative_path in (("link_only", None), ("downloaded", "missing.html")):
            with self.subTest(status=status):
                with self.db.write() as conn:
                    conn.execute(attachments.update().where(attachments.c.identity == "copy").values(
                        fetch_status=status, relative_path=relative_path))
                response = self.api("GET", "export/bundle?scope=policies")
                self.assertEqual(response.status_code, 200)
                with ZipFile(BytesIO(response.content)) as archive:
                    packaged = [row for row in json.loads(archive.read("manifest.json"))["原件"] if row["包内"]]
                    self.assertEqual({row["种类"]: row["来源"] for row in packaged}, examples)
                    self.assertEqual([archive.read(row["包内"]) for row in packaged], [legacy, legacy])

    def test_prepared_exports_fall_back_when_another_account_owns_the_temp_folder(self):
        blocked = self.path.parent / "jianxi-export"
        blocked.mkdir()
        original_open = Path.open
        attempts = []

        def deny_shared_folder(path, *args, **kwargs):
            if path.parent == blocked:
                attempts.append(path.suffix)
                raise PermissionError("Access denied")
            return original_open(path, *args, **kwargs)

        with patch("app.export.gettempdir", return_value=str(self.path.parent)), patch.object(Path, "open", deny_shared_folder):
            for endpoint, suffix in (("bundle?scope=policies&", ".zip"), ("jsonl/policies?", ".jsonl")):
                info = self.api("POST", "export/" + endpoint + "prepare=true").json()
                token = info["url"].split("/")[-1]
                path = self.app.state.prepared_exports.files[token][1]
                self.assertNotEqual(path.parent, blocked)
                self.assertEqual(path.suffix, suffix)
                response = self.client.get(info["url"])
                self.assertEqual(response.status_code, 200)
                if suffix == ".zip":
                    with ZipFile(BytesIO(response.content)) as archive:
                        self.assertIsNone(archive.testzip())
                self.assertFalse(path.exists())
        self.assertEqual(attempts, [".zip", ".jsonl"])

    def test_prepared_zip_can_be_downloaded_once_without_generating_it_again(self):
        path = self.path.with_name("prepared.zip")
        payload = b"PK\x03\x04 test archive payload"
        path.write_bytes(payload)
        with patch("app.main.bundle_file", return_value=(path, 2)) as generate:
            response = self.api("POST", "export/bundle/prepare?scope=policies")
            self.assertEqual(response.status_code, 200)
            prepared = response.json()
            self.assertEqual(prepared["truncated"], 2)
            self.assertTrue(path.is_file())
            downloaded = self.client.get(prepared["download_url"])
            self.assertEqual(downloaded.status_code, 200)
            self.assertEqual(downloaded.content, payload)
            self.assertEqual(downloaded.headers["X-Truncated-Records"], "2")
            self.assertEqual(downloaded.headers["Cache-Control"], "no-store")
            self.assertFalse(path.exists())
            self.assertEqual(self.client.get(prepared["download_url"]).status_code, 404)
            generate.assert_called_once_with(self.db, None, False, scope="policies", as_of=unittest.mock.ANY,
                                             include_originals=True)

    def test_paper_associations_and_deleted_source_keys(self):
        sync_units(self.db, [Unit("a", "甲院", "学院"), Unit("b", "乙院", "学院")])
        a, b = [row["id"] for row in units(self.db)]
        first = Entry("papers", "openalex:W1", {"论文标题": "论文"}, "https://openalex.org/W1", org_ids=(a,),
                      aliases=("openalex:W1", "doi:10.1000/phase-two"))
        with self.db.write() as conn:
            _, paper_id = upsert_entry(conn, PAPERS, first, return_id=True)
        path = f"records/papers/{paper_id}"
        self.assertEqual(self.api("GET", path).json()["org_unit_ids"], [a])
        self.assertEqual(self.api("PATCH", path, json={"org_unit_ids": [b]}).json()["org_unit_ids"], [b])
        self.assertEqual(self.api("GET", f"records/papers?unit_id={a}").json()["total"], 0)
        first.values["技术摘要"] = "更新"
        with self.db.write() as conn:
            self.assertEqual(upsert_entry(conn, PAPERS, first), "updated")
        self.assertEqual(self.api("GET", path).json()["org_unit_ids"], [b])
        self.assertEqual(self.api("PATCH", path, json={"org_unit_ids": []}).json()["org_unit_ids"], [])
        self.assertEqual(self.api("GET", f"records/papers?unit_id={b}").json()["total"], 0)
        self.assertEqual(self.api("DELETE", path).status_code, 204)
        with self.db.write() as conn:
            self.assertEqual(upsert_entry(conn, PAPERS, first), "skipped")

    def test_cancel_releases_source_lock(self):
        entered, resume = Event(), Event()

        class Collector:
            def __init__(self, context):
                self.ctx = context
            def __enter__(self):
                return self
            def __exit__(self, *_):
                pass
            def collect(self):
                self.ctx.checkpoint("position", {"offset": 3})
                entered.set()
                resume.wait(5)
                self.ctx.heartbeat()

        with patch.dict(COLLECTORS, {PARK: Collector}):
            run_id = self.api("POST", f"sources/{PARK}/run", json={}).json()["id"]
            try:
                self.assertTrue(entered.wait(3))
                self.assertEqual(self.api("POST", f"runs/{run_id}/cancel").status_code, 202)
                self.assertEqual(self.api("POST", f"sources/{PARK}/run", json={}).status_code, 409)
            finally:
                resume.set()
            for _ in range(100):
                run = self.api("GET", f"runs/{run_id}/logs").json()["run"]
                if run["status"] != "running":
                    break
                time.sleep(0.025)
            self.assertEqual(run["status"], "cancelled")
            self.assertEqual(run["failed"], 0)
            self.assertEqual(self.db.source(PARK)["cursor_json"], {"position": {"offset": 3}})
            self.assertEqual(RunManager(self.db).execute(PARK)["status"], "succeeded")

    def test_openalex_limit_independent_of_page_size(self):
        class Collector(OpenAlexCollector):
            def fetch(self, _url, *, params, cache_if=None):
                if params["per_page"] != 100 or params["page"] != 1 or params["sort"] != "publication_date:desc":
                    raise AssertionError(params)
                works = [{"id": f"https://openalex.org/W{i}", "title": f"论文 {i}"} for i in range(1, 101)]
                return json.dumps({"results": works, "meta": {"count": 101}})

        with patch.dict(COLLECTORS, {PAPERS: Collector}), patch.dict("os.environ", {"OPENALEX_API_KEY": ""}):
            manager = RunManager(self.db)
            first = manager.execute(PAPERS, overrides={"max_papers": 2})
            second = manager.execute(PAPERS, overrides={"max_papers": 3})
            year = manager.execute(PAPERS, overrides={"max_papers": 1, "publication_year": 2026})
        self.assertEqual((first["inserted"], second["inserted"]), (2, 3))
        self.assertEqual(year["skipped"], 1)
        state = self.db.source(PAPERS)
        self.assertEqual(state["cursor_json"]["publication"]["inflight"]["offset"], 5)
        self.assertEqual(state["cursor_json"]["publication:2026:*:desc"]["inflight"]["offset"], 1)
        self.assertTrue(state["last_batch_at"])
        self.assertIsNone(state["last_synced_at"])

    def test_cleaning(self):
        self.assertEqual(clean("项\u200d目"), "项目")
        self.assertEqual(profile_key("https://faculty.ecnu.edu.cn/_s5/abc/list.psp?z=1"),
                         "https://faculty.ecnu.edu.cn/_s5/abc/main.psp")

    def test_school_bundle_provides_units_and_research_only(self):
        sync_units(self.db, [Unit("school", "学校", "学校"), Unit("department", "学院", "学院", "school")])
        department = units(self.db)[1]["id"]
        for kind, data in (("companies", {"企业名称": "园区例"}),
                           ("faculty", {"姓名": "学校教师"}),
                           ("papers", {"论文标题": "学校论文"})):
            row = self.api("POST", "records/" + kind, json={
                "values": data, "org_unit_id": department, "review_status": "approved",
            })
            self.assertEqual(row.status_code, 201, row.text)
        response = self.api("GET", "export/bundle?scope=school&review=approved")
        self.assertEqual(response.status_code, 200, response.text[:500])
        with ZipFile(BytesIO(response.content)) as archive:
            self.assertIn("院系与采集覆盖.csv", archive.namelist())
            coverage = archive.read("院系与采集覆盖.csv").decode("utf-8-sig")
            self.assertIn("学校 / 学院,学院,,,是,1,1,0,0,", coverage)
            links = archive.read("论文院系关联.csv").decode("utf-8-sig")
            self.assertIn("学校论文", links)
            self.assertIn("人工确定", links)
            manifest = json.loads(archive.read("manifest.json"))
            self.assertEqual(manifest["范围"], "school")
            self.assertNotIn("园区例", [item["标题"] for item in manifest["原件"]])
            excel = next(name for name in archive.namelist() if name.endswith(".xlsx"))
            workbook = load_workbook(BytesIO(archive.read(excel)))
            self.assertRegex(excel, r"^科研成果库_\d{8}\.xlsx$")
            self.assertEqual(workbook.sheetnames, [EXCEL_SHEETS[kind] for kind in SCHOOL_KINDS])
            for kind in SCHOOL_KINDS:
                sheet = workbook[EXCEL_SHEETS[kind]]
                self.assertEqual(tuple(cell.value for cell in sheet[1]), column_names(kind))
                self.assertEqual(sheet.freeze_panes, "B2")
                self.assertEqual(sheet.auto_filter.ref, sheet.dimensions)
            self.assertEqual(workbook["师资信息"]["B2"].value, "学校教师")
            workbook.close()
        light = self.api("GET", "export/bundle?scope=school&include_originals=false")
        with ZipFile(BytesIO(light.content)) as archive:
            name, = archive.namelist()
            self.assertRegex(name, r"^科研成果库_\d{8}\.xlsx$")

    def test_xlsx_delivery_filenames_and_legacy_all_kind(self):
        for kind, name in (("research", "科研成果库"), ("companies", "企业信息库"),
                           ("policies", "扶持政策库"), ("services", "园区服务知识库"),
                           *((kind, EXCEL_SHEETS[kind]) for kind in SCHOOL_KINDS),
                           ("all", "华东师大科技园知识库")):
            with self.subTest(kind=kind):
                response = self.api("GET", f"export/xlsx?kind={kind}")
                self.assertEqual(response.status_code, 200)
                self.assertRegex(unquote(response.headers["content-disposition"]), rf"{name}_\d{{8}}\.xlsx$")
                book = load_workbook(BytesIO(response.content), read_only=True)
                selected = SCHOOL_KINDS if kind == "research" else EXCEL_SHEETS if kind == "all" else (kind,)
                self.assertEqual(book.sheetnames, [EXCEL_SHEETS[item] for item in selected])
                book.close()
        response = self.api("GET", "export/xlsx?scope=school")
        book = load_workbook(BytesIO(response.content), read_only=True)
        self.assertEqual(book.sheetnames, [EXCEL_SHEETS[kind] for kind in SCHOOL_KINDS])
        book.close()


if __name__ == "__main__":
    unittest.main()
