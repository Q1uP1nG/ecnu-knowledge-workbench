import json
import os
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit
from zoneinfo import ZoneInfo

from sqlalchemy import select

from app.collectors.policies import PolicyCollector
from app.db import Database, attachments, records
from app.runner import RunManager
from app.store import Entry, upsert_entry

BIZ = "MzI2ODQxNTI1Mw=="
ACCOUNT = "上海产业政策服务"
ENDPOINT = "https://mp.weixin.qq.com/mp/appmsgalbum"


def post(mid, title, day="2026-10-22", biz=BIZ):
    ts = datetime.fromisoformat(day).replace(tzinfo=ZoneInfo("Asia/Shanghai")).timestamp()
    return dict(msgid=str(mid), itemidx="1", title=title, create_time=str(int(ts)),
                url=f"http://mp.weixin.qq.com/s?__biz={biz}&mid={mid}&idx=1&sn={'a'*32}&chksm=x#rd")


def page(name, rows, more=False):
    return json.dumps(dict(base_resp=dict(ret=0), getalbum_resp=dict(
        base_info=dict(nickname=ACCOUNT, title=name), article_list=rows, continue_flag=str(int(more))))).encode()


def article(row, *, name=ACCOUNT, title=None, intro="注册在上海市的企业可申报，项目资助最高50万元。", source="上海经信委"):
    return (f'<meta charset="utf-8"><meta property="og:url" content="{row["url"].replace("http:", "https:")}">'
            f'<h1 id="activity-name">{title or row["title"]}</h1><a id="js_name">{name}</a>'
            f'<div id="js_content"><section>{intro}</section><section>申报截止时间：2026年11月30日。</section>'
            f'<section>政策来源：{source}</section><p>上海产业政策服务</p>'
            '<p>项目申报办公室：老师</p><p>申报截止时间：2027年1月1日。</p>'
            '<p>【普陀】查看普陀申报政策汇编</p></div>').encode()


