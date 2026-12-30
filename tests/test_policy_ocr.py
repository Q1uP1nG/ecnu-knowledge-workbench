from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, PropertyMock, patch

from bs4 import BeautifulSoup
from PIL import Image, ImageDraw, ImageFont
from pypdf import PdfReader, PdfWriter
from pypdf.generic import DecodedStreamObject, NameObject
from sqlalchemy import select, update

from app.attachments import store_content
from app.collectors.notices import NoticeCollector
from app.collectors.policies import (PolicyCollector, extract_fund_tags, extract_support_tags,
                                    ocr_application_window, ocr_document_lines, ocr_original, policy_images)
from app.db import Database, attachments, logs, records
from app.errors import Cancelled
from app.policy_documents import document_lines, reflow_pdf
from app.policy_ocr import OCRNoText, OCRResult, recognize_image, recognize_pdf_page
from app.runner import RunManager
from test_policy_documents import policy_pdf


POLICY_LINES = ("一、支持对象", "本区依法注册、经营正常且信用良好的科技型中小企业。",
                "二、资助标准", "对符合条件的企业给予最高30万元补贴，补贴额度不超过项目投入的50%。",
                "三、申报时间", "申报截止日期为2026年12月20日。",
                "上海市普陀区科学技术委员会", "2026年11月1日")
RESULT = OCRResult(POLICY_LINES, 0.98, 0.96)


def raster_pdf(pages=1):
    with Image.new("RGB", (600, 800), "white") as image:
        stream = BytesIO()
        image.save(stream, format="PDF", save_all=True, append_images=[image] * (pages - 1))
        return stream.getvalue()


def prediction(lines=POLICY_LINES, confidence=0.99):
    return SimpleNamespace(txts=lines, scores=[confidence] * len(lines),
                           boxes=[[[10, 20 + index * 30], [500, 20 + index * 30],
                                   [500, 40 + index * 30], [10, 40 + index * 30]] for index in range(len(lines))])


