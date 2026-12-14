import math
import os
import re
from dataclasses import dataclass
from importlib.util import find_spec
from io import BytesIO
from pathlib import Path
from threading import Lock

from .errors import Cancelled

MAX_PIXELS = 24_000_000
MAX_POSTER_PIXELS = 60_000_000
_engine = None
_engine_lock = Lock()
_render_lock = Lock()


class OCRNoText(ValueError):
    pass


@dataclass(frozen=True)
class OCRResult:
    lines: tuple[str, ...]
    confidence: float
    minimum_confidence: float
    line_confidences: tuple[float, ...] = ()

    def warning(self, minimum):
        if self.minimum_confidence < minimum or self.confidence < max(0.9, minimum):
            return f"OCR 文字置信度不足（最低 {self.minimum_confidence:.0%}，平均 {self.confidence:.0%}），保留待补全文"
        return ""


def _get_engine():
    global _engine
    if _engine is None:
        spec = find_spec("rapidocr")
        if spec is None:
            raise ValueError("未安装 OCR 依赖，请重新安装 requirements.txt")
        root = Path(spec.origin).parent / "models"
        models = {"Det.model_path": root / "PP-OCRv6_det_small.onnx",
                  "Rec.model_path": root / "PP-OCRv6_rec_small.onnx",
                  "Cls.model_path": root / "ch_ppocr_mobile_v2.0_cls_mobile.onnx"}
        if not all(path.is_file() for path in models.values()):
            raise ValueError("本地 OCR 模型不完整，请重新安装 rapidocr==3.10.0；离线识别不会自动下载模型")
        from rapidocr import RapidOCR
        _engine = RapidOCR(params={key: str(path) for key, path in models.items()} | {
            "Global.log_level": "error", "Global.text_score": 0.0,
            "Det.limit_type": "max", "Det.limit_side_len": 1800,
            "EngineConfig.onnxruntime.intra_op_num_threads": min(4, os.cpu_count() or 2),
            "EngineConfig.onnxruntime.inter_op_num_threads": 1,
        })
    return _engine


def _recognize_tile(image):
    if all(low == high for low, high in image.getextrema()):
        return None
    stream = BytesIO()
    image.save(stream, format="PNG", compress_level=0)
    try:
        with _engine_lock:
            return _get_engine()(stream.getvalue(), text_score=0.0)
    except (Cancelled, ValueError):
        raise
    except Exception as exc:
        raise ValueError(f"本地 OCR 运行失败（{type(exc).__name__}）") from exc


def recognize_image(source, *, heartbeat=None, min_confidence=0.8, keep_low_confidence=False):
    try:
        from PIL import Image, ImageOps
    except ImportError as exc:
        raise ValueError("未安装 OCR 图片依赖，请重新安装 requirements.txt") from exc
    if not 0 < min_confidence <= 1:
        raise ValueError("OCR 最低置信度须在 0 到 1 之间")
    try:
        if isinstance(source, (str, Path)):
            if Path(source).stat().st_size > 50 * 1024 * 1024:
                raise ValueError("OCR 图片超过文件大小上限")
            with Image.open(source) as opened:
                if opened.format == "JPEG" and MAX_PIXELS < opened.width * opened.height <= 120_000_000:
                    factor = 2 ** math.ceil(math.log2(max(opened.width / 1600, math.sqrt(opened.width * opened.height / MAX_PIXELS))))
                    opened.draft("RGB", (max(1, opened.width // factor), max(1, opened.height // factor)))
                if opened.width * opened.height <= MAX_PIXELS:
                    image = ImageOps.exif_transpose(opened).convert("RGB")
                elif (opened.format == "PNG" and 600 <= opened.width <= 3200
                      and 4 * opened.width <= opened.height <= 30000
                      and opened.width * opened.height <= MAX_POSTER_PIXELS
                      and math.ceil(opened.width / 2) * math.ceil(opened.height / 2) <= MAX_PIXELS):
                    # PNG has no JPEG-style draft decoding. Serialize large decodes and halve each dimension.
                    with _render_lock, opened.reduce(2) as reduced:
                        opened.close()
                        image = reduced.convert("RGB")
                else:
                    raise ValueError("OCR 图片超过像素上限")
        else:
            if source.width * source.height > MAX_PIXELS:
                raise ValueError("OCR 图片超过像素上限")
            image = source.convert("RGB")
    except (OSError, Image.DecompressionBombError) as exc:
        raise ValueError(f"OCR 图片无法读取（{type(exc).__name__}）") from exc
    try:
        if image.width < 300 or image.height < 150:
            return None
        if image.width > 1600:
            resized = image.resize((1600, max(1, round(image.height * 1600 / image.width))))
            image.close()
            image = resized
        records = []
        for offset in range(0, max(1, image.height - 80), 1720):
            if heartbeat:
                heartbeat()
            bottom = min(offset + 1800, image.height)
            with image.crop((0, offset, image.width, bottom)) as tile:
                result = _recognize_tile(tile)
            if result is None or result.txts is None:
                continue
            if result.scores is None or result.boxes is None or not (len(result.txts) == len(result.scores) == len(result.boxes)):
                raise ValueError("OCR 返回的文本、置信度和位置不一致")
            for text, confidence, box in zip(result.txts, result.scores, result.boxes):
                text = re.sub(r"\s+", " ", str(text)).strip()
                score = float(confidence)
                if not math.isfinite(score) or not 0 <= score <= 1:
                    raise ValueError("OCR 返回无效置信度")
                if not text or not re.search(r"[\w\u4e00-\u9fff]", text):
                    continue
                top = offset + min(float(point[1]) for point in box)
                height = max(float(point[1]) for point in box) - (top - offset)
                if any(previous[0] == text and abs(previous[2] - top) < max(10, height / 2) for previous in records[-20:]):
                    continue
                records.append((text, score, top))
        if sum(len(text) for text, _, _ in records) < 80:
            raise OCRNoText("OCR 未识别到足够正文，需人工核对")
        weighted = sum(len(text) * score for text, score, _ in records) / sum(len(text) for text, _, _ in records)
        minimum = min(score for _, score, _ in records)
        recognized = OCRResult(tuple(text for text, _, _ in records), weighted, minimum,
                               tuple(score for _, score, _ in records))
        if not keep_low_confidence and (warning := recognized.warning(min_confidence)):
            raise ValueError(warning)
        return recognized
    finally:
        image.close()


def recognize_pdf_page(path, page_index, **options):
    try:
        import pypdfium2 as pdfium
        with _render_lock, pdfium.PdfDocument(path) as document:
            if not 0 <= page_index < len(document):
                raise ValueError("OCR 页码超出 PDF 范围")
            page = document[page_index]
            width, height = page.get_size()
            if width <= 0 or height <= 0 or math.ceil(width * 2) * math.ceil(height * 2) > MAX_PIXELS:
                raise ValueError("PDF 扫描页超过 OCR 像素上限")
            bitmap = page.render(scale=2, rev_byteorder=True)
            image = bitmap.to_pil().copy()
        try:
            result = recognize_image(image, **options)
            if result is None:
                raise OCRNoText("PDF 扫描页尺寸不足，需人工核对")
            return result
        finally:
            image.close()
    except Cancelled:
        raise
    except (ImportError, OSError, RuntimeError) as exc:
        raise ValueError(f"PDF 扫描页无法进行 OCR（{type(exc).__name__}）") from exc