class IndustryWechat(TestCase):
    def setUp(self):
        folder = self.enterContext(TemporaryDirectory())
        self.db = Database(Path(folder) / "industry.sqlite3")
        self.addCleanup(self.db.engine.dispose)
        self.db.initialize()
        self.cfg = self.db.config["sources"]["shanghai_policies"]
        self.cfg.update(listings=[], direct_urls=[], cqc_news=None, startup_sh=False, ssme_cloud={},
                        industry_wechat_albums={"上海市": "1", "普陀区": "2"})
        self.pages = {}
        self.details = {}
        self.requests = []

    def run_feed(self, mode="incremental", **options):
        def fetch(collector, url, *, params=None, **kwargs):
            if url == ENDPOINT:
                self.assertEqual(params["__biz"], BIZ)
                key = (params["album_id"], params.get("begin_msgid"))
                self.requests.append(key)
                return self.pages[key]
            mid = parse_qs(urlsplit(url).query).get("mid", [url])[0]
            self.requests.append(mid)
            collector.response_url = url
            return self.details[mid]

        with patch.object(PolicyCollector, "fetch", fetch):
            return RunManager(self.db).execute("shanghai_policies", mode, overrides=options)

    def saved(self):
        with self.db.engine.connect() as conn:
            return list(conn.scalars(select(records["policies"].c["values"])))

    def test_albums_filter_before_download_page_deduplicate_and_replay(self):
        municipal = post(11, "政策｜《上海市软件和信息服务业发展规划》")
        district = post(21, "申报| 普陀区网络安全产业专项申报指南")
        self.pages = {("1", None): page("上海市", [
            municipal, post(12, "公示| 上海市申报项目名单"), post(13, "通知| 上海市申报指南"),
            post(14, "申报| 浦东新区开展上海市申报"), post(15, "政策| 上海临港新片区支持办法"),
            post(16, "政策| 江苏省申报办法"), post(17, "上海市项目申报通知")], True),
            ("1", "17"): page("上海市", [municipal, post(18, "申报| 上海市项目申报", "2025-11-01")]),
            ("2", None): page("普陀区", [district])}
        self.details = {"11": article(municipal), "21": article(district)}
        result = self.run_feed()
        self.assertEqual((result["inserted"], result["failed"]), (2, 0))
        self.assertEqual(self.requests, [("1", None), "11", ("1", "17"), ("2", None), "21"])
        values = self.saved()
        self.assertEqual([v["所属区域"] for v in values], ["上海市", "普陀区"])
        for v in values:
            self.assertEqual(v["政策发布时间"], "2026-10-22")
            self.assertEqual(v["申报截止时间"], "2026-11-30")
            self.assertNotIn("申报办公室", v["政策摘要"])
            self.assertIn(ACCOUNT, v["来源"])
        with self.db.engine.connect() as conn:
            originals = list(conn.execute(select(attachments)).mappings())
        self.assertEqual(len(originals), 2)
        self.assertIn("chksm=x", originals[0]["source_url"])
        self.assertEqual((self.db.attachment_root / originals[0]["relative_path"]).read_bytes(), self.details["11"])
        self.requests.clear()
        self.assertEqual(self.run_feed()["inserted"], 0)
        self.assertNotIn("11", self.requests)
        self.requests.clear()
        with patch("app.attachments.store_content", side_effect=AssertionError("未变更的 HTML 重复写入")):
            replay = self.run_feed(replay_cache=True)
        self.assertEqual((replay["failed"], replay["skipped"]), (0, 2))
        self.assertFalse(self.requests)
        self.assertEqual(self.saved(), values)
        path = self.db.attachment_root / originals[0]["relative_path"]
        path.write_bytes(b"!" + path.read_bytes()[1:])
        # Restoring a damaged backup can retain the size and an older modification time.
        changed_at = path.stat().st_mtime - 60
        os.utime(path, (changed_at, changed_at))
        self.assertEqual(self.run_feed(replay_cache=True)["failed"], 0)
        self.assertEqual(path.read_bytes(), self.details["11"])

    def test_incremental_retries_incomplete_ocr_and_same_size_corrupt_html(self):
        rows = [post(i, f"申报| 上海市第{i}批科技创新项目申报通知") for i in (81, 82, 83)]
        self.cfg["industry_wechat_albums"] = {"上海市": "1"}
        self.pages[("1", None)] = page("上海市", rows)
        self.details = {r["msgid"]: article(r, intro=r["title"]) for r in rows}
        self.assertEqual(self.run_feed()["inserted"], 3)
        table = records["policies"]
        with self.db.write() as conn:
            saved = conn.execute(select(table.c.id, table.c["values"]).order_by(table.c.id)).all()
            conn.execute(table.update().where(table.c.id == saved[0][0]).values(
                values=saved[0][1] | {"状态": "待补全文 · OCR置信度不足"}))
            path = self.db.attachment_root / conn.scalar(select(attachments.c.relative_path).where(
                attachments.c.record_id == saved[1][0]))
        data = path.read_bytes()
        path.write_bytes(b"!" + data[1:])
        os.utime(path, (1000000000, 1000000000))
        self.requests.clear()
        self.assertEqual(self.run_feed()["failed"], 0)
        self.assertEqual(self.requests, [("1", None), "81", "82"])
        self.assertEqual(path.read_bytes(), data)

    def test_newer_album_detail_wins_over_old_manual_import_on_replay(self):
        row = post(84, "申报| 上海市科技创新专项资金项目申报通知")
        self.cfg["industry_wechat_albums"] = {"上海市": "1"}
        self.details["84"] = article(row)
        self.assertEqual(self.run_feed(wechat_links=row["url"].replace("http:", "https:"))["inserted"], 1)
        row["url"] = row["url"].replace("chksm=x", "chksm=y")
        self.pages[("1", None)] = page("上海市", [row])
        self.details["84"] = article(row).replace(b"2026", b"2027")
        self.assertEqual(self.run_feed("full")["failed"], 0)
        self.assertEqual(self.saved()[0]["申报截止时间"], "2027-11-30")
        self.requests.clear()
        self.assertEqual(self.run_feed(replay_cache=True)["failed"], 0)
        self.assertEqual([v["申报截止时间"] for v in self.saved()], ["2027-11-30"])
        self.assertFalse(self.requests)

    def test_replay_keeps_region_when_a_topic_album_is_cached_last(self):
        row = post(85, "申报| 科技创新企业扶持项目申报通知")
        self.cfg["industry_wechat_albums"] = {"上海市": "1", "政策合集": "3"}
        self.pages = {("1", None): page("上海市", [row]), ("3", None): page("政策合集", [row])}
        self.details["85"] = article(row, intro="符合要求的科技企业可申报。", source="项目办公室")
        self.assertEqual(self.run_feed()["inserted"], 1)
        self.assertEqual(self.requests.count("85"), 1)
        self.assertEqual(self.run_feed(replay_cache=True)["skipped"], 1)
        self.assertEqual(self.saved()[0]["所属区域"], "上海市")

    def test_bad_album_and_article_do_not_poison_other_rows(self):
        good = post(22, "申报｜普陀区文化产业发展专项资金申报指南")
        wrong = post(23, "申报| 普陀区项目申请")
        mismatch = post(24, "政策| 普陀区企业扶持办法")
        self.pages = {("1", None): b"<html>login</html>", ("2", None): page("普陀区", [wrong, mismatch, good])}
        self.details = {"22": article(good), "23": article(wrong, name="其他账号"),
                        "24": article(mismatch, title="政策| 普陀区另一批办法")}
        result = self.run_feed()
        self.assertEqual([r["政策名称"] for r in self.saved()], [good["title"]])
        self.assertGreater(result["failed"], 0)

    def test_topic_album_requires_region_and_distinguishes_issuing_body_from_receiving_office(self):
        self.cfg["industry_wechat_albums"] = {"政策合集": "3"}
        rows = [
            post(30, "政策| 《上海市关于加快人工智能驱动创新创业生态建设的若干措施》", "2026-01-01"),
            post(31, "政策｜《上海市国家服务贸易创新发展示范区建设方案》"),
            post(32, "申报 | 上海市博士后科研工作站新设站工作"),
            post(33, "政策| 《“数智金山”建设三年行动计划》"),
            post(34, "政策| 《张江高新区闵行园区科技创新措施》"),
            post(35, "政策| 《关于加强创新的管理办法》"),
            post(36, "政策| 关于开展产业发展的若干措施"),
            post(37, "政策| 《上海市企业扶持细则》"),
        ]
        self.pages[("3", None)] = page("政策合集", rows)
        self.details = {
            "30": article(rows[0]),
            "31": article(rows[1], intro="支持浦东新区建设人工智能创新应用先导区。"),
            "32": article(rows[2], intro="市属单位报送至市级受理点；注册在浦东新区内的企事业单位报浦东新区受理点。"),
            "33": article(rows[3], source="上海金山"),
            "34": article(rows[4], source="上海闵行"),
            "35": article(rows[5], source=""),
            "36": article(rows[6], source="上海普陀"),
            "37": article(rows[7], intro="企业须在黄浦区注册，方可申报。"),
        }
        result = self.run_feed()
        self.assertEqual(result["failed"], 0)
        values = self.saved()
        self.assertEqual([v["政策名称"] for v in values], [rows[i]["title"] for i in (0, 1, 2, 6)])
        self.assertEqual(values[0]["政策发布时间"], "2026-01-01")
        self.assertEqual(values[-1]["所属区域"], "普陀区")

    def test_rotated_checksums_and_manual_short_url_share_one_record_and_one_html(self):
        row = post(44, "申报| 上海市科技创新专项资金项目申报通知")
        self.pages = {("1", None): page("上海市", [row]), ("2", None): page("普陀区", [row])}
        self.details["44"] = article(row)
        self.assertEqual(self.run_feed()["inserted"], 1)
        self.assertEqual(self.requests.count("44"), 1)
        short = "https://mp.weixin.qq.com/s/example"
        meta = (f'<script>var biz = "{BIZ}" || ""; var sn = "{"a"*32}" || ""; '
                'var mid = "44" || ""; var idx = "1" || ""; var create_time = "1792627200" * 1;</script>')
        self.details[short] = article(row | {"url": short}) + meta.encode()
        manual = self.run_feed(wechat_links=short)
        self.assertEqual((manual["inserted"], manual["failed"]), (0, 0))
        self.assertTrue(manual["updated"] or manual["skipped"])
        self.assertEqual(self.saved()[0]["政策名称"], row["title"])
        with self.db.engine.connect() as conn:
            self.assertEqual(conn.execute(select(attachments.c.source_url)).scalars().all(), [short])
        self.requests.clear()
        self.assertEqual(self.run_feed()["failed"], 0)
        self.assertNotIn("44", self.requests)
        row["url"] = row["url"].replace("chksm=x", "chksm=y")
        self.pages[("1", None)] = page("上海市", [row])
        self.details["44"] = article(row).replace(b"2026", b"2027")
        self.assertEqual(self.run_feed("full")["failed"], 0)
        self.assertEqual([v["申报截止时间"] for v in self.saved()], ["2027-11-30"])
        replay = self.run_feed(replay_cache=True)
        self.assertEqual((replay["updated"], replay["skipped"], replay["failed"]), (0, 1, 0))
        self.assertEqual(self.saved()[0]["所属区域"], "上海市")
        with self.db.engine.connect() as conn:
            saved = conn.execute(select(attachments.c.source_url, attachments.c.relative_path)).one()
        self.assertIn("chksm=y", saved.source_url)
        path = self.db.attachment_root / saved.relative_path
        path.write_bytes(b"damaged")
        self.requests.clear()
        self.assertEqual(self.run_feed()["failed"], 0)
        self.assertIn("44", self.requests)
        self.assertEqual(path.read_bytes(), self.details["44"])

    def test_page_limit_and_invalid_row_do_not_silently_truncate_or_block_a_good_article(self):
        row = post(51, "申报| 上海市科技创新专项资金项目申报通知")
        self.pages = {("1", None): page("上海市", [None, row], True),
                      ("2", None): page("普陀区", [post(52, "政策| 普陀区旧政策", "2025-12-31")], True)}
        self.details["51"] = article(row)
        result = self.run_feed(policy_page_limit=1)
        self.assertEqual((result["inserted"], result["failed"]), (1, 1))
        self.assertEqual(result["status"], "partial")
        self.assertEqual(self.requests, [("1", None), "51", ("2", None)])

    def test_policy_summary_uses_enclosed_measures_instead_of_cover_letter(self):
        name = "上海市关于加快人工智能驱动创新创业生态建设的若干措施"
        row = post(61, f"政策| 《{name}》")
        self.cfg["industry_wechat_albums"] = {"政策合集": "3"}
        self.pages[("3", None)] = page("政策合集", [row])
        intro = (f"经市政府常务会议同意，现将《{name}》印发给你们，请认真按照执行。"
                 f"</section><p>附件：{name}</p><p>上海市经济和信息化委员会</p>"
                 f"<p>{name.replace('的', '')}</p><section>鼓励各区因地制宜建设人工智能创业社区，提供公共算力服务。")
        self.details["61"] = article(row, intro=intro)
        self.assertEqual(self.run_feed()["inserted"], 1)
        summary = self.saved()[0]["政策摘要"]
        self.assertIn("公共算力服务", summary)
        self.assertNotIn("印发给你们", summary)

    def test_matching_document_number_preserves_government_original(self):
        row = post(65, "申报| 上海市技术创新专项申报通知")
        self.cfg["industry_wechat_albums"] = {"上海市": "1"}
        self.pages[("1", None)] = page("上海市", [row])
        number = "沪科〔2026〕11号"
        self.details["65"] = article(row, intro=number + "</section><section>申报单位应在本市注册。")
        url = "https://www.shanghai.gov.cn/example.html"
        original = Entry("policies", url, {"政策名称": "上海市技术创新专项申报通知", "来源": "市科委",
                                         "政策摘要": "已核实的原文"}, url, aliases=("policy-doc:" + number,))
        with self.db.write() as conn:
            upsert_entry(conn, "shanghai_policies", original)
        self.assertEqual(self.run_feed()["failed"], 0)
        with self.db.engine.connect() as conn:
            saved = conn.execute(select(records["policies"])).mappings().one()
            self.assertEqual(saved["source_url"], url)
            self.assertEqual(saved["values"]["政策摘要"], "已核实的原文")
            self.assertEqual(saved["values"]["来源"], "市科委")
            self.assertIn("mp.weixin.qq.com", conn.execute(select(attachments.c.source_url)).scalar_one())

    def test_untrusted_links_wrong_account_jurisdictions_and_pagination_loop(self):
        spam = post(10, "申报| 上海市扶持办法", biz="wrong")
        external = post(11, "政策| 上海市扶持办法") | {"url": "https://example.com/s/fake"}
        national = post(12, "申报| 制造业单项冠军企业认定")
        other = post(13, "政策| 上海市科技企业扶持计划")
        self.pages = {("1", None): page("上海市", [spam, external, national, other], True),
                      ("1", "13"): page("上海市", [other], True),
                      ("2", None): page("其他合集", [post(14, "申报| 普陀区企业申报")])}
        self.details = {"12": article(national, intro="各省、自治区、直辖市及计划单列市工业和信息化主管部门："),
                        "13": article(other, intro="企业须在闵行区注册登记，方可提出申请。")}
        result = self.run_feed()
        self.assertEqual(self.saved(), [])
        self.assertEqual([r for r in self.requests if isinstance(r, str)], ["12", "13"])
        self.assertGreater(result["failed"], 0)
