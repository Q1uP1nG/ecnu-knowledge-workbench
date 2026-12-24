import json
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from struct import pack, pack_into
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch
from zipfile import ZipFile

import httpx
from openpyxl import load_workbook
from pypdf import PdfWriter
from pypdf.generic import ArrayObject, DecodedStreamObject, DictionaryObject, NameObject, NumberObject, TextStringObject
from sqlalchemy import select, update

from app.attachments import Original, fetch_original, store_content
from app.collectors.policies import PolicyCollector, cutoff, extraction_evidence, extract_fund_tags, extract_support_tags, policy_validity, publisher
from app.db import Database, attachments, policy_keys, records, tombstones
from app.export import bundle_file
from app.policy_documents import document_lines, is_policy_document, reflow_pdf
from app.policy_ocr import OCRNoText, OCRResult
from app.runner import RunManager
from app.store import Conflict, Entry, record_view, upsert_entry


def policy_pdf(lines):
    writer = PdfWriter()
    page = writer.add_blank_page(width=595, height=842)
    mapping = DecodedStreamObject()
    pairs = "\n".join(f"<{ord(char):04x}> <{ord(char):04x}>" for char in sorted(set("".join(lines))))
    mapping.set_data(("/CIDInit /ProcSet findresource begin 12 dict begin begincmap\n"
                      "1 begincodespacerange <0000> <ffff> endcodespacerange\n"
                      f"{len(set(''.join(lines)))} beginbfchar\n{pairs}\nendbfchar\n"
                      "endcmap CMapName currentdict /CMap defineresource pop end end").encode())
    descendant = DictionaryObject({NameObject("/Type"): NameObject("/Font"),
        NameObject("/Subtype"): NameObject("/CIDFontType0"), NameObject("/BaseFont"): NameObject("/STSong-Light"),
        NameObject("/CIDSystemInfo"): DictionaryObject({NameObject("/Registry"): TextStringObject("Adobe"),
            NameObject("/Ordering"): TextStringObject("Identity"), NameObject("/Supplement"): NumberObject(0)})})
    font = DictionaryObject({NameObject("/Type"): NameObject("/Font"), NameObject("/Subtype"): NameObject("/Type0"),
        NameObject("/BaseFont"): NameObject("/STSong-Light"), NameObject("/Encoding"): NameObject("/Identity-H"),
        NameObject("/DescendantFonts"): ArrayObject([writer._add_object(descendant)]),
        NameObject("/ToUnicode"): writer._add_object(mapping)})
    page[NameObject("/Resources")] = DictionaryObject({NameObject("/Font"): DictionaryObject({NameObject("/F1"): writer._add_object(font)})})
    content = DecodedStreamObject()
    content.set_data(("BT /F1 12 Tf 20 800 Td\n" + "\n".join(
        f"<{line.encode('utf-16-be').hex()}> Tj 0 -16 Td" for line in lines) + "\nET").encode())
    page[NameObject("/Contents")] = writer._add_object(content)
    stream = BytesIO()
    writer.write(stream)
    return stream.getvalue()