class PolicyOCR(TestCase):
    def test_conflicting_high_confidence_dates_have_a_reason_and_no_winning_quote(self):
        results = [(f"第{i}页", OCRResult((f"报名截止时间：2026年8月{i}日",), .99, .99, (.99,)))
                   for i in (1, 2)]
        evidence = {}
        self.assertEqual(ocr_application_window(results, "2026-06-10", .8, evidence=evidence), ("", ""))
        self.assertEqual(evidence, {"日期冲突": True})
        evidence = {}
        self.assertEqual(ocr_application_window(results[:1], "2026-06-10", .8, evidence=evidence), ("", "2026-08-01"))
        self.assertEqual(evidence["申报截止时间"]["来源"], "第1页")
        self.assertIn("8月1日", evidence["申报截止时间"]["原句"])

    def setUp(self):
        self.directory = Path(self.enterContext(TemporaryDirectory()))

    def test_confident_ocr_preserves_text_and_scores(self):
        with Image.new("RGB", (600, 800), "white") as image, patch("app.policy_ocr._recognize_tile", return_value=prediction()):
            result = recognize_image(image)
        self.assertEqual(result.lines, POLICY_LINES)
        self.assertAlmostEqual(result.confidence, 0.99)

    def test_low_confidence_does_not_silently_become_policy_fields(self):
        with Image.new("RGB", (600, 800), "white") as image, patch("app.policy_ocr._recognize_tile", return_value=prediction(confidence=0.4)):
            with self.assertRaisesRegex(ValueError, "置信度"):
                recognize_image(image)

    def test_review_mode_retains_line_confidence_without_relaxing_acceptance(self):
        prediction_with_low_line = prediction(lines=(*POLICY_LINES, "5"))
        prediction_with_low_line.scores[-1] = 0.23
        with Image.new("RGB", (600, 800), "white") as image, \
             patch("app.policy_ocr._recognize_tile", return_value=prediction_with_low_line):
            result = recognize_image(image, keep_low_confidence=True)
        self.assertEqual(result.line_confidences[-1], 0.23)
        self.assertIn("最低 23%", result.warning(0.8))

    def test_single_low_confidence_digit_or_negation_is_rejected(self):
        for character in ("5", "不"):
            result = prediction(lines=(*POLICY_LINES, character))
            result.scores[-1] = 0.1
            with self.subTest(character=character), Image.new("RGB", (600, 800), "white") as image, \
                 patch("app.policy_ocr._recognize_tile", return_value=result), self.assertRaisesRegex(ValueError, "最低 10%"):
                recognize_image(image)

    def test_small_qr_image_is_skipped_without_running_the_engine(self):
        with Image.new("RGB", (100, 100), "white") as image, patch("app.policy_ocr._recognize_tile") as engine:
            self.assertIsNone(recognize_image(image))
        engine.assert_not_called()

    def test_blank_tiles_do_not_start_recognition(self):
        with Image.new("RGB", (600, 3400), "white") as image, patch("app.policy_ocr._get_engine") as engine:
            with self.assertRaises(OCRNoText):
                recognize_image(image)
        engine.assert_not_called()

    def test_exact_tile_height_does_not_recognize_the_covered_overlap(self):
        with Image.new("RGB", (600, 1800), "white") as image, \
             patch("app.policy_ocr._recognize_tile", return_value=prediction()) as engine:
            self.assertEqual(recognize_image(image).lines, POLICY_LINES)
        engine.assert_called_once()

    def test_long_image_tiles_have_overlap_and_deduplicate_lines(self):
        repeated = POLICY_LINES[0]
        first = prediction(lines=(*POLICY_LINES, repeated))
        first.boxes[-1] = [[10, 1750], [500, 1750], [500, 1770], [10, 1770]]
        second = prediction(lines=(repeated, "补充规定：符合条件的企业可按规定申请相关支持。"))
        second.boxes[0] = [[10, 30], [500, 30], [500, 50], [10, 50]]
        with Image.new("RGB", (600, 3400), "white") as image, \
             patch("app.policy_ocr._recognize_tile", side_effect=[first, second]) as recognize:
            result = recognize_image(image)
        self.assertEqual(recognize.call_count, 2)
        self.assertEqual(result.lines.count(repeated), 2)
        self.assertIn("补充规定", result.lines[-1])

    def test_large_jpeg_uses_decoder_scaling_before_pixel_decode(self):
        path = self.directory / "large.jpg"
        path.write_bytes(b"fake")
        opened = Mock(width=2646, height=29997, format="JPEG")
        opened.draft.side_effect = lambda *args: (setattr(opened, "width", 1323), setattr(opened, "height", 14999))
        with Image.new("RGB", (600, 800), "white") as scaled, patch("PIL.Image.open") as loader, \
             patch("PIL.ImageOps.exif_transpose", return_value=scaled), \
             patch("app.policy_ocr._recognize_tile", return_value=prediction()):
            loader.return_value.__enter__.return_value = opened
            self.assertEqual(recognize_image(path).lines, POLICY_LINES)
        opened.draft.assert_called_once_with("RGB", (1323, 14998))

    def test_real_local_engine_reads_a_scanned_pdf_without_network(self):
        lines = ("POLICY SUPPORT 2026 PROJECT APPLICATION", "Maximum support amount is 50000 yuan.",
                 "Applications close on December 20, 2026.", "Eligible companies must register locally.")
        path = self.directory / "real-scan.pdf"
        with Image.new("RGB", (1200, 500), "white") as image:
            draw = ImageDraw.Draw(image)
            font = ImageFont.load_default(size=34)
            for index, line in enumerate(lines):
                draw.text((30, 40 + 90 * index), line, font=font, fill="black")
            image.save(path, format="PDF", resolution=100)
        with patch("requests.sessions.Session.request", side_effect=AssertionError("OCR 不应联网")), \
             patch("httpx.Client.send", side_effect=AssertionError("OCR 不应联网")):
            result = recognize_pdf_page(path, 0)
        self.assertIn("50000 yuan", " ".join(result.lines))
        self.assertGreaterEqual(result.minimum_confidence, 0.8)

    def test_empty_recognition_is_not_accepted(self):
        with Image.new("RGB", (600, 800), "white") as image, patch("app.policy_ocr._recognize_tile", return_value=prediction(lines=())):
            with self.assertRaisesRegex(ValueError, "足够正文"):
                recognize_image(image)

    def test_non_finite_confidence_is_rejected(self):
        with Image.new("RGB", (600, 800), "white") as image, patch("app.policy_ocr._recognize_tile", return_value=prediction(confidence=float("nan"))):
            with self.assertRaisesRegex(ValueError, "无效置信度"):
                recognize_image(image)

    def test_poster_headings_survive_reflow_and_counts_are_not_funding(self):
        lines = reflow_pdf("\n".join(("大赛累计吸引超7万家科创企业参赛，", "1.7万家优质企业获市级创新资金资助。",
                                     "参赛对象", "在本市注册、具有自主知识产权的科技型中小企业。",
                                     "奖励政策", "符合条件的企业可获20万元立项资金。")))
        fund = extract_fund_tags(lines)
        self.assertNotIn("万家", fund)
        self.assertIn("20万元", fund)
        self.assertIn("自主知识产权", extract_support_tags(lines))
        self.assertNotIn("20万元", extract_support_tags(lines))

    def test_poster_award_tiers_use_nearby_labels_without_repeating_amounts(self):
        poster = OCRResult(("奖励政策", "1、初创企业组支持", "A档：项目评分≥70分", "资金20万元",
                            "立项资金", "B档：60分≤项目评分≤69分，", "资金10万元",
                            "B档：60分≤项目评分≤69分，", "资金10万元",
                            "2、团队组支持", "立项资金", "资金20万元"), 0.99, 0.98)
        fund = extract_fund_tags(ocr_document_lines([("正文图片", poster)]))
        self.assertIn("A档:项目评分≥70分立项资金20万元", fund)
        self.assertIn("B档:60分≤项目评分≤69分，立项资金10万元", fund)
        self.assertEqual(fund.count("10万元"), 1)
        self.assertNotIn("立项资金资金", fund)

    def test_population_unit_guard_preserves_currency_written_as_renminbi(self):
        self.assertFalse(extract_fund_tags(["已有1.7万家企业获资金资助。", "累计支持1万名人才。", "奖励10万户。被资助5万个项目。 "]))
        self.assertIn("1000元人民币", extract_fund_tags(["对企业给予1000元人民币补贴。 "]))

    def test_long_png_poster_reduces_before_ocr_tiling(self):
        path = self.directory / "poster.png"
        with Image.new("RGBA", (800, 4000), "white") as image:
            image.save(path)
        with patch("app.policy_ocr.MAX_PIXELS", 1_000_000), \
             patch("app.policy_ocr._recognize_tile", return_value=prediction()) as recognize:
            self.assertEqual(recognize_image(path).lines[:len(POLICY_LINES)], POLICY_LINES)
        self.assertEqual([call.args[0].size for call in recognize.call_args_list], [(400, 1800), (400, 280)])

    def test_oversized_png_is_rejected_before_pixel_decode(self):
        path = self.directory / "large.png"
        path.write_bytes(b"fake")
        opened = Mock(width=10000, height=10000, format="PNG")
        with patch("PIL.Image.open") as loader:
            loader.return_value.__enter__.return_value = opened
            with self.assertRaisesRegex(ValueError, "像素上限"):
                recognize_image(path)
        opened.convert.assert_not_called()

    def test_missing_models_fail_without_a_network_download(self):
        with patch("app.policy_ocr._engine", None), patch("app.policy_ocr.find_spec", return_value=SimpleNamespace(origin=str(self.directory / "__init__.py"))), \
             patch("requests.sessions.Session.request", side_effect=AssertionError("不应下载模型")):
            with Image.new("RGB", (600, 800), "white") as image, self.assertRaisesRegex(ValueError, "模型不完整"):
                ImageDraw.Draw(image).text((20, 20), "OCR", fill="black")
                recognize_image(image)

    def test_cancel_during_image_recognition_is_propagated(self):
        with Image.new("RGB", (600, 800), "white") as image, self.assertRaises(Cancelled):
            recognize_image(image, heartbeat=Mock(side_effect=Cancelled("已中止")))

    def test_native_pdf_does_not_call_ocr(self):
        path = self.directory / "native.pdf"
        path.write_bytes(policy_pdf(POLICY_LINES))
        callback = Mock(side_effect=AssertionError("文字型 PDF 不应调用 OCR"))
        self.assertTrue(document_lines(path, "native.pdf", ocr=callback))
        callback.assert_not_called()

    def test_short_native_cover_is_preserved_without_ocr(self):
        writer = PdfWriter()
        writer.add_page(PdfReader(BytesIO(policy_pdf(["上海市科技创新企业扶持政策", "2026年11月1日"]))).pages[0])
        writer.add_page(PdfReader(BytesIO(policy_pdf(POLICY_LINES))).pages[0])
        path = self.directory / "cover.pdf"
        with path.open("wb") as stream:
            writer.write(stream)
        callback = Mock(side_effect=AssertionError("纯文字封面无需 OCR"))
        lines = document_lines(path, "cover.pdf", ocr=callback)
        self.assertIn("2026年11月1日", "".join(lines))
        self.assertIn("30万元", "".join(lines))
        callback.assert_not_called()

    def test_whitespace_only_pdf_separator_does_not_trigger_ocr(self):
        writer = PdfWriter()
        reader = PdfReader(BytesIO(policy_pdf([*POLICY_LINES, "\u3000\u3000"])))
        writer.append(reader)
        separator = writer.add_page(reader.pages[0])
        contents = DecodedStreamObject()
        contents.set_data(b"q BT /F1 12 Tf 40 760 Td <30003000> Tj ET Q")
        separator[NameObject("/Contents")] = contents
        path = self.directory / "with-separator.pdf"
        with path.open("wb") as stream:
            writer.write(stream)
        separator_text = PdfReader(path).pages[1].extract_text()
        self.assertTrue(separator_text)
        self.assertFalse(separator_text.strip())
        callback = Mock(side_effect=AssertionError("只有空格的分隔页无需 OCR"))
        self.assertIn("30万元", "".join(document_lines(path, "with-separator.pdf", ocr=callback)))
        callback.assert_not_called()

    def test_pdf_page_pixel_limit_is_checked_before_rendering(self):
        writer = PdfWriter()
        writer.add_blank_page(width=10000, height=10000)
        path = self.directory / "huge.pdf"
        with path.open("wb") as stream:
            writer.write(stream)
        with self.assertRaisesRegex(ValueError, "像素上限"), patch("app.policy_ocr.recognize_image") as recognize:
            recognize_pdf_page(path, 0)
        recognize.assert_not_called()

    def test_scanned_pdf_calls_ocr_for_the_image_page(self):
        path = self.directory / "scanned.pdf"
        path.write_bytes(raster_pdf())
        callback = Mock(return_value=POLICY_LINES)
        with patch("pypdf.PageObject.images", new_callable=PropertyMock,
                   side_effect=AssertionError("探测扫描页无需解码内嵌图像")) as images:
            lines = document_lines(path, "scanned.pdf", ocr=callback)
        images.assert_not_called()
        self.assertIn("30万元", "".join(lines))
        callback.assert_called_once_with(path, 0)

    def test_mixed_pdf_preserves_native_text_and_scanned_page(self):
        writer = PdfWriter()
        writer.add_page(PdfReader(BytesIO(policy_pdf(POLICY_LINES))).pages[0])
        writer.add_page(PdfReader(BytesIO(raster_pdf())).pages[0])
        path = self.directory / "mixed.pdf"
        with path.open("wb") as stream:
            writer.write(stream)
        callback = Mock(return_value=("补充规定：符合规定的创新创业团队也可申请支持，具体按照相关政策条件执行。",) * 3)
        lines = document_lines(path, "mixed.pdf", ocr=callback)
        self.assertIn("30万元", "".join(lines))
        self.assertIn("补充规定", "".join(lines))
        callback.assert_called_once_with(path, 1)

    def test_scanned_pdf_page_limit_does_not_return_a_truncated_body(self):
        path = self.directory / "many.pdf"
        path.write_bytes(raster_pdf(2))
        callback = Mock(return_value=POLICY_LINES)
        with self.assertRaisesRegex(ValueError, "OCR 页数上限"):
            document_lines(path, "many.pdf", ocr=callback, max_ocr_pages=1)
        self.assertEqual(callback.call_count, 1)

    def test_pdf_ocr_cancel_is_not_wrapped_as_a_parse_failure(self):
        path = self.directory / "cancel.pdf"
        path.write_bytes(raster_pdf())
        with self.assertRaises(Cancelled):
            document_lines(path, "cancel.pdf", ocr=Mock(side_effect=Cancelled("已中止")))

    def test_pdf_render_is_offline_and_releases_the_bitmap(self):
        path = self.directory / "scan.pdf"
        path.write_bytes(raster_pdf())
        with patch("app.policy_ocr.recognize_image", return_value=RESULT) as recognize:
            self.assertEqual(recognize_pdf_page(path, 0), RESULT)
        self.assertEqual(recognize.call_count, 1)

    def test_wechat_image_selection_uses_reported_dimensions_and_skips_footer(self):
        article = BeautifulSoup(
            '<article><img data-src="https://mmbiz.qpic.cn/header" data-w="600" data-ratio="0.18">'
            '<img data-src="https://mmbiz.qpic.cn/poster" data-w="1080" data-ratio="8.34">'
            '<p>来源：上海税务</p>'
            '<img data-src="https://mmbiz.qpic.cn/follow" data-w="1080" data-ratio="0.78"></article>', "lxml"
        ).article
        images = policy_images("https://mp.weixin.qq.com/s/article", article, "税费政策图解")
        self.assertEqual([img.url for img in images], ["https://mmbiz.qpic.cn/poster"])

    def test_image_links_skip_sharing_assets_and_unsafe_schemes(self):
        article = BeautifulSoup('<article><img src="/poster.jpg"><img src="/poster.jpg"><img src="/logo.png">'
                                '<img src="/small.png" width="100" height="100"><img src="javascript:alert(1)">'
                                '<img src="data:image/png;base64,aGVsbG8="></article>', "lxml").article
        images = policy_images("https://kjy.ecnu.edu.cn/policy.htm", article, "项目政策")
        self.assertEqual([image.url for image in images], ["https://kjy.ecnu.edu.cn/poster.jpg"])

    def test_ocr_evidence_html_escapes_recognized_markup(self):
        evidence = ocr_original("https://kjy.ecnu.edu.cn/policy.htm", "政策", ["<script>alert(1)</script>"], [("正文图片", RESULT)])
        self.assertNotIn(b"<script>", evidence.content)
        self.assertIn(b"&lt;script&gt;", evidence.content)


