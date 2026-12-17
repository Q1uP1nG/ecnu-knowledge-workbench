import csv
import gzip
import sqlite3
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from pypdf import PdfWriter

from app.collectors.transfer_preview import SOURCES, canonical, classify, listing, pdf_candidates
from scripts.transfer_preview import preview, write_report
from test_policy_documents import policy_pdf


URL = "https://kjc.ecnu.edu.cn/ab/01/c8549a789100/page.htm"
INDEX = f'<li><div class="lby_bt"><a href="{URL}">软件著作权转让公示</a></div>2026-12-08</li>'.encode()
BODY = """<meta charset="utf-8"><h1 class="arti-title">软件著作权转让公示</h1>
<div class="wp_articlecontent"><table>
<tr><td>成果名称1</td><td>甲系统</td></tr><tr><td>成果完成人</td><td>张三</td></tr>
<tr><td>成果名称2</td><td>乙系统</td></tr><tr><td>成果完成人</td><td>李四</td></tr>
<tr><td>拟转化价格</td><td>30万元</td></tr></table></div>""".encode()


class TransferPreview(TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = Path(folder.name)
        self.args = SimpleNamespace(db=root / "temp.sqlite3", out=root, online=False,
                                    source=["notices"], pages=15, details=20, pdf=[])
        conn = sqlite3.connect(self.args.db)
        with conn:
            conn.execute("create table kb_projects(id,source_url)")
            conn.execute("create table raw_snapshots(id,source_id,url,content_gzip,http_status,last_seen_at)")
            conn.execute("insert into kb_projects values(7,?)", (URL,))
            for n, (url, raw) in enumerate([(SOURCES["notices"], INDEX), (URL, BODY)]):
                conn.execute("insert into raw_snapshots values(?,'ecnu_kjc_transfer',?,?,200,1)",
                             (n, url, gzip.compress(raw)))
        conn.close()

    def test_offline_no_write_and_separate_works(self):
        before = self.args.db.read_bytes()
        with patch("scripts.transfer_preview.TransferCollector.fetch", side_effect=AssertionError):
            rows, errors, counts = preview(self.args)
        self.assertEqual(self.args.db.read_bytes(), before)
        self.assertEqual(errors, [])
        row, = rows
        self.assertEqual(row.project_ids, [7])
        self.assertEqual(row.date, "2026-12-08")
        self.assertEqual([x["people"] for x in row.works], ["张三", "李四"])
        self.assertEqual(row.terms["price"], "30万元")
        row.works[0]["name"] = "=1+1"
        folder = write_report(self.args, rows, errors, counts)
        with (folder / "works.csv").open(encoding="utf-8-sig") as stream:
            header, first, second = csv.reader(stream)
        self.assertEqual(first[1], "'=1+1")
        self.assertEqual(second[1], "乙系统")
        self.assertNotIn("30万元", first + second)

    def test_cross_site_dedup_and_limit(self):
        self.args.online = True
        self.args.source = ["notices", "disclosure"]
        self.args.pages = 1
        next_link = b'<div class="wp_paging"><a class="next" href="/tgzh/list2.htm">next</a></div>'
        with patch("scripts.transfer_preview.TransferCollector.fetch", side_effect=[INDEX + next_link, INDEX]) as fetch:
            rows, errors, counts = preview(self.args)
        self.assertEqual(fetch.call_count, 2)
        self.assertEqual(counts, {"notices": 1, "disclosure": 1})
        self.assertEqual(len(rows), 1)
        self.assertEqual(len(rows[0].origins), 2)
        self.assertEqual(rows[0].state, "库中已有")
        self.assertEqual(errors[0]["reason"], "达到预览页数上限")

    def test_wechat_and_missing_source(self):
        self.args.online = True
        self.args.source = ["showcase", "disclosure"]
        url = "https://mp.weixin.qq.com/s/abc?from=share"
        page = INDEX.replace(URL.encode(), url.encode())
        with patch("scripts.transfer_preview.TransferCollector.fetch", side_effect=[
                page, b"<html></html>", '<div id="js_content">技术简介</div>'.encode()]):
            rows, errors, _ = preview(self.args)
        self.assertEqual(len(errors), 1)
        self.assertEqual(rows[0].kind, "推介")
        self.assertEqual(rows[0].excerpt, "技术简介")
        self.assertEqual(canonical(url), "https://mp.weixin.qq.com/s/abc")
        self.assertFalse(canonical("https://outside.example/page.htm"))
        entries, _ = listing("notices", SOURCES["notices"], INDEX.replace(URL.encode(), b"javascript:void(0)"))
        self.assertEqual(entries[0][1].kind, "排除")

    def test_titles(self):
        for title in ("专利普通许可（张三）", "软著赋权公示", "软件著作权转让公示", "技术普通实施许可", "成果许可公示"):
            self.assertEqual(classify("notices", title)[0], "转化公示")
        for title in ("科技成果转化现金奖励信息公示", "概念验证服务机构第一批入选名单的公示", "展会参展项目"):
            self.assertEqual(classify("notices", title)[0], "排除")

    def test_pdf_works_without_database(self):
        path = self.args.out / "汇编.pdf"
        path.write_bytes(policy_pdf(["成果名称：测试系统", "技术简介：用于模式识别。"]))
        self.args.source, self.args.pdf = ["pdf"], [path]
        self.args.db = self.args.out / "absent.db"
        rows, errors, _ = preview(self.args)
        self.assertFalse(errors)
        self.assertEqual(rows[0].title, "测试系统")
        self.assertFalse(self.args.db.exists())
        writer = PdfWriter()
        writer.add_blank_page(width=300, height=400)
        writer.write(path)
        self.assertEqual(next(pdf_candidates(path)).state, "待OCR")