class PolicyDocuments(TestCase):
    title = "上海市科技创新券管理办法"
    lines = ["上海市科学技术委员会", "上海市财政局", "沪科规〔2025〕6号", "上海市科技创新券管理办法",
             "领用创新券的企业，应当是注册在本市的科技型中小企业。",
             "领用创新券的团队，应当是已入驻本市大学科技园的创新创业团队。",
             "订单交易完成后，按不超过订单总额的50%，进行资金兑付。",
             "每家企业每年使用额度不超过30万元，每个团队每年使用额度不超过10万元。",
             "本办法自2025年9月1日起施行，有效期至2030年8月31日。",
             "上海市科学技术委员会", "上海市财政局", "2025年8月11日"]

    def setUp(self):
        self.directory = Path(self.enterContext(TemporaryDirectory()))
        self.db = Database(self.directory / "documents.sqlite3")
        self.addCleanup(self.db.engine.dispose)
        self.db.initialize()
        # Historical PDF fixtures exercise extraction independently of the live publication cutoff.
        self.db.config["sources"]["shanghai_policies"]["collection_scope"]["from_year"] = 2025
        self.db.config["sources"]["shanghai_policies"]["ssme_cloud"]["enabled"] = False
        self.pdf = policy_pdf(self.lines)

    def page(self, filename=None):
        name = filename or self.title + ".pdf"
        return (f'<meta charset="utf-8"><h1 class="title-info">{self.title}</h1>'
                f'<div class="wp_articlecontent"><a href="https://kjy.ecnu.edu.cn/policy.pdf">{name}</a></div>').encode()

    def test_referenced_eligibility_attachment_adds_thresholds_to_summary(self):
        raw = (f'<meta charset="utf-8"><h1 class="title-info">{self.title}</h1>'
               '<article class="wp_articlecontent">'
               '<p>请符合申报条件和指标要求（详见附件1）的单位按要求及时申报。</p>'
               '<p>申报截止时间为2025年12月20日。</p>'
               '<a href="/eligibility.pdf">附件1.pdf</a></article>').encode()
        pdf = policy_pdf(["（一）基本条件", "1、在本市依法登记并且正常生产经营的企业，信用记录良好。",
                          "（二）指标要求", "1、企业上一年度研究开发费用不低于150万元，且占上一年度主营业务收入的比例不低于3%。",
                          "2、企业上一年度研究开发人员不低于25人。"])
        result = self.run_policy(raw=raw, data=pdf, download_attachments=True)
        values = self.values()
        self.assertEqual(result["failed"], 0, result)
        self.assertIn("研发人员不低于25人", values["政策摘要"].replace("研究开发人员", "研发人员"))
        self.assertIn("不低于3%", values["政策摘要"])
        self.assertEqual(values["申报截止时间"], "2025-12-20")
        self.assertFalse(values["资助金额/力度"])

    def test_unnamed_pdf_requires_a_matching_document_title(self):
        filename = "70be8ef4-c27e-49f1-8f89-d3df4b519488.pdf"
        for index, (title, expected) in enumerate((("其他赛事报名通知", ""),
                                                   ("关于开展2026年大学生创业大赛的通知", "2026-08-31"))):
            with self.subTest(title=title):
                lines = [title, "符合条件的参赛团队可以按照通知和参赛规则要求提交有关材料，组委会按照流程开展后续工作。",
                         "报名截止时间：2026年8月31日。"]
                raw = self.page(filename).replace(self.title.encode(), "关于开展2026年大学生创业大赛的通知".encode())
                raw = raw.replace(b"/policy.pdf", f"/notice-{index}.pdf".encode())
                result = self.run_policy(raw=raw, data=policy_pdf(lines), published="2026-03-31")
                self.assertEqual(result["failed"], 0, result)
                self.assertEqual(self.values()["申报截止时间"] or "", expected)

    def test_eligibility_supplement_preserves_dates_from_a_separate_guide(self):
        subject = "2026年上海市高新视听内容产业发展经费项目"
        title = f"关于组织{subject}申报的通知"
        raw = (f'<meta charset="utf-8"><h1>{title}</h1><article class="wp_articlecontent">'
               '<p>请各单位按照本通知要求组织申报，申报条件详见附件1，并及时提交所需材料。</p>'
               f'<a href="/guide.pdf">{subject}申报指南.pdf</a><a href="/conditions.pdf">附件1.pdf</a></article>').encode()
        body = "各单位请按照本年度项目申报要求提交完整材料。" * 4
        documents = {"附件1.pdf": policy_pdf(["基本条件", "企业上一年度研究开发人员不低于25人。", body]),
                     subject + "申报指南.pdf": policy_pdf(["网上申报时间：2026年11月2日至2026年11月8日。", body])}
        outcome = self.run_policy(raw=raw, data=documents, published="2026-11-02")
        self.assertEqual(outcome["failed"], 0)
        values = self.values()
        self.assertIn("不低于25人", values["政策摘要"])
        self.assertEqual((values["申报开始时间"], values["申报截止时间"]), ("2026-11-02", "2026-11-08"))
        quote = values["_policy_evidence"]["申报截止时间"]
        self.assertIn("申报指南.pdf 第1页", quote["来源"])
        self.assertIn("11月8日", quote["原句"])

    def test_numbered_legacy_word_conditions_are_used(self):
        raw = (f'<meta charset="utf-8"><h1>{self.title}</h1><article class="wp_articlecontent">'
               '<p>请各单位按照本通知要求组织申报，申报条件详见附件1，并及时提交所需材料。</p>'
               '<a href="/conditions.doc">附件1.doc</a></article>').encode()
        with patch("app.policy_documents.word_binary_text", return_value="基本条件\r" + "企业须在本市依法注册。" * 8):
            outcome = self.run_policy(raw=raw)
        self.assertEqual(outcome["failed"], 0)
        self.assertIn("企业须在本市依法注册", self.values()["政策摘要"])

    def test_a_scanned_attachment_can_fill_dates_without_replacing_html(self):
        title = "关于开展2025年优秀项目奖评选工作的通知"
        raw = (f'<meta charset="utf-8"><h1>{title}</h1><article class="wp_articlecontent">'
               '<p>本校是推荐单位，请校内企业和科研机构查看主办方正式通知并按要求准备申报材料。</p>'
               f'<a href="/notice.pdf">{title}.pdf</a></article>').encode()
        result = OCRResult(("网络申报截止时间：2025年6月30日18时。", "噪声"), 0.97, 0.34, (0.999, 0.34))
        def scan(path, filename, ocr, **kwargs):
            return (*ocr(path, 0), *ocr(path, 1))

        with patch("app.collectors.policies.document_lines", side_effect=scan):
            with patch("app.collectors.policies.recognize_pdf_page", side_effect=[OCRNoText("封面无文字"), result]):
                outcome = self.run_policy(raw=raw, published="2025-06-09")
        self.assertEqual(outcome["failed"], 0, outcome)
        self.assertEqual(self.values()["申报截止时间"], "2025-06-30")
        self.assertIn("本校是推荐单位", self.values()["政策摘要"])

    def test_word_binary_reads_only_the_indexed_main_document(self):
        paragraph = "（二）网上申报时间\r8月25日10:00- 9月8日16:00；\r" + "请按照申报要求备齐材料。" * 6 + "\r"
        extra_story = "报名截止时间：2020年1月1日。\r"
        text = (paragraph + extra_story).encode("utf-16-le")
        word = bytearray(1024) + text
        pack_into("<HH", word, 0, 0xA5EC, 0x00C1)
        pack_into("<H", word, 10, 0x0200)
        pack_into("<H", word, 32, 14)
        pack_into("<H", word, 62, 22)
        pack_into("<I", word, 76, len(paragraph))
        pack_into("<H", word, 152, 93)
        piece_table = pack("<IIIHIHHIH", 0, len(paragraph), len(paragraph + extra_story),
                           0, 1024, 0, 0, 1024 + len(paragraph) * 2, 0)
        table = b"\x02" + pack("<I", len(piece_table)) + piece_table
        pack_into("<II", word, 418, 0, len(table))
        path = self.directory / "guide.doc"
        path.write_bytes(b"placeholder")
        with patch("app.policy_documents.OleFileIO") as ole:
            opened = ole.return_value.__enter__.return_value
            opened.openstream.side_effect = lambda name: BytesIO({"WordDocument": word, "1Table": table}[name])
            lines = document_lines(path, path.name)
        self.assertEqual(cutoff(lines, "2025-09-03"), "2025-09-08")

    def test_date_only_supplement_prefers_the_guide_to_the_notice_cover(self):
        subject = "2026年上海市高新视听内容产业发展经费项目"
        title = f"关于组织{subject}申报的通知"
        raw = (f'<meta charset="utf-8"><h1>{title}</h1><article class="wp_articlecontent">'
               '<p>现印发申报指南，请各单位按照本通知的要求组织符合条件的企业开展项目申报工作。</p>'
               f'<a href="/guide.doc">{subject}申报指南.doc</a><a href="/cover.pdf">{title}.pdf</a></article>').encode()
        lines = ["（二）网上申报时间", "11月2日10:00-11月8日24:00；"]
        with patch("app.collectors.policies.document_lines", return_value=lines) as read:
            result = self.run_policy(raw=raw, published="2026-11-02")
        self.assertEqual(result["failed"], 0, result)
        self.assertEqual(read.call_count, 1)
        self.assertTrue(read.call_args.args[1].endswith("申报指南.doc"))
        self.assertEqual(self.values()["申报截止时间"], "2026-11-08")

    def test_7z_policy_attachment_is_recognized_and_signature_is_checked(self):
        url = "https://www.tiaozhanbei.net/article/15774/"
        raw = ('<meta charset="utf-8"><h1>挑战杯榜单选题参赛通知</h1><article>'
               '<p>参赛团队应按要求准备项目资料，在指定时间内提交申报材料和项目说明。</p>'
               '<a href="/media/plan.7z">榜单选题比赛方案</a></article>').encode()
        archive = b"7z\xbc\xaf\x27\x1c\x00\x04"
        response = httpx.Response(200, headers={"Content-Type": "application/x-7z-compressed"}, content=archive)
        with patch.object(PolicyCollector, "articles", return_value=[(url, "2025-05-17")]), \
             patch.object(PolicyCollector, "fetch", return_value=raw), \
             patch("app.attachments.open_original_response", return_value=response):
            result = RunManager(self.db).execute("shanghai_policies", overrides={"download_attachments": True})
        self.assertEqual(result["failed"], 0)
        self.assertEqual(self.values()["政策附件"], "榜单选题比赛方案.7z")
        path, _ = bundle_file(self.db, "", scope="policies")
        self.addCleanup(path.unlink, missing_ok=True)
        with ZipFile(path) as bundle:
            item, = [r for r in json.loads(bundle.read("manifest.json"))["原件"] if r["种类"] == "policy_attachment"]
            self.assertEqual((item["状态"], item["文件名"]), ("downloaded", "榜单选题比赛方案.7z"))
            self.assertEqual(bundle.read(item["包内"]), archive)
        with self.assertRaises(ValueError):
            store_content(self.db, [b"not a 7z"], "application/x-7z-compressed")

    def test_calendar_ministry_pdf_with_form_data_header_requires_pdf_content(self):
        url = "https://zxkt.mofcom.gov.cn/portal/news/downloadFile?id=1118529136&linkId=1118529135"
        original = Original("policy_attachment", url, "开拓资金.pdf")
        context = SimpleNamespace(source_id="shanghai_policies", asset_wait=lambda: None)
        for content in (b"%PDF-1.4", b"invalid"):
            response = httpx.Response(200, headers={"Content-Type": "multipart/form-data;charset=utf-8"}, content=content)
            with patch("app.attachments.open_original_response", return_value=response):
                if content.startswith(b"%PDF"):
                    meta, _ = fetch_original(self.db, original, original.filename, context)
                    self.assertEqual(meta["size_bytes"], len(content))
                else:
                    with self.assertRaises(ValueError):
                        fetch_original(self.db, original, original.filename, context)

    def test_download_uses_actual_format_when_the_source_suffix_is_wrong(self):
        original = Original("policy_attachment", "https://rsj.sh.gov.cn/cmsres/notice.pdf", "政策原件.pdf")
        word = bytes.fromhex("D0CF11E0A1B11AE1") + b"word archive"
        response = httpx.Response(200, headers={"Content-Type": "application/msword"}, content=word)
        context = SimpleNamespace(source_id="shanghai_policies", asset_wait=lambda: None)
        with patch("app.attachments.open_original_response", return_value=response):
            meta, filename = fetch_original(self.db, original, original.filename, context)
        self.assertEqual(filename, "政策原件.doc")
        self.assertEqual(meta["size_bytes"], len(word))

    def run_policy(self, raw=None, data=None, dry_run=False, published="2025-08-11", **options):
        raw = self.page() if raw is None else raw
        data = self.pdf if data is None else data

        def download(db, original, filename, context):
            content = data[filename] if isinstance(data, dict) else data
            return store_content(db, [content], "application/pdf"), filename

        with patch.object(PolicyCollector, "articles", return_value=[("https://kjy.ecnu.edu.cn/policy.htm", published)]), \
             patch.object(PolicyCollector, "fetch", return_value=raw), patch("app.attachments.fetch_original", side_effect=download):
            return RunManager(self.db).execute("shanghai_policies", dry_run=dry_run,
                overrides={"download_attachments": True, **options})

    def values(self):
        with self.db.engine.connect() as conn:
            return conn.scalar(select(records["policies"].c["values"]))

    def test_primary_pdf_is_parsed_in_first_collection(self):
        result = self.run_policy()
        self.assertEqual((result["inserted"], result["updated"], result["failed"]), (1, 1, 0), result)
        values = self.values()
        self.assertEqual(values["状态"], "已采集")
        self.assertEqual(values["发布部门"], "上海市科学技术委员会、上海市财政局")
        self.assertIn("科技型中小企业", values["支持对象"])
        self.assertIn("创新创业团队", values["支持对象"])
        for amount in ("50%", "30万元", "10万元"):
            self.assertIn(amount, values["资助金额/力度"])
        self.assertEqual(values["政策有效性"], "有效")
        self.assertIn("沪科规〔2025〕6号", values["来源"])

    def test_document_cache_survives_recollection_and_quotes_follow_manual_values(self):
        with patch("app.collectors.policies.document_lines", wraps=document_lines) as parse:
            for _ in range(2):
                self.assertEqual(self.run_policy()["failed"], 0)
            self.assertEqual(parse.call_count, 1)
            raw = self.page().replace(b"/policy.pdf", b"/revised-policy.pdf")
            self.assertEqual(self.run_policy(raw=raw, data=policy_pdf([*self.lines, "补充说明。"]))["failed"], 0)
            self.assertEqual(parse.call_count, 2)
            with patch("app.collectors.policies.DOCUMENT_CACHE_VERSION", "next-test-version"):
                self.assertEqual(self.run_policy(raw=raw)["failed"], 0)
            self.assertEqual(parse.call_count, 3)
        values = self.values()
        quote = record_view("policies", {"values": values})["values"]["关键字段提取依据"]
        self.assertIn("资助金额/力度", quote)
        self.assertIn("第1页", quote)
        self.assertIn("有效期至2030年8月31日", quote)
        path, _ = bundle_file(self.db, None, scope="policies")
        self.addCleanup(path.unlink, missing_ok=True)
        with ZipFile(path) as archive:
            book = load_workbook(BytesIO(archive.read("华东师大扶持政策.xlsx")), read_only=True)
            try:
                header, row = book.worksheets[0].values
                self.assertEqual(row[header.index("关键字段提取依据")], quote)
            finally:
                book.close()
        changed = values | {"资助金额/力度": "由人工核定"}
        self.assertNotIn("资助金额/力度", record_view("policies", {"values": changed})["values"]["关键字段提取依据"])
        self.assertNotIn("_policy_evidence", record_view("policies", {"values": values})["values"])

    def test_deadline_quote_crosses_pdf_pages_without_including_other_sentences(self):
        pages = [["说明事项。网上申报截止时间：2026年"], ["12月8日。审核另行安排。"]]
        lines = ["说明事项。网上申报截止时间：2026年12月8日。审核另行安排。"]
        evidence = extraction_evidence(lines, {"申报截止时间": "2026-12-08"}, "2026-10-01", "指南.pdf", pages)
        self.assertEqual(evidence["申报截止时间"]["来源"], "指南.pdf 第1、2页")
        self.assertEqual(evidence["申报截止时间"]["原句"], "网上申报截止时间：2026年12月8日。")

    def test_verified_public_files_only_attach_to_the_reviewed_url_and_title(self):
        cfg = self.db.config["sources"]["shanghai_policies"]
        url, case = next((u, row) for u, row in cfg["verified_attachments"].items() if len(row["files"]) == 8)
        ctx = SimpleNamespace(db=self.db, config=cfg, options={})
        collector = PolicyCollector(ctx)
        for target, title, count in ((url, case["title"], 8), (url, "其他批次的专精特新申报通知", 0),
                                    (url + "?different", case["title"], 0)):
            raw = (f'<meta charset="utf-8"><h1>{title}</h1><article class="wp_articlecontent">'
                   '<p>申报单位请按照通知要求准备材料并按时提交。</p><p>扫码下载附件</p></article>').encode()
            entry, = collector.entries(target, raw, "2025-02-28")
            files = [a for a in entry.attachments if a.role == "policy_attachment"]
            self.assertEqual(len(files), count)
            if count:
                self.assertEqual({(a.url, a.expected_sha256) for a in files},
                                 {(f["url"], f["sha256"]) for f in case["files"]})
                self.assertNotIn("二维码", entry.values["政策附件"])
                self.assertIn(case["landing"], [a.url for a in entry.attachments if a.role == "attachment_hint"])
            else:
                self.assertIn("二维码", entry.values["政策附件"])

    def test_policy_file_without_digest_is_not_reused_or_delivered(self):
        url = "https://kjy.ecnu.edu.cn/notice.htm"
        original = Original("policy_attachment", "https://kjy.ecnu.edu.cn/file.pdf", "指南.pdf")
        entry = Entry("policies", url, {"政策名称": self.title}, url)
        with self.db.write() as conn:
            _, ident = upsert_entry(conn, "shanghai_policies", entry, return_id=True)
            stored = store_content(self.db, [self.pdf], "application/pdf")
            stored["sha256"] = ""
            conn.execute(attachments.insert().values(kind="policies", record_id=ident, role=original.role,
                identity=f"{original.role}:{original.url}", source_url=original.url, filename=original.filename,
                fetch_status="downloaded", **stored))
        collector = PolicyCollector(SimpleNamespace(db=self.db, config={}, options={}))
        self.assertIsNone(collector.archived_document(entry, original))
        path, _ = bundle_file(self.db, None, scope="policies")
        self.addCleanup(path.unlink, missing_ok=True)
        with ZipFile(path) as bundle:
            item, = json.loads(bundle.read("manifest.json"))["原件"]
            self.assertEqual((item["状态"], item["包内"]), ("failed", ""))
            self.assertIn("缺少", item["原因"])
            self.assertFalse(any(name.startswith("attachments/") for name in bundle.namelist()))

    def test_unverified_legacy_attachment_is_kept_out_of_replay_and_zip(self):
        cfg = self.db.config["sources"]["shanghai_policies"]
        url = "https://kjy.ecnu.edu.cn/notice.htm"
        guide_url = "https://kjy.ecnu.edu.cn/guide.pdf"
        landing = "https://kjy.ecnu.edu.cn/downloads.htm"
        expected = sha256(self.pdf).hexdigest()
        cfg["verified_attachments"][url] = {"title": self.title, "landing": landing, "files": [
            {"url": guide_url, "filename": "指南.pdf", "sha256": expected},
        ]}
        entry = Entry("policies", url, {"政策名称": self.title}, url)
        with self.db.write() as conn:
            _, identifier = upsert_entry(conn, "shanghai_policies", entry, return_id=True)
            stored = store_content(self.db, [b"%PDF-1.4\n% Old version\n%%EOF\n"], "application/pdf")
            conn.execute(attachments.insert().values(kind="policies", record_id=identifier, role="policy_attachment",
                identity=f"policy_attachment:{guide_url}", source_url=guide_url, filename="指南.pdf",
                fetch_status="downloaded", **stored))
        collector = PolicyCollector(SimpleNamespace(db=self.db, config=cfg, options={}))
        original = Original("policy_attachment", guide_url, "指南.pdf", expected_sha256=expected)
        self.assertIsNone(collector.archived_document(entry, original))
        path, _ = bundle_file(self.db, None, scope="policies")
        self.addCleanup(path.unlink, missing_ok=True)
        with ZipFile(path) as bundle:
            attachment, hint = json.loads(bundle.read("manifest.json"))["原件"]
            self.assertEqual((attachment["状态"], attachment["包内"]), ("failed", ""))
            self.assertEqual((hint["种类"], hint["来源"]), ("attachment_hint", landing))
        self.assertTrue((self.db.attachment_root / stored["relative_path"]).is_file())

    def test_webplus_embedded_pdf_is_archived_and_used_as_notice_body(self):
        raw = (f'<meta charset="utf-8"><div class="Article"><span class="Head">{self.title}</span>'
               f'<div class="wp_articlecontent"><span class="wp_pdf_player" id="{self.title}.pdf" '
               'pdfsrc="/_upload/files/policy.pdf"></span></div></div>').encode()
        result = self.run_policy(raw=raw)
        self.assertEqual(result["failed"], 0, result)
        values = self.values()
        self.assertEqual(values["政策附件"], self.title + ".pdf")
        self.assertEqual(values["状态"], "已采集")
        self.assertIn("沪科规〔2025〕6号", values["来源"])

    def test_cached_policy_link_is_recovered_and_packed_after_explicit_download(self):
        url = "https://kjy.ecnu.edu.cn/policy.htm"
        raw = self.page().replace(b'policy.pdf"', b'policy.pdf "')
        self.run_policy(raw=raw, download_attachments=False)

        def download(db, original, filename, context):
            self.assertEqual(original.url, "https://kjy.ecnu.edu.cn/policy.pdf")
            return store_content(db, [self.pdf], "application/pdf"), filename

        def cached(mime, **_):
            return [(url, url, raw)] if mime == "text/html" else []

        with patch.object(PolicyCollector, "cached", side_effect=cached), \
             patch.object(PolicyCollector, "fetch", side_effect=AssertionError("不应重采详情页")), \
             patch("app.attachments.fetch_original", side_effect=download) as fetch:
            manager = RunManager(self.db)
            result = manager.execute("shanghai_policies", overrides={"replay_cache": True})
            self.assertEqual(result["failed"], 0, result)
            fetch.assert_not_called()
            path, _ = bundle_file(self.db, None, scope="policies")
            self.addCleanup(path.unlink, missing_ok=True)
            with ZipFile(path) as archive:
                attachment, = [item for item in json.loads(archive.read("manifest.json"))["原件"]
                               if item["种类"] == "policy_attachment"]
                self.assertEqual(attachment["状态"], "link_only")
                self.assertFalse(attachment["包内"])

            options = {"replay_cache": True, "download_cached_attachments": True}
            for _ in range(2):
                result = manager.execute("shanghai_policies", overrides=options)
                self.assertEqual(result["failed"], 0, result)
            fetch.assert_called_once()

        path, _ = bundle_file(self.db, None, scope="policies")
        self.addCleanup(path.unlink, missing_ok=True)
        with ZipFile(path) as archive:
            self.assertIsNone(archive.testzip())
            attachment, = [item for item in json.loads(archive.read("manifest.json"))["原件"]
                           if item["种类"] == "policy_attachment"]
            self.assertEqual(attachment["状态"], "downloaded")
            self.assertEqual(archive.read(attachment["包内"]), self.pdf)

    def test_application_form_is_never_promoted_to_policy_body(self):
        self.run_policy(raw=self.page(self.title + "申报表.pdf"))
        self.assertEqual(self.values()["状态"], "待补全文")
        self.assertFalse(self.values()["资助金额/力度"])

    def test_blank_pdf_remains_pending_without_failing_collection(self):
        writer = PdfWriter()
        writer.add_blank_page(width=595, height=842)
        stream = BytesIO()
        writer.write(stream)
        result = self.run_policy(data=stream.getvalue())
        self.assertEqual(result["failed"], 0, result)
        self.assertEqual(self.values()["状态"], "待补全文")

    def test_corrupt_pdf_remains_pending_without_failing_collection(self):
        result = self.run_policy(data=b"%PDF-1.7\ninvalid")
        self.assertEqual(result["failed"], 0, result)
        self.assertEqual(self.values()["状态"], "待补全文")

    def test_reparse_preserves_manually_locked_fields(self):
        self.run_policy()
        table = records["policies"]
        with self.db.write() as conn:
            values = conn.scalar(select(table.c["values"]))
            conn.execute(update(table).values(values=values | {"资助金额/力度": "人工核定"}, locked_fields=["资助金额/力度"]))
        self.run_policy()
        self.assertEqual(self.values()["资助金额/力度"], "人工核定")

    def test_replay_uses_archived_pdf_without_any_download(self):
        self.run_policy()
        url = "https://kjy.ecnu.edu.cn/policy.htm"
        with patch.object(PolicyCollector, "fetch", side_effect=AssertionError("不应请求网络")), \
             patch.object(PolicyCollector, "cached", side_effect=lambda mime, **_: [(url, url, self.page())] if mime == "text/html" else []), \
             patch("app.attachments.fetch_original", side_effect=AssertionError("不应下载原件")):
            result = RunManager(self.db).execute("shanghai_policies", overrides={"replay_cache": True})
        self.assertEqual(result["failed"], 0, result)
        self.assertGreater(result["updated"], 0, result)
        self.assertEqual(self.values()["状态"], "已采集")
        self.assertIn("30万元", self.values()["资助金额/力度"])

    def test_document_name_requires_specific_title_and_rejects_supporting_materials(self):
        self.assertTrue(is_policy_document(self.title + ".pdf", self.title))
        self.assertTrue(is_policy_document("附件1：" + self.title + ".docx", "关于印发《" + self.title + "》的通知"))
        self.assertTrue(is_policy_document(self.title + ".doc", self.title))
        for filename in ("管理办法.pdf", "附件.pdf", self.title + "名单.pdf", self.title + "申报书.pdf"):
            self.assertFalse(is_policy_document(filename, self.title), filename)

    def test_reflow_joins_amount_across_page_break_and_keeps_article_boundary(self):
        lines = reflow_pdf("第七条（企业和团队）\n领用创新券的企业，应当是在本市注册的科\n技型中小企业。\n每家企业每年使用额度不超过 30\n— 4 —\n万元。\n第八条（服务机构）\n具体另行规定。")
        self.assertIn("科技型中小企业", extract_support_tags(lines))
        self.assertIn("30万元", extract_fund_tags(lines))
        self.assertIn("第八条(服务机构)", lines)
        self.assertFalse(any("— 4 —" in line for line in lines))

    def test_docx_preserves_paragraphs_and_split_inline_runs(self):
        path = self.directory / "policy.docx"
        xml = ('<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body>'
               + "".join(f"<w:p><w:r><w:t>{line[:8]}</w:t></w:r><w:r><w:t>{line[8:]}</w:t></w:r></w:p>" for line in self.lines)
               + "</w:body></w:document>")
        with ZipFile(path, "w") as archive:
            archive.writestr("word/document.xml", xml)
        self.assertEqual(document_lines(path, "policy.docx"), self.lines)

    def test_docx_uses_current_text_excluding_deleted_dates_and_field_instructions(self):
        path = self.directory / "revised.docx"
        xml = ('<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body>'
               '<w:p><w:del><w:r><w:delText>申报截止时间：2025年1月1日。</w:delText></w:r></w:del></w:p>'
               '<w:p><w:moveFrom><w:r><w:t>申报截止时间：2025年2月1日。</w:t></w:r></w:moveFrom></w:p>'
               '<w:p><w:r><w:instrText>旧字段指令</w:instrText></w:r>'
               '<w:ins><w:r><w:t>申报截止时间：2026年3月1日。</w:t></w:r></w:ins></w:p>'
               + '<w:p><w:r><w:t>' + "申报单位须按照要求提交完整资料。" * 6 + '</w:t></w:r></w:p></w:body></w:document>')
        with ZipFile(path, "w") as archive:
            archive.writestr("word/document.xml", xml)
        lines = document_lines(path, path.name)
        self.assertEqual(lines, ["申报截止时间：2026年3月1日。", "申报单位须按照要求提交完整资料。" * 6])

    def test_explicit_document_header_identifies_issuer_but_citation_does_not(self):
        self.assertEqual(publisher(["上海市人民政府办公厅文件", "沪府办发〔2024〕17号"]), "上海市人民政府办公厅")
        self.assertEqual(publisher(["上海市人民政府办公厅文件", "根据《有关通知》（沪府办发〔2024〕17号）"]), "")

    def test_negative_voucher_payment_is_not_a_benefit(self):
        self.assertEqual(extract_fund_tags(["对违规交易不予资金兑付，追回30万元。"]), "")

    def test_previous_year_attachment_is_not_the_current_policy(self):
        self.assertFalse(is_policy_document("2025年上海市科技创新券管理办法.pdf", "2026年上海市科技创新券管理办法"))
        self.assertTrue(is_policy_document("上海市促进科技成果转移转化行动方案.pdf", "上海市促进科技成果转移转化行动方案（2024-2027年）"))

    def test_encrypted_pdf_remains_pending(self):
        writer = PdfWriter()
        writer.add_blank_page(width=595, height=842)
        writer.encrypt("test-password")
        stream = BytesIO()
        writer.write(stream)
        result = self.run_policy(data=stream.getvalue())
        self.assertEqual(result["failed"], 0, result)
        self.assertEqual(self.values()["状态"], "待补全文")

    def test_dry_run_keeps_business_records_empty(self):
        result = self.run_policy(dry_run=True)
        self.assertEqual(result["failed"], 0, result)
        self.assertIsNone(self.values())

    def test_cover_signature_date_precedes_the_repost_date(self):
        lines = self.lines[:4] + self.lines[-3:] + self.lines[4:10] + ["第十条 后续条款。"] * 15
        self.run_policy(data=policy_pdf(lines), published="2025-08-14")
        self.assertEqual(self.values()["政策发布时间"], "2025-08-11")

    def test_missing_archived_document_is_a_parse_error(self):
        with self.assertRaises(ValueError):
            document_lines(self.directory / "gone.pdf", "gone.pdf")

    def seed_document_peer(self):
        peer = Entry("policies", "https://stcsm.sh.gov.cn/existing.htm",
                     {"政策名称": self.title, "资助金额/力度": "原记录人工确认"}, "https://stcsm.sh.gov.cn/existing.htm",
                     aliases=("policy-doc:沪科规〔2025〕6号",))
        with self.db.write() as conn:
            _, record_id = upsert_entry(conn, "shanghai_policies", peer, return_id=True)
            conn.execute(update(records["policies"]).where(records["policies"].c.id == record_id)
                         .values(locked_fields=["资助金额/力度"]))
        return record_id

    def test_historical_doc_number_conflict_does_not_block_source_enrichment(self):
        peer_id = self.seed_document_peer()
        result = self.run_policy(published="2025-08-14")
        self.assertEqual((result["inserted"], result["updated"], result["failed"]), (1, 1, 0), result)
        table = records["policies"]
        with self.db.engine.connect() as conn:
            rows = conn.execute(select(table)).mappings().all()
            self.assertEqual(len(rows), 2)
            current = next(r for r in rows if r["id"] != peer_id)
            peer = next(r for r in rows if r["id"] == peer_id)
            self.assertEqual(current["values"]["状态"], "已采集 · 疑似重复待核对")
            self.assertIn("30万元", current["values"]["资助金额/力度"])
            self.assertEqual(peer["values"]["资助金额/力度"], "原记录人工确认")
            self.assertEqual(conn.scalar(select(policy_keys.c.record_id).where(
                policy_keys.c.key == "policy-doc:沪科规〔2025〕6号")), peer_id)

    def test_document_conflict_replay_keeps_locked_source_fields(self):
        self.seed_document_peer()
        self.run_policy()
        table = records["policies"]
        with self.db.write() as conn:
            row = conn.execute(select(table).where(table.c.unique_key == "https://kjy.ecnu.edu.cn/policy.htm")).mappings().one()
            conn.execute(update(table).where(table.c.id == row["id"]).values(
                values=row["values"] | {"资助金额/力度": "本来源人工核定"}, locked_fields=["资助金额/力度"]))
        url = "https://kjy.ecnu.edu.cn/policy.htm"
        with patch.object(PolicyCollector, "cached", side_effect=lambda mime, **_: [(url, url, self.page())] if mime == "text/html" else []), \
             patch.object(PolicyCollector, "fetch", side_effect=AssertionError("不应请求网络")), \
             patch("app.attachments.fetch_original", side_effect=AssertionError("不应下载原件")):
            result = RunManager(self.db).execute("shanghai_policies", overrides={"replay_cache": True})
        self.assertEqual(result["failed"], 0, result)
        with self.db.engine.connect() as conn:
            value = conn.scalar(select(table.c["values"]).where(table.c.id == row["id"]))
            self.assertEqual(value["状态"], "已采集 · 疑似重复待核对")
            self.assertEqual(value["资助金额/力度"], "本来源人工核定")

    def test_document_update_requires_an_exact_existing_source(self):
        self.seed_document_peer()
        with self.db.write() as conn:
            upsert_entry(conn, "shanghai_policies", Entry("policies", "other", {"政策名称": "另一条旧记录"}, "other"))
        unsafe = Entry("policies", "unknown", {"政策名称": self.title}, "unknown",
                       aliases=("other", "policy-doc:沪科规〔2025〕6号"), policy_document_update=True)
        with self.assertRaises(Conflict), self.db.write() as conn:
            upsert_entry(conn, "shanghai_policies", unsafe)

    def test_document_update_respects_doc_number_tombstone(self):
        self.seed_document_peer()
        with self.db.write() as conn:
            conn.execute(tombstones.insert().values(kind="policies", key="policy-doc:沪科规〔2025〕6号"))
        result = self.run_policy()
        self.assertEqual(result["failed"], 0, result)
        with self.db.engine.connect() as conn:
            values = conn.scalar(select(records["policies"].c["values"]).where(
                records["policies"].c.unique_key == "https://kjy.ecnu.edu.cn/policy.htm"))
            self.assertEqual(values["状态"], "待补全文")

    def test_html_signature_before_long_annex_is_the_publication_date(self):
        raw = (f'<meta charset="utf-8"><h1 class="title-info">{self.title}</h1><article class="wp_articlecontent">'
               + "".join(f"<p>{line}</p>" for line in self.lines[:4] + self.lines[-3:] + self.lines[4:10])
               + "<p>第十条 后续政策正文内容。</p>" * 15 + "</article>").encode()
        self.run_policy(raw=raw, published="2025-08-14")
        self.assertEqual(self.values()["政策发布时间"], "2025-08-11")

    def test_title_excludes_embedded_dropdown_but_keeps_inline_text(self):
        title = "关于印发《上海市科技创新券管理办法》的通知"
        raw = (f'<meta charset="utf-8"><span id="ivs_title">关于印发<span>《上海市科技创新券管理办法》</span>的通知'
               '<i class="dropdown"><em class="dropdown-menu"><a>上海市科技创新券领用</a></em></i></span>'
               '<article class="wp_articlecontent"><p>本政策支持本市科技企业开展创新创业活动，具体以有关规定为准。</p></article>').encode()
        self.run_policy(raw=raw)
        self.assertEqual(self.values()["政策名称"], title)

    def test_continuous_application_is_recognized_without_inventing_a_date(self):
        self.assertEqual(cutoff(["申报时间：本项目实行全年常态化申报。"], "2026-01-01"), "长期")
        self.assertEqual(cutoff(["全年常态化申报，第一批申报截止日期为2026年9月30日。"], "2026-01-01"), "2026-09-30")

    def test_explicit_validity_range_is_independent_of_the_application_deadline(self):
        line = "本通知有效期为2026年1月1日至2030年12月31日。"
        self.assertEqual(cutoff([line], "2025-12-01"), "")
        for today, expected in (("2025-12-31", None), ("2026-12-04", "有效"), ("2031-01-01", "结束")):
            with self.subTest(today=today), patch("app.collectors.policies.local_date", return_value=today):
                self.assertEqual(policy_validity([line], "2025-12-01", ""), expected)

    def test_qualification_validity_range_is_not_policy_validity(self):
        with patch("app.collectors.policies.local_date", return_value="2026-12-04"):
            self.assertIsNone(policy_validity(["企业资质有效期为2024年1月1日至2025年12月31日。"], "2026-01-01", ""))

    def test_chinese_duration_expires_without_using_a_qualification_duration(self):
        with patch("app.collectors.policies.local_date", return_value="2028-01-01"):
            self.assertEqual(policy_validity(["本办法自2025年1月1日起实施，有效期为三年。"], "2025-01-01", ""), "结束")
        with patch("app.collectors.policies.local_date", return_value="2027-01-01"):
            self.assertEqual(policy_validity(["本办法自2025年1月1日起实施，有效期两年。"], "2025-01-01", ""), "结束")
            self.assertEqual(policy_validity(["本办法自2025年1月1日起实施，有效期五年。", "企业资质有效期2年。"], "2025-01-01", ""), "有效")
