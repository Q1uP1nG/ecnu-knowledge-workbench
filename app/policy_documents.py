import re
import unicodedata
from pathlib import Path
from struct import error as StructError, unpack_from
from xml.etree import ElementTree
from zipfile import BadZipFile, ZipFile

from olefile import OleFileIO
from pypdf import PdfReader
from pypdf.errors import PyPdfError

from .errors import Cancelled


PDF_DRAW_OBJECT = {b"Do", b"INLINE IMAGE"}
PDF_PAINT = PDF_DRAW_OBJECT | {b"f", b"F", b"f*", b"B", b"B*", b"b", b"b*"}
PDF_TEXT = {b"Tj", b"TJ", b"'", b'"'}


def is_policy_document(filename, title):
    if Path(filename).suffix.lower() not in {".pdf", ".doc", ".docx"}:
        return False
    if re.search(r"申请表|申报表|申报书|申请书|承诺书|汇总表|推荐表|名单|清单|模板|样表", filename):
        return False
    document_years = set(re.findall(r"20\d{2}", unicodedata.normalize("NFKC", filename)))
    title_years = set(re.findall(r"20\d{2}", unicodedata.normalize("NFKC", title)))
    if document_years and title_years and document_years.isdisjoint(title_years):
        return False
    stem = re.sub(r"^附件\s*[一二三四五六七八九十\d]*[：:、.\s]*", "", Path(filename).stem)
    normalize = lambda text: re.sub(r"[^\u4e00-\u9fffA-Za-z]", "", unicodedata.normalize("NFKC", text)).replace("年度", "年")
    name, heading = normalize(stem), normalize(title)
    if name.endswith("申报指南") and heading.endswith("申报的通知"):
        name, heading = name.removesuffix("申报指南"), heading.removesuffix("申报的通知")
    return min(len(name), len(heading)) >= 10 and (name in heading or heading in name)


def has_policy_title(lines, title):
    simplify = lambda text: re.sub(r"[^\w]|_", "", unicodedata.normalize("NFKC", text)).casefold()
    heading = simplify(title)
    return len(heading) >= 12 and heading in simplify("".join(lines[:4])[:360])


def reflow_pdf(text):
    text = unicodedata.normalize("NFKC", text).replace("«", "《").replace("»", "》")
    result = []
    boundary = re.compile(r"^(?:第[一二三四五六七八九十百\d]+[章条]|[（(][一二三四五六七八九十\d]+[）)]|"
                          r"[一二三四五六七八九十\d]+[、.．]|[\u4e00-\u9fff]{1,12}〔20\d{2}〕\d+号$|"
                          r"20\d{2}年\d{1,2}月\d{1,2}日$|[A-Z]档[：:])")
    standalone = re.compile(r"^(?:上海市|普陀区|中共).{0,60}(?:委员会|财政局|人民政府办公厅(?:文件)?|管理办法|行动方案|实施细则)$")
    heading = re.compile(r"^第[一二三四五六七八九十百\d]+[章条](?:[（(][^）)]{1,30}[）)]|.{1,20})?$")
    label = re.compile(r"^(?:(?:支持|扶持|资助|补贴|申报|申请|报名|参赛)(?:对象|范围|条件|要求|标准|时间|方式)|"
                       r"适用范围|基本条件|指标要求|申报截止时间|奖励政策|激励政策|赛程安排|赛道设置|组织架构|参与方式|咨询电话)[：:]?$")
    for raw in text.splitlines():
        line = raw.strip()
        if not line or re.fullmatch(r"[-—－–]+\s*\d+\s*[-—－–]+", line):
            continue
        line = re.sub(r"(?<=[\u4e00-\u9fff])\s+(?=[\u4e00-\u9fff\d〔])", "", line)
        line = re.sub(r"(?<=[\d〕])\s+(?=[\u4e00-\u9fff%])", "", line)
        line = re.sub(r"(?<=〔)\s+|\s+(?=〕)", "", line)
        line = re.sub(r"\s+", " ", line)
        if (result and not re.search(r"[。；;：:!?！？.]$", result[-1])
                and not boundary.search(line) and not standalone.fullmatch(line)
                and not boundary.fullmatch(result[-1]) and not standalone.fullmatch(result[-1])
                and not label.fullmatch(line) and not label.fullmatch(result[-1])
                and not heading.fullmatch(result[-1])):
            result[-1] += line
        else:
            result.append(line)
    return result


