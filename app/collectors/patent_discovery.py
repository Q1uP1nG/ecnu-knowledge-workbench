"""Offline discovery only. No network clients, ingest calls or database writes."""
import json
import re
import unicodedata
from collections import defaultdict
from dataclasses import dataclass

from pypdf import PdfReader

from ..patent_identity import cn_grant_number, patent_number_text


# Require an explicit check digit. Do not turn arbitrary 12-digit numbers into grants.
APPLICATION = re.compile(r"(?<![A-Z0-9.])(?:(?:CN|ZL)[ \t]*)?20\d{2}[12389]\d{7}[ \t]*\.[ \t]*[0-9X](?![A-Z0-9])")
DOCUMENT = re.compile(r"(?<![A-Z0-9/])(?:CN|US|EP|JP|KR|GB|DE|FR|AU|CA)[ \t]*\d{6,12}[ \t]*[BCUSY]\d?(?![A-Z0-9])")
GRANT_FORMAT = re.compile(r"CN\d{9}[BCUSY]\d?|US\d{7,9}B[12]|(?:EP|JP|KR|GB|DE|FR|AU|CA)\d{6,12}B\d?")
APP_KEY = re.compile(r"patent:(?:CN|ZL)?(20\d{2}[12389]\d{7})(?:\.[0-9X])?")


def publication_number(value):
    return re.sub(r"^US0+(?=\d)", "US", patent_number_text(value))


@dataclass(frozen=True)
class Evidence:
    source: str
    location: str
    faculty_code: str = ""
    page: int = 0
    excerpt: str = ""
    title: str = ""
    inventors: str = ""
    unit: str = ""


def extract(text, source, location, *, faculty_code="", page=0):
    normalized = unicodedata.normalize("NFKC", text)
    for line in normalized.splitlines():
        upper = line.upper()
        # A single intact five-column row can provide hints. Never carry a unit across rows.
        cells = [s.strip() for s in re.split(r"\s*\|\s*|\t+| {3,}", line.strip().strip("|"))]
        hints = {}
        if (source == "bulletin" and len(cells) == 5 and DOCUMENT.fullmatch(cells[0].upper())
                and cells[4] in {"发明", "发明专利", "实用新型", "外观设计"}
                and not DOCUMENT.search(" ".join(cells[1:]).upper())):
            hints = dict(title=cells[1], inventors=cells[2], unit=cells[3])
        for pattern in (APPLICATION, DOCUMENT):
            for match in pattern.finditer(upper):
                raw = patent_number_text(match[0])
                if pattern is APPLICATION:
                    # The formatting helper verifies the digit. Never infer grant status here.
                    verified = cn_grant_number(raw)
                    number = "CN" + verified[2:] if verified else raw
                    kind = "application" if verified else "invalid"
                else:
                    number = publication_number(raw)
                    kind = "publication" if GRANT_FORMAT.fullmatch(number) else "uncertain"
                snippet = line[max(0, match.start() - 32):match.end() + 100].strip()
                yield (kind, number), Evidence(source, location, faculty_code, page, snippet, **hints)


def bulletin_pages(path):
    if path.stat().st_size > 50 * 1024 * 1024:
        raise ValueError("简报超过 50 MB")
    if path.suffix.lower() == ".txt":
        yield from path.read_text(encoding="utf-8-sig").split("\f")
        return
    if path.suffix.lower() != ".pdf":
        raise ValueError("仅支持 PDF 或 UTF-8 TXT")
    with path.open("rb") as stream:
        reader = PdfReader(stream)
        if reader.is_encrypted or len(reader.pages) > 100:
            raise ValueError("简报加密或超过 100 页")
        for page in reader.pages:
            yield page.extract_text(extraction_mode="layout") or page.extract_text() or ""


def collect(conn, bulletins, faculty=True):
    sources = defaultdict(set)
    warnings = []
    if faculty:
        for code, url, data in conn.execute('SELECT record_code,source_url,"values" FROM kb_faculty'):
            text = json.loads(data).get("代表性成果") or ""
            for key, proof in extract(text, "faculty", url or "", faculty_code=code or ""):
                sources[key].add(proof)
    for path in dict.fromkeys(p.resolve() for p in bulletins):
        count = 0
        try:
            for page, text in enumerate(bulletin_pages(path), 1):
                if not text.strip():
                    warnings.append(f"{path.name} 第 {page} 页无文本，需检查或 OCR")
                for key, proof in extract(text, "bulletin", path.as_uri(), page=page):
                    sources[key].add(proof)
                    count += 1
            if not count:
                warnings.append(f"{path.name} 未识别到号码")
        except Exception as exc:
            warnings.append(f"{path.name} 解析未完成：{exc}")
    return sources, warnings


def identity_keys(kind, number):
    if kind == "application":
        return {"patent:" + number[2:], "patent:" + number[2:14]}
    # A publication is not an application. Keep the jurisdiction even for equal numeric stems.
    return {"patent-document:" + number}


def index(conn):
    owners = defaultdict(set)
    aliases = set()
    codes = {}
    for rid, code, primary, unique, data in conn.execute(
            'SELECT id,record_code,number_key,unique_key,"values" FROM kb_patents'):
        codes[rid] = code or str(rid)
        values = json.loads(data)
        for field in ("申请号", "专利号"):
            raw = patent_number_text(values.get(field))
            if match := APP_KEY.fullmatch("patent:" + raw):
                owners["patent:" + match[1]].add(rid)
        for key in (primary, unique):
            if match := APP_KEY.fullmatch(key or ""):
                owners["patent:" + match[1]].add(rid)
        if full := publication_number(values.get("公开/公告号")):
            owners["patent-document:" + full].add(rid)
    for key, rid in conn.execute("SELECT key,record_id FROM patent_keys"):
        aliases.add(re.sub(r"^patent:US0+(?=\d)", "patent:US", key))
        if match := APP_KEY.fullmatch(key):
            owners["patent:" + match[1]].add(rid)
    for full, rid in conn.execute("SELECT full_number,patent_id FROM patent_publications"):
        owners["patent-document:" + publication_number(full)].add(rid)

    def exclusions(sql):
        keys = set()
        for key, in conn.execute(sql):
            keys.add(re.sub(r"^(patent(?:-document)?:US)0+(?=\d)", r"\1", key))
            if match := APP_KEY.fullmatch(key):
                keys.add("patent:" + match[1])
        return keys

    blocked = exclusions("SELECT key FROM record_tombstones WHERE kind='patents'")
    revoked = exclusions("SELECT key FROM patent_revoked_keys")

    def classify(kind, number):
        if kind == "invalid":
            return "invalid", []
        if kind == "uncertain":
            return "review", []
        keys = identity_keys(kind, number)
        hits = set().union(*(owners[key] for key in keys))
        if kind == "publication":
            # Old deletion markers can lack the kind suffix or CN prefix.
            stem = re.sub(r"[BCUSY]\d?$", "", number)
            keys.add("patent:" + stem)
            if stem.startswith("CN"):
                keys.add("patent:" + stem[2:])
        if keys & blocked:
            state = "blocked"
        elif keys & revoked or len(hits) > 1 or (not hits and keys & aliases):
            state = "review"
        elif hits:
            state = "existing"
        else:
            state = "candidate"
        return state, sorted(codes[rid] for rid in hits)

    return classify