class PolicyOCRCollection(TestCase):
    title = "上海市科技创新企业扶持政策"
    url = "https://kjy.ecnu.edu.cn/ocr/page.htm"

    def setUp(self):
        directory = self.enterContext(TemporaryDirectory())
        self.db = Database(Path(directory) / "ocr.sqlite3")
        self.addCleanup(self.db.engine.dispose)
        self.db.initialize()
        self.config = self.db.config["sources"]["shanghai_policies"]
        self.config["ssme_cloud"]["enabled"] = False
        self.raw = (f'<meta charset="utf-8"><h1 class="title-info">{self.title}</h1>'
                    '<article class="wp_articlecontent"><img src="/poster.jpg"></article>').encode()
        with Image.new("RGB", (600, 800), "white") as image:
            stream = BytesIO()
            image.save(stream, format="JPEG")
            self.image = stream.getvalue()

    def run_policy(self, raw=None, data=None, **options):
        def download(db, original, filename, context):
            mime = "application/pdf" if filename.endswith(".pdf") else "image/jpeg"
            return store_content(db, [self.image if data is None else data], mime), filename

        with patch.object(PolicyCollector, "articles", return_value=[(self.url, "2026-11-01")]), \
             patch.object(PolicyCollector, "fetch", return_value=self.raw if raw is None else raw), \
             patch("app.attachments.fetch_original", side_effect=download):
            return RunManager(self.db).execute("shanghai_policies", overrides={"download_attachments": True, **options})

    def values(self):
        with self.db.engine.connect() as conn:
            return conn.scalar(select(records["policies"].c["values"]))

    def test_image_only_body_is_archived_and_extracted_in_first_run(self):
        with patch("app.collectors.policies.recognize_image", return_value=RESULT):
            result = self.run_policy()
        self.assertEqual((result["inserted"], result["updated"], result["failed"]), (1, 1, 0), result)
        values = self.values()
        self.assertEqual(values["状态"], "OCR待核对")
        self.assertIn("30万元", values["资助金额/力度"])
        self.assertIn("科技型中小企业", values["支持对象"])
        self.assertEqual(values["申报截止时间"], "2026-12-20")
        with self.db.engine.connect() as conn:
            roles = set(conn.scalars(select(attachments.c.role)))
            self.assertTrue({"page_html", "page_image", "policy_ocr"}.issubset(roles))

    def test_explicit_decorations_are_ignored_and_the_policy_poster_is_retained(self):
        raw = self.raw.replace(b'</article>', ('<img src="/q.jpg" alt="报名二维码"><img src="/header.jpg" title="网站横幅">'
            '<img src="/event.jpg" alt="活动合影"><footer><img src="/promo.jpg"></footer></article>').encode())
        with patch("app.collectors.policies.recognize_image", return_value=RESULT) as engine:
            self.assertEqual(self.run_policy(raw=raw)["failed"], 0)
        engine.assert_called_once()
        with self.db.engine.connect() as conn:
            urls = list(conn.scalars(select(attachments.c.source_url).where(attachments.c.role == "page_image")))
        self.assertEqual(urls, ["https://kjy.ecnu.edu.cn/poster.jpg"])
        self.assertIn("30万元", self.values()["资助金额/力度"])

    def test_wordless_file_is_cached_but_engine_failures_remain_retryable(self):
        with patch("app.collectors.policies.recognize_image", side_effect=ValueError("模型暂时不可用")) as engine:
            self.run_policy()
            self.run_policy()
        self.assertEqual(engine.call_count, 2)
        with patch("app.collectors.policies.recognize_image", side_effect=OCRNoText("未识别到足够正文")) as engine:
            self.run_policy()
            self.run_policy()
        engine.assert_called_once()
        self.assertEqual(self.values()["状态"], "待补全文")

    def test_policy_illustration_with_a_press_introduction_is_ocr_processed(self):
        raw = self.raw.replace(b'<img', ('<p>近期，《上海市科技创新企业扶持政策》（沪科规〔2025〕5号）已公开发布，'
                                        '并于2025年1月1日正式实施。配套措施将进一步支持科技创新企业发展。</p><img').encode())
        result = self.run_policy(raw=raw, download_attachments=False)
        self.assertEqual(result["failed"], 0)
        self.assertEqual(self.values()["状态"], "待补全文")
        self.assertIn("公开发布", self.values()["政策摘要"])
        with patch("app.collectors.policies.recognize_image", return_value=RESULT) as recognize:
            result = self.run_policy(raw=raw)
        recognize.assert_called_once()
        self.assertEqual(result["failed"], 0)
        self.assertEqual(self.values()["状态"], "OCR待核对")
        self.assertIn("30万元", self.values()["资助金额/力度"])

    def test_scanned_primary_pdf_is_ocr_processed_after_download(self):
        raw = (f'<meta charset="utf-8"><h1 class="title-info">{self.title}</h1>'
               f'<article class="wp_articlecontent"><a href="/policy.pdf">{self.title}.pdf</a></article>').encode()
        with patch("app.collectors.policies.recognize_pdf_page", return_value=RESULT) as recognize:
            result = self.run_policy(raw=raw, data=raster_pdf())
        self.assertEqual(result["failed"], 0, result)
        self.assertEqual(self.values()["状态"], "OCR待核对")
        self.assertIn("30万元", self.values()["资助金额/力度"])
        recognize.assert_called_once()

    def test_replay_uses_archived_images_without_requests(self):
        with patch("app.collectors.policies.recognize_image", return_value=RESULT):
            self.run_policy()
        with patch.object(PolicyCollector, "cached", side_effect=lambda mime, **_: [(self.url, self.url, self.raw)] if mime == "text/html" else []), \
             patch.object(PolicyCollector, "fetch", side_effect=AssertionError("不应请求网络")), \
             patch("app.attachments.fetch_original", side_effect=AssertionError("不应下载原件")), \
             patch("app.collectors.policies.recognize_image", return_value=RESULT):
            result = RunManager(self.db).execute("shanghai_policies", overrides={"replay_cache": True})
        self.assertEqual(result["failed"], 0, result)
        self.assertEqual(self.values()["状态"], "OCR待核对")

    def test_missing_image_archive_does_not_claim_full_text(self):
        with patch("app.collectors.policies.recognize_image", side_effect=AssertionError("不应识别不存在的图片")):
            result = self.run_policy(download_attachments=False)
        self.assertEqual(result["failed"], 0, result)
        self.assertEqual(self.values()["状态"], "待补全文")

    def test_low_confidence_keeps_pending_state_without_failing_the_job(self):
        with patch("app.collectors.policies.recognize_image", side_effect=ValueError("OCR 文字置信度不足")):
            result = self.run_policy()
        self.assertEqual(result["failed"], 0, result)
        self.assertEqual(self.values()["状态"], "待补全文")
        self.assertFalse(self.values()["资助金额/力度"])

    def test_low_confidence_saves_flagged_review_and_keeps_only_the_clear_deadline(self):
        low = OCRResult((*POLICY_LINES, "5"), 0.98, 0.23, (0.99,) * len(POLICY_LINES) + (0.23,))
        with patch("app.collectors.policies.recognize_image", return_value=low):
            first = self.run_policy()
        self.assertEqual(first["failed"], 0)
        self.assertEqual(self.values()["状态"], "待补全文")
        self.assertFalse(self.values()["资助金额/力度"])
        self.assertEqual(self.values()["申报截止时间"], "2026-12-20")
        with self.db.engine.connect() as conn:
            relative = conn.scalar(select(attachments.c.relative_path).where(attachments.c.role == "policy_ocr"))
            warning = conn.scalar(select(logs.c.message).where(logs.c.message.contains("置信度不足")))
            self.assertIn("已提取申报截止日 2026-12-20", warning)
        text = (self.db.attachment_root / relative).read_text(encoding="utf-8")
        self.assertIn("[低置信 23%] 5", text)
        self.assertIn("以下内容仅供人工核对", text)
        self.assertNotIn("整理后的正文", text)
        raw = self.raw.replace(b"poster.jpg", b"copied-poster.jpg")
        with patch("app.collectors.policies.recognize_image", side_effect=AssertionError("同文件哈希应复用识别结果")):
            repeat = self.run_policy(raw=raw)
        self.assertEqual(repeat["failed"], 0)
        self.assertEqual(self.values()["状态"], "待补全文")
        self.assertEqual(self.values()["申报截止时间"], "2026-12-20")

    def test_low_confidence_pdf_keeps_review_with_page_label(self):
        raw = (f'<meta charset="utf-8"><h1 class="title-info">{self.title}</h1>'
               f'<article class="wp_articlecontent"><a href="/policy.pdf">{self.title}.pdf</a></article>').encode()
        low = OCRResult(POLICY_LINES, 0.98, 0.72, (0.72, *([0.99] * (len(POLICY_LINES) - 1))))
        with patch("app.collectors.policies.recognize_pdf_page", return_value=low):
            result = self.run_policy(raw=raw, data=raster_pdf())
        self.assertEqual(result["failed"], 0)
        self.assertEqual(self.values()["状态"], "待补全文")
        self.assertFalse(self.values()["资助金额/力度"])
        with self.db.engine.connect() as conn:
            relative = conn.scalar(select(attachments.c.relative_path).where(attachments.c.role == "policy_ocr"))
        self.assertIn("第 1 页", (self.db.attachment_root / relative).read_text(encoding="utf-8"))

    def test_ocr_can_be_disabled(self):
        self.config["ocr"]["enabled"] = False
        with patch("app.collectors.policies.recognize_image", side_effect=AssertionError("不应启动 OCR")):
            result = self.run_policy()
        self.assertEqual(result["failed"], 0, result)
        self.assertEqual(self.values()["状态"], "待补全文")

    def test_manually_locked_amount_is_preserved_after_ocr_replay(self):
        with patch("app.collectors.policies.recognize_image", return_value=RESULT):
            self.run_policy()
        table = records["policies"]
        with self.db.write() as conn:
            values = conn.scalar(select(table.c["values"]))
            conn.execute(update(table).values(values=values | {"资助金额/力度": "人工核定"}, locked_fields=["资助金额/力度"]))
        with patch("app.collectors.policies.recognize_image", return_value=RESULT):
            self.run_policy()
        self.assertEqual(self.values()["资助金额/力度"], "人工核定")