def word_binary_text(path):
    # MS-DOC 2.4.1: use the main story's piece table, excluding stale bytes and other stories.
    with OleFileIO(str(path)) as document:
        word = document.openstream("WordDocument").read()
        signature, version = unpack_from("<HH", word)
        flags, = unpack_from("<H", word, 10)
        if signature != 0xA5EC or version < 0x00C1 or flags & 0x8100:
            raise ValueError("旧版 Word 附件的格式不受支持或已加密")
        words, = unpack_from("<H", word, 32)
        longs_offset = 34 + words * 2
        longs, = unpack_from("<H", word, longs_offset)
        pairs_offset = longs_offset + 2 + longs * 4
        pairs, = unpack_from("<H", word, pairs_offset)
        if longs < 4 or pairs <= 33:
            raise ValueError("旧版 Word 附件缺少正文索引")
        main_length, = unpack_from("<I", word, longs_offset + 2 + 3 * 4)
        offset, size = unpack_from("<II", word, pairs_offset + 2 + 33 * 8)
        if not 0 < main_length <= 500_000 or not 5 <= size <= 1_000_000:
            raise ValueError("旧版 Word 附件正文或索引超过解析限制")
        table = document.openstream("1Table" if flags & 0x0200 else "0Table")
        table.seek(offset)
        index = table.read(size)
    cursor = 0
    while cursor < len(index) and index[cursor] == 1:
        length, = unpack_from("<H", index, cursor + 1)
        cursor += 3 + length
    if cursor >= len(index) or index[cursor] != 2:
        raise ValueError("旧版 Word 附件缺少正文片段")
    length, = unpack_from("<I", index, cursor + 1)
    table = index[cursor + 5:]
    if len(table) != length or length < 16 or (length - 4) % 12:
        raise ValueError("旧版 Word 附件正文索引无效")
    count = (length - 4) // 12
    positions = unpack_from(f"<{count + 1}I", table)
    if positions[0] != 0 or positions[-1] < main_length or any(a >= b for a, b in zip(positions, positions[1:])):
        raise ValueError("旧版 Word 附件正文范围无效")
    chunks = []
    for i, (start, end) in enumerate(zip(positions, positions[1:])):
        if start >= main_length:
            break
        offset, = unpack_from("<I", table, (count + 1) * 4 + i * 8 + 2)
        compressed = bool(offset & 0x40000000)
        start_byte = (offset & 0x3FFFFFFF) // (2 if compressed else 1)
        end_byte = start_byte + (min(end, main_length) - start) * (1 if compressed else 2)
        if end_byte > len(word):
            raise ValueError("旧版 Word 附件正文不完整")
        chunks.append(word[start_byte:end_byte].decode("cp1252" if compressed else "utf-16-le", errors="replace"))
    return re.sub(r"\x13[^\x13\x14\x15]*[\x14\x15]|\x15", "", "".join(chunks))


def document_lines(path, filename, *, ocr=None, max_ocr_pages=20, page_text=None):
    try:
        if path.stat().st_size > 50 * 1024 * 1024:
            raise ValueError("政策附件超过解析大小上限")
        if Path(filename).suffix.lower() == ".pdf":
            with path.open("rb") as stream:
                reader = PdfReader(stream)
                if reader.is_encrypted:
                    raise ValueError("加密政策附件需人工核对")
                if len(reader.pages) > 100:
                    raise ValueError("政策附件超过解析页数上限")
                pages, length, stream_size, ocr_pages = [], 0, 0, 0
                for index, page in enumerate(reader.pages):
                    contents = page.get_contents()
                    page_size = len(contents.get_data()) if contents is not None else 0
                    stream_size += page_size
                    if stream_size > 32 * 1024 * 1024:
                        raise ValueError("政策附件解码内容超过解析上限")
                    text = page.extract_text() or ""
                    needs_ocr = False
                    if ocr is not None and page_size and len(re.sub(r"\s+", "", text)) < 80:
                        operators = PDF_DRAW_OBJECT if text.strip() else PDF_PAINT if text else PDF_PAINT | PDF_TEXT
                        needs_ocr = any(operator in operators for _, operator in contents.operations)
                    if needs_ocr:
                        ocr_pages += 1
                        if ocr_pages > max_ocr_pages:
                            raise ValueError("扫描页超过 OCR 页数上限，保留待补全文")
                        text = "\n".join(ocr(path, index))
                    length += len(text)
                    if length > 500_000:
                        raise ValueError("政策附件文本超过解析上限")
                    pages.append(text)
                    if page_text is not None:
                        page_text.append(reflow_pdf(text))
                lines = reflow_pdf("\n".join(pages))
        elif Path(filename).suffix.lower() == ".docx":
            with ZipFile(path) as archive:
                info = archive.getinfo("word/document.xml")
                if info.file_size > 4 * 1024 * 1024:
                    raise ValueError("政策附件文档内容超过解析上限")
                root = ElementTree.fromstring(archive.read(info))
            ns = {"w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main"}
            for parent in root.iter():
                for removed in parent.findall("w:del", ns) + parent.findall("w:moveFrom", ns):
                    parent.remove(removed)
            lines = ["".join(run.text or "" for run in node.iterfind(".//w:t", ns)).strip()
                     for node in root.iterfind(".//w:p", ns)]
            lines = [re.sub(r"\s+", " ", line) for line in lines if line]
        elif Path(filename).suffix.lower() == ".doc":
            text = word_binary_text(path)
            lines = [line.strip() for line in re.split(r"[\r\n\x07\x0b]", text) if line.strip()]
        else:
            raise ValueError("暂不支持此政策附件格式")
    except Cancelled:
        raise
    except (PyPdfError, BadZipFile, KeyError, ElementTree.ParseError, OSError, RuntimeError, StructError) as exc:
        raise ValueError(f"政策附件无法解析（{type(exc).__name__}）") from exc
    if len("".join(lines)) < 80:
        raise ValueError("政策附件无足够可提取文字，需人工核对或 OCR")
    return lines
