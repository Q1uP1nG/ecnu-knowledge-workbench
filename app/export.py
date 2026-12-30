import ast
import csv
import gzip
import json
import re
import zlib
from collections import Counter, defaultdict
from contextlib import contextmanager, nullcontext
from functools import cache
from io import BytesIO, TextIOWrapper
from pathlib import Path
from tempfile import SpooledTemporaryFile, TemporaryDirectory, gettempdir
from threading import Lock
from time import monotonic, time
from uuid import uuid4
from urllib.parse import unquote, urlsplit
from zipfile import ZIP_DEFLATED, ZIP_STORED, ZipFile

from bs4 import BeautifulSoup
from openpyxl import Workbook
from openpyxl.cell import WriteOnlyCell
from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
from openpyxl.comments import Comment
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.hyperlink import Hyperlink
from sqlalchemy import func, or_, select

from . import store
from .policy_calendar import is_calendar_policy_link, policy_source_url
from .policy_identity import CLOUD_POLICY_PREFIX, is_base_designation, is_learning_recap, wechat_article_url, wechat_non_policy
from .attachments import attachment_read_lease, archive_matches, clean_filename, original_path
from .db import attachments, org, paper_org, policy_keys, records, snapshots, sources
from .errors import NotFound
from .schema import (AMOUNTS, APPLICATION_STATUS, POLICY_CALCULATED, CHOICES, COMPANY, DATES, HINTS, INTEGERS, LONG_FIELDS, PATENT_NUMBER_FIELDS,
                     LEARNING_ACTIVITY, POLICY, RESEARCH, SERVICE, SPECS)
from .store import UNIT_RECORD_KINDS, Conflict, local_date, record_filters, record_view, unit_record_filter

GROUPS = {SERVICE: ("services",), POLICY: ("policies",), COMPANY: ("companies",),
          RESEARCH: UNIT_RECORD_KINDS}
SCHOOL_KINDS = GROUPS[RESEARCH]
COMPRESSED_SUFFIXES = {".pdf", ".docx", ".xlsx", ".pptx", ".zip", ".7z", ".png", ".jpg", ".jpeg", ".gif", ".webp"}
EXCEL_SHEETS = {"services": SERVICE, "policies": POLICY, "companies": COMPANY,
                "faculty": "师资信息", "patents": "专利清单", "papers": "论文数据", "projects": "学院项目"}
EXCEL_NAMES = EXCEL_SHEETS | {"policies": "扶持政策库", "research": RESEARCH, "all": "华东师大科技园知识库"}
BUNDLE_WORKBOOKS = ("companies", "policies", "research", "services")
TRUNCATION_NOTE = "\n…[超长内容已截断，完整记录可在 JSONL 中取得]"
MAX_DATA_ROW_HEIGHT = 66
ZIP_SUPPLEMENTARY_CHAR = re.compile(r"[\U00010000-\U0010ffff]")
# Windows Compressed Folders rejects an archive with a 260-byte member path.
ZIP_MAX_PATH_BYTES = 259
FACULTY_UNIT_COLUMN = "关联院系"
WIDE_FIELDS = LONG_FIELDS | {"研究方向关键词", "技术领域关键词", "成果简介"}
WIDE_CHARACTERS = re.compile(r"[\u2e80-\uffef\U00020000-\U0003ffff]")
POLICY_FILES = "政策原件与附件"
POLICY_FILE_COLUMNS = ("记录编号", "政策名称", "文件名称", "用途", "状态", "包内文件", "原始入口", "说明", "包内相对路径（请先完整解压）")
POLICY_FILE_ROLES = {
    "page_html": "政策原文网页", "policy_original": "政策原件", "policy_attachment": "政策附件",
    "policy_reprint": "服务云转载", "contest_reprint": "赛事转载",
    "manual_upload": "手动归档", "attachment_hint": "附件线索",
}
POLICY_FILE_STATUSES = {"downloaded": "已打包", "manual": "已打包", "failed": "未取得",
                        "link_only": "仅有入口", "no_attachment": "无归档记录"}

POLICY_SOURCE_FILE_ROLES = {"page_html", "policy_reprint", "contest_reprint"}
POLICY_EXCEL_FILE_ROLES = POLICY_SOURCE_FILE_ROLES | {"policy_attachment", "manual_upload", "attachment_hint"}
POLICY_ATTACHMENT_HINT = re.compile(r"^(?:见|详见)(?:原文|原发布页|附件发布页)|[（(](?:二维码|小程序)[）)]|^https?://", re.I)
POLICY_FILE_LAYOUT_NAMES = {"无", "待核实", "见政策附件栏"}
POLICY_FILE_INFO_SUFFIX = re.compile(r"[（(](?:HTML|PDF|DOCX?|WORD|XLSX?|EXCEL|ZIP|7Z|PNG|JPEG|WEBP)\s*[，,].*[）)]$", re.I)
POLICY_SOURCE_FILENAME = re.compile(r"\.(?:s?html?|pdf|docx?|xlsx?|wps|pptx|zip|7z|png|jpe?g|webp)$", re.I)

POLICY_FILE_URL_TOKEN = re.compile(r"(?:[0-9]{6,}|[0-9a-f-]{16,}|(?=[A-Za-z0-9_-]*[A-Za-z])(?=(?:[A-Za-z_-]*\d){4})[A-Za-z0-9_-]{25,})", re.I)
POLICY_ATTACHMENT_NUMBER = re.compile(r"^\s*\d{1,3}[.．、]\s*(?=\S.*\.[A-Za-z0-9]+$)")
STARTUP_TEMPLATE_LABELS = {
    ("templateUrl", "promise"): "承诺书",
    ("templateUrl", "promise", "team"): "承诺书（团队）",
    ("templateUrl", "promise", "company"): "承诺书（企业）",
    ("templateUrl", "promiseTeam"): "承诺书（团队）",
    ("templateUrl", "promiseCompany"): "承诺书（企业）",
    ("templateUrl", "mainDocUrl"): "主申报材料",
    ("templateUrl", "baseDocUrl"): "基础申报材料",
    ("templateUrl", "application"): "申报书",
    ("templateUrl", "applicationPdf"): "申报书",
    ("templateUrl", "promisePdf"): "承诺书",
    ("applicationTemplateFile",): "申报模板",
    ("commitmentTemplateFile",): "承诺书模板",
    ("bpTemplateFiles",): "商业计划书模板",
}


def startup_attachment_labels(data):
    from .collectors.startup_sh import professional_events, public_file

    def items(value, keys=()):
        if isinstance(value, dict):
            for key, item in value.items():
                yield from items(item, (*keys, key))
        elif isinstance(value, list):
            for item in value:
                yield from items(item, keys)
        elif (target := public_file(value)) and (label := STARTUP_TEMPLATE_LABELS.get(keys)):
            yield target, label

    for page_url, _, _, detail in professional_events(data):
        names = defaultdict(set)
        for target, label in items(detail):
            names[target].add(label)
        for target, labels in names.items():
            if labels == {"承诺书（团队）", "承诺书（企业）"}:
                label = "承诺书（团队及企业）"
            elif len(labels) == 1:
                label = next(iter(labels))
            else:
                continue
            ext = Path(unquote(urlsplit(target).path)).suffix.lower()
            if POLICY_SOURCE_FILENAME.search(ext):
                yield (page_url, target), label + ext


def policy_file_evidence(conn):
    from .collectors.base import link
    from .collectors.notices import archived_originals
    from .collectors.policies import POLICY_PDF_COVERS
    from .collectors.startup_sh import PROFESSIONAL, public_data

    table = records["policies"]
    hosts = ("stcsm.sh.gov.cn", "jw.dhu.edu.cn", *POLICY_PDF_COVERS)
    pages = or_(*(snapshots.c.url.startswith(f"https://{prefix}{host}/") for host in hosts for prefix in ("", "www.")))
    current = (select(snapshots.c.url, snapshots.c.content_gzip,
                      func.row_number().over(partition_by=snapshots.c.url,
                                             order_by=(snapshots.c.last_seen_at.desc(), snapshots.c.id.desc())).label("rank"))
               .where(snapshots.c.source_id == "shanghai_policies", snapshots.c.http_status == 200,
                      (snapshots.c.url == PROFESSIONAL) | (
                          pages
                          & snapshots.c.content_type.like("text/html%")
                          & snapshots.c.url.in_(select(table.c.source_url))))
               .subquery())
    primary, labels = defaultdict(dict), {}
    for page, compressed in conn.execute(select(current.c.url, current.c.content_gzip).where(current.c.rank == 1)):
        try:
            raw = gzip.decompress(compressed)
            if page == PROFESSIONAL:
                labels.update(startup_attachment_labels(public_data(raw)))
                continue
        except (ValueError, TypeError, OSError, EOFError, zlib.error):
            continue
        document = BeautifulSoup(raw, "lxml")
        host = urlsplit(page).hostname.removeprefix("www.")
        if selector := POLICY_PDF_COVERS.get(host):
            heading = document.select_one("#ivs_title, .text-tit .flex-tit, .text-tit > div[title]:first-child")
            title = " ".join(t.strip() for t in heading.find_all(string=True, recursive=False) if t.strip()) if heading else ""
            covers = archived_originals(page, title or "政策原文", document, raw, None, extra=document.select(selector))
            for cover in covers[1:]:
                if not urlsplit(cover.url).path.lower().endswith(".pdf"):
                    continue
                name = cover.filename
                # Both panels can also contain application forms. Require the notice title.
                if host in {"rsj.sh.gov.cn", "sipa.sh.gov.cn"}:
                    notice = document.title.get_text(strip=True).split("_")[0] if document.title else title
                    stem = Path(name).stem
                    if not notice or not (stem == notice or host == "rsj.sh.gov.cn" and
                            stem.endswith((f"（{notice}）", f"({notice})"))):
                        continue
                if title and re.fullmatch(r"hfbf\d+_?[a-z]?\.pdf", name, re.I):
                    name = clean_filename(title + ".pdf")
                primary[page][cover.url] = name
            continue
        if urlsplit(page).hostname == "jw.dhu.edu.cn":
            for body in document.select(".wp_articlecontent"):
                players = body.select(".wp_pdf_player[pdfsrc]")
                for player in players:
                    hint = player.get("sudyfile-attr", "")
                    if not isinstance(hint, str) or len(hint) > 512:
                        continue
                    try:
                        metadata = ast.literal_eval(hint)
                    except (ValueError, SyntaxError):
                        continue
                    target = link(page, player["pdfsrc"], "jw.dhu.edu.cn")
                    title = metadata.get("title") if isinstance(metadata, dict) else None
                    if not target or not isinstance(title, str) or not title.lower().endswith(".pdf"):
                        continue
                    title = clean_filename(title)
                    if len(players) == 1 and not body.get_text(" ", strip=True):
                        primary[page][target] = title
                    else:
                        labels[page, target] = title
            continue
        for section in document.select(".xgfj_wrap"):
            heading = section.find("div", recursive=False, string=re.compile(r"^\s*[【〖]?原文下载[】〗]?\s*$"))
            if heading is None:
                continue
            for a in section.select("a[href]"):
                name = a.get_text(" ", strip=True)
                target = link(page, a["href"].strip(), urlsplit(page).hostname)
                if target and name and POLICY_SOURCE_FILENAME.search(name):
                    primary[page][target] = clean_filename(name)
    return primary, labels


def policy_attachment_name(raw_name, page, url, evidence):
    name = POLICY_ATTACHMENT_NUMBER.sub("", raw_name.strip())
    suffix = Path(name).suffix
    if POLICY_FILE_URL_TOKEN.fullmatch(Path(name).stem):
        return evidence[1].get((page, url)) or f"名称待核实（{suffix.lstrip('.').upper() or '文件'}）"
    return name


def policy_excel_files(conn):
    by_record = defaultdict(list)
    query = (select(attachments.c.id, attachments.c.record_id, attachments.c.role, attachments.c.source_url, attachments.c.filename,
                    attachments.c.mime_type, attachments.c.fetch_status, attachments.c.sha256,
                    attachments.c.identity, attachments.c.relative_path)
             .where(attachments.c.kind == "policies", attachments.c.role.in_(POLICY_EXCEL_FILE_ROLES))
             .order_by(attachments.c.id))
    for file in conn.execute(query).mappings():
        by_record[file["record_id"]].append(file)
    return by_record


def policy_mirrors(db):
    return getattr(db, "config", {}).get("sources", {}).get("shanghai_policies", {}).get("attachment_mirrors", {})


def policy_file_pins(files, verified, mirrors):
    """Match reviewed documents by publisher URL, and mirrors by the original link before redirection."""
    required = {f["url"]: f["sha256"] for f in verified["files"]} if verified else {}
    pins = {}
    for file in files:
        if file["role"] != "policy_attachment":
            continue
        mirror = mirrors.get(file["identity"].removeprefix("policy_attachment:"), {})
        if expected := required.get(file["source_url"]) or mirror.get("sha256"):
            pins[file["id"]] = expected
    return required, pins


def policy_image(file):
    return (file.get("mime_type") or "").lower().startswith("image/")


def policy_originals(source_url, files, evidence, verified=None):
    published = evidence[0].get(source_url, {})
    if verified:
        published = published | {item["url"]: item["filename"] for item in verified["files"] if item.get("original")}
    if not published:
        return {}
    documents = [f for f in files if f["role"] == "policy_attachment" and not policy_image(f)]
    names = {f["source_url"]: published[f["source_url"]] for f in documents if f["source_url"] in published}
    # An identical PDF can also be archived from a second publisher's page.
    by_hash = {f["sha256"]: names[f["source_url"]] for f in documents if f.get("sha256") and f["source_url"] in names}
    for file in documents:
        if file.get("sha256") in by_hash:
            names.setdefault(file["source_url"], by_hash[file["sha256"]])
    return names


def policy_delivery_paths(code, source_url, files, evidence, originals):
    used, copies, paths = set(), {}, {}
    for file in files:
        if file.get("fetch_status") not in ("downloaded", "manual") or policy_image(file):
            continue
        url, name = file["source_url"], file["filename"]
        if file["role"] == "policy_attachment" and url in originals:
            name = originals[url]
        elif file["role"] in ("policy_attachment", "manual_upload"):
            name = policy_attachment_name(name, source_url, url, evidence)
        key = None
        if file["role"] == "policy_attachment" and file["sha256"]:
            key = (file["sha256"], file["mime_type"], name, Path(file["filename"]).suffix.lower())
        path = copies.get(key)
        if not path:
            path = policy_archive_path(code, file["id"], name, file["filename"], used)
            if key:
                copies[key] = path
        paths[file["id"]] = path
    return paths


def policy_excel_values(values, source_url, files, evidence, *, unavailable=(), code="0000", covered=(), verified=None):
    def missing(file):
        return (file.get("fetch_status") in ("failed", "link_only")
                or (file["source_url"], file.get("sha256") or "") in unavailable)

    source_files = [f for f in files if f["role"] in POLICY_SOURCE_FILE_ROLES
                    and (f["filename"] or "").strip() and not missing(f)]
    linked = {f["source_url"] for f in files if f["role"] == "policy_attachment" and not policy_image(f)}
    published_originals = policy_originals(source_url, files, evidence, verified)
    paths = policy_delivery_paths(code, source_url, files, evidence, published_originals)

    def delivered(file, default):
        path = paths.get(file.get("id"))
        return Path(path).name if path else default

    original = next((delivered(f, published_originals[f["source_url"]]) for f in files
                     if f["source_url"] in published_originals and not missing(f)), "")
    if not original:
        original = next((delivered(f, f["filename"].strip()) for f in source_files if f["source_url"] == source_url), "")
    if not original:
        info = POLICY_FILE_INFO_SUFFIX.sub("", str(values.get("文件信息") or "")).strip()
        legacy = str(values.get("来源") or "").strip()
        original = next((name for name in (info, legacy)
                         if POLICY_SOURCE_FILENAME.search(name) and not re.search(r"[/\\]", name)), "")
    if not original and source_files:
        original = delivered(source_files[0], source_files[0]["filename"].strip())

    # The publisher's “原文下载” section is role evidence. A matching title alone is not.
    known_metadata_names = set(published_originals.values())
    attachment_names = {}

    def add_attachment(name, url="", *, missing=False, packed=""):
        display = packed or policy_attachment_name(name, source_url, url, evidence)
        token = ("unnamed", url or name) if display.startswith("名称待核实（") else ("name", display)
        if missing:
            attachment_names.setdefault(token, display + "（未取得）")
        else:
            attachment_names[token] = display

    for file in files:
        name, role, url = (file["filename"] or "").strip(), file["role"], file["source_url"]
        if not name or role not in {"policy_attachment", "manual_upload"}:
            continue
        known_metadata_names.add(name)
        if file.get("id") in covered or policy_image(file) or (role == "policy_attachment" and url in published_originals):
            continue
        if name in POLICY_FILE_LAYOUT_NAMES or POLICY_ATTACHMENT_HINT.search(name):
            continue
        add_attachment(name, url, missing=missing(file), packed=delivered(file, ""))
    legacy_list = str(values.get("政策附件") or "")
    for name in sorted(known_metadata_names, key=len, reverse=True):
        legacy_list = re.sub(r"(?:^|(?<=[、\n]))\s*" + re.escape(name) + r"\s*(?=[、\n]|$)", "", legacy_list)
    # A list number followed by 、 is not itself a filename.
    legacy_list = re.sub(r"(^|[、\n])\s*\d{1,3}、\s*", r"\1", legacy_list)
    declared = [name.strip() for name in re.split(r"[、\n]+", legacy_list) if name.strip()]
    unresolved = any(name == "待核实" or POLICY_ATTACHMENT_HINT.search(name) for name in declared)
    unresolved |= bool(linked - published_originals.keys()) or any(f["role"] == "attachment_hint" for f in files)
    for name in declared:
        if name in POLICY_FILE_LAYOUT_NAMES or POLICY_ATTACHMENT_HINT.search(name):
            continue
        add_attachment(name)
    names = attachment_names.values()
    attachment_list = ("\n".join(f"{i}. {name}" for i, name in enumerate(names, 1))
                       if len(names) > 1 else next(iter(names), "待核实" if unresolved else "无"))
    return values | {"来源": original or ("待核实" if source_url else None), "政策附件": attachment_list}


def verified_reprints(conn, rows):
    """Group only unedited, matching cloud copies with a verified official record in this export."""
    candidates = {row["id"]: row for row in rows if row["source_id"] == "shanghai_policies"
                  and not row["locked_fields"] and row["review_status"] == "pending" and row["evidence_date"]}
    owners = {key: record for key, record in conn.execute(
        select(policy_keys.c.key, policy_keys.c.record_id).where(policy_keys.c.key.startswith("policy-cloud:")))}
    separate = set(conn.scalars(select(attachments.c.record_id).where(
        attachments.c.kind == "policies", attachments.c.role != "policy_reprint")))
    pairs = defaultdict(list)
    for record, row in candidates.items():
        url = row["source_url"] or ""
        if record in separate or not url.startswith(CLOUD_POLICY_PREFIX):
            continue
        owner = owners.get("policy-cloud:" + unquote(url.removeprefix(CLOUD_POLICY_PREFIX)))
        original = candidates.get(owner)
        if (original is not None and not (original["source_url"] or "").startswith(CLOUD_POLICY_PREFIX)
                and row["evidence_date"] == original["evidence_date"]
                and row["values"].get("政策名称") == original["values"].get("政策名称")):
            pairs[owner].append(record)
    return pairs


def export_records(conn, kind, review, *, filters=(), as_of=None, db=None, for_archive=False):
    table = records[kind]
    query = (select(table.c.id, table.c.record_code, table.c.source_url, table.c["values"])
             .where(*record_filters(table, "", review), *filters).order_by(table.c.id))
    if kind == "faculty":
        query = query.outerjoin(org, org.c.id == table.c.org_unit_id).add_columns(org.c.name.label("linked_unit"))
    if kind == "policies":
        query = query.add_columns(table.c.locked_fields, table.c.source_id, table.c.review_status, table.c.evidence_date)
        if not for_archive:
            query = store.policy_archive_status(query)
            as_of = as_of or store.local_date()
    rows = conn.execute(query).mappings()
    if kind != "policies":
        yield from rows
        return
    visible = []
    for row in rows:
        if not set(row["locked_fields"] or ()) & {"政策名称", "政策摘要"}:
            values = row["values"]
            title, summary = values.get("政策名称") or "", values.get("政策摘要") or ""
            if (row["source_id"] == "shanghai_policies" and not row["locked_fields"]
                    and not values.get("申报截止时间") and not values.get("申报开始时间")
                    and is_base_designation(title, summary + "\n" + (values.get("政策附件") or ""))):
                continue
            if (row["source_id"] == "shanghai_policies" and "政策类型" not in (row["locked_fields"] or ())
                    and values.get("政策类型") == LEARNING_ACTIVITY and not values.get("申报截止时间")
                    and is_learning_recap(title + "\n" + summary)):
                continue
            if wechat_article_url(row["source_url"]) and wechat_non_policy(title, summary.splitlines()):
                continue
        visible.append(row)
    pairs = verified_reprints(conn, visible)
    grouped = {record for copies in pairs.values() for record in copies}
    for row in visible:
        if row["id"] in grouped:
            continue
        if for_archive and row["id"] in pairs:
            row = dict(row, reprint_ids=pairs[row["id"]])
        if verified := store.verified_policy_files(db, row):
            row = dict(row, verified_policy_files=verified,
                       covered_policy_files=store.covered_policy_files(db, conn, row, verified))
        yield row if for_archive else record_view(kind, row, as_of=as_of, db=db, conn=conn)


def column_names(kind, *, include_calculated=False):
    spec = SPECS[kind]
    if kind == "services":
        return spec.fields[:-2] + spec.sections[0][1] + spec.fields[-2:]
    if kind == "faculty":
        return spec.fields + (FACULTY_UNIT_COLUMN,)
    if kind == "policies" and include_calculated:
        return spec.fields + POLICY_CALCULATED
    return spec.fields + tuple(field for _, columns in spec.sections for field in columns)


def horizontal_rows(kind, values):
    if kind == "services":
        for item in values.get("章节") or [{}]:
            yield values | item
    elif kind == "companies":
        details = [item for name, _ in SPECS[kind].sections for item in values.get(name, [])]
        for item in details or [{}]:
            yield values | item
    else:
        yield values


def data_row_height(values, widths):
    max_lines = 1
    for i, value in enumerate(values, 1):
        if not isinstance(value, str):
            continue
        width = widths[i] - 2
        lines = 0
        for line in value.split("\n"):
            length = len(line) + len(WIDE_CHARACTERS.findall(line))
            lines += max(1, (length + width - 1) // width)
            if lines >= 4:
                return MAX_DATA_ROW_HEIGHT
        max_lines = max(max_lines, lines)
    return 18 + (max_lines - 1) * 16


def write_row(sheet, target, values, *, header=False, widths=None, links=None, numbered_column=None):
    cells = []
    height = 24 if header else data_row_height(values, widths)
    if numbered_column and isinstance(names := values[numbered_column - 1], str) and "\n" in names:
        width = widths[numbered_column] - 2
        lines = sum(max(1, (len(v) + len(WIDE_CHARACTERS.findall(v)) + width - 1) // width) for v in names.splitlines())
        height = max(height, min(409, 18 + (lines - 1) * 16))
    sheet.row_dimensions[target].height = height
    for i, value in enumerate(values, 1):
        if isinstance(value, str):
            value = ILLEGAL_CHARACTERS_RE.sub("", value)
        cell = WriteOnlyCell(sheet, value) if sheet.parent.write_only else sheet.cell(target, i, value)
        cells.append(cell)
        if links and links.get(i) and value:
            cell.hyperlink = links[i]
            cell.style = "Hyperlink"
        if header and value == APPLICATION_STATUS:
            cell.comment = Comment("按导出当天的上海日期计算。截止当天仍计入申报期，具体时刻以原文为准。"
                                   "部分赛事无具体日期时，参考官网明确的报名结束状态。", "知识库工作台")
        if isinstance(value, str):
            cell.data_type = "s"
        if header:
            cell.font = Font(bold=True, color="FFFFFF")
            cell.fill = PatternFill("solid", fgColor="243D63")
        else:
            cell.alignment = Alignment(vertical="top", wrap_text=True)
    if sheet.parent.write_only:
        sheet.append(cells)
        del sheet.row_dimensions[target]


def export_cell(value, strict, affected, key):
    if not isinstance(value, str):
        return value
    value = ILLEGAL_CHARACTERS_RE.sub("", value)
    encoded = value.encode("utf-16-le", errors="replace")
    if len(encoded) <= 32767 * 2:
        return value
    if strict:
        raise ValueError("一条文本超过 Excel 单元格的 32,767 字符上限，请关闭严格模式或导出 JSONL")
    affected.add(key)
    return encoded[:65400].decode("utf-16-le", errors="ignore") + TRUNCATION_NOTE


def policy_file_index(workbook, manifest):
    sheet = workbook.create_sheet(POLICY_FILES)
    widths = dict(enumerate((16, 46, 38, 16, 16, 22, 22, 38, 46), 1))
    sheet.freeze_panes = "C2"
    for column, width in widths.items():
        sheet.column_dimensions[get_column_letter(column)].width = width
    target = 1
    write_row(sheet, 1, POLICY_FILE_COLUMNS, header=True)
    index = {}
    for target, item in enumerate((item for item in manifest if item["库"] == POLICY), 2):
        index.setdefault(item["编号"], target)
        url = item["来源"] or ""
        has_url = url.startswith(("https://", "http://"))
        source_label = "查看转载入口" if item["种类"] in {"policy_reprint", "contest_reprint"} else "查看原始入口"
        write_row(sheet, target, (item["编号"], item["标题"], item["文件名"],
                  POLICY_FILE_ROLES.get(item["种类"], item["种类"]), POLICY_FILE_STATUSES.get(item["状态"], item["状态"]),
                  "打开包内文件" if item["包内"] else None, source_label if has_url else None, item["原因"], item["包内"]),
                  widths=widths, links={6: item["包内"], 7: url if has_url else ""})
    sheet.auto_filter.ref = f"A1:I{target}"
    return index


def excel_filename(kind, stamp=None):
    return f"{EXCEL_NAMES[kind]}_{stamp or local_date().replace('-', '')}.xlsx"


def save_excel(conn, review, target, strict=False, *, kinds_filter=None, template=False, filters=(),
               policy_manifest=None, as_of=None, db=None, file_evidence=None):
    workbook = Workbook(write_only=not template)
    try:
        return _save_excel(workbook, conn, review, target, strict, kinds_filter, template, filters, policy_manifest,
                           as_of, db, file_evidence)
    except BaseException:
        if workbook.write_only:
            for sheet in workbook:
                if sheet._writer is not None:
                    if not sheet.closed:
                        sheet.close()
                    if Path(sheet._writer.out).exists():
                        sheet._writer.cleanup()
        raise


def _save_excel(workbook, conn, review, target, strict, kinds_filter, template, filters, policy_manifest, as_of, db, file_evidence):
    if template:
        workbook.remove(workbook.active)
    affected = set()
    original_index = policy_file_index(workbook, policy_manifest) if policy_manifest is not None else {}
    unavailable = defaultdict(set)
    calendar_files = {}
    for item in policy_manifest or ():
        if (item["库"] == POLICY and item["包内"] and item["文件名"].endswith("-企业服务月历.html")
                and not is_calendar_policy_link(item["来源"] or "")):
            calendar_files[item["编号"], item["文件名"]] = item["包内"]
        if item["库"] == POLICY and item["状态"] == "failed":
            unavailable[item["编号"]].add((item["来源"], item["sha256"]))
    for kind, sheet_name in EXCEL_SHEETS.items():
        if kinds_filter is not None and kind not in kinds_filter:
            continue
        sheet = workbook.create_sheet(sheet_name)
        sheet.freeze_panes = "B2"
        fields = column_names(kind, include_calculated=not template)
        paired = kind == "policies" and policy_manifest is not None
        if paired:
            fields += ("记录编号", "原件与附件")
        widths = {i: 46 if field in WIDE_FIELDS else max(16, len(field) * 2 + 3)
                  for i, field in enumerate(fields, 1)}
        if kind == "policies" and not template:
            for field in ("来源", "政策附件"):
                widths[fields.index(field) + 1] = 36
        for i, width in widths.items():
            sheet.column_dimensions[get_column_letter(i)].width = width
        row_index = 1
        write_row(sheet, row_index, fields, header=True)
        if template:
            spec = SPECS[kind]
            for index, field in enumerate(fields, 1):
                hints = [HINTS.get(field)]
                if field == spec.title:
                    hints.append("每条记录必填。")
                if field == spec.code:
                    hints.append(f"已有记录用编号匹配。新记录可留空自动分配，如 {spec.prefix}001，也可填外部编号。")
                if field in CHOICES:
                    hints.append("可选值：" + "、".join(CHOICES[field]))
                if field in DATES and field not in HINTS:
                    hints.append("填写日期，格式 YYYY-MM-DD。")
                if field in INTEGERS:
                    hints.append("填写整数。")
                if field in AMOUNTS:
                    hints.append("填写数字。")
                if field == spec.title and kind in SCHOOL_KINDS:
                    hints.append("可在表头右侧增加「院系」辅助列。")
                if field == "备注" and kind == "faculty":
                    hints.append("可记录内部联络手机号。")
                if field == FACULTY_UNIT_COLUMN:
                    hints.append("填写工作台院系名称。留空保留已有的关联院系。")
                if hint := "\n".join(filter(None, hints)):
                    sheet.cell(row_index, index).comment = Comment(hint, "知识库工作台")
        policy_files = policy_excel_files(conn) if kind == "policies" and not template else {}
        if kind == "policies" and not template and file_evidence is None:
            file_evidence = policy_file_evidence(conn)
        numbered_column = fields.index("政策附件") + 1 if kind == "policies" and not template else None
        row_index += 1
        if template:
            write_row(sheet, row_index, [None] * len(fields), widths=widths)
        else:
            for row in export_records(conn, kind, review, filters=filters, as_of=as_of, db=db):
                for entry in horizontal_rows(kind, row["values"]):
                    if kind == "faculty":
                        entry = entry | {FACULTY_UNIT_COLUMN: row["linked_unit"]}
                    if kind == "patents":
                        entry = entry | {field: str(entry[field]) for field in PATENT_NUMBER_FIELDS
                                         if entry.get(field) is not None}
                    if kind == "policies":
                        code = row["record_code"] or f'{row["id"]:04d}'
                        files = policy_files.get(row["id"], ())
                        verified = row.get("verified_policy_files")
                        if not paired:
                            # The ZIP already checked every file. For standalone Excel, recheck pinned files only.
                            _, pins = policy_file_pins(files, verified, policy_mirrors(db))
                            for file in files:
                                if (expected := pins.get(file["id"])) and not archive_matches(
                                        original_path(db, file["relative_path"]), file["sha256"], expected):
                                    unavailable[code].add((file["source_url"], file["sha256"] or ""))
                        entry = policy_excel_values(entry, row["source_url"], files,
                                                    file_evidence, unavailable=unavailable.get(code, ()), code=code,
                                                    covered=row.get("covered_policy_files", ()), verified=verified)
                    values = [export_cell(entry.get(field), strict, affected, (kind, row["id"])) for field in fields]
                    url = row["source_url"] or ""
                    links = {}
                    if kind == "policies" and url.startswith(("https://", "http://")):
                        links[fields.index("来源") + 1] = calendar_files.get((code, entry.get("来源")), url)
                    if paired:
                        values[-2:] = [code, "查看原件与附件"]
                        links[len(fields)] = Hyperlink(ref=f"{get_column_letter(len(fields))}{row_index}",
                                                       location=f"'{POLICY_FILES}'!A{original_index[code]}")
                    write_row(sheet, row_index, values, widths=widths, links=links, numbered_column=numbered_column)
                    row_index += 1
        sheet.auto_filter.ref = sheet.dimensions if template else f"A1:{get_column_letter(len(fields))}{row_index-1}"
    if policy_manifest is not None:
        workbook.move_sheet(POLICY_FILES, offset=len(workbook.sheetnames) - 1)
    workbook.save(target)
    return len(affected)

def excel_file(db, review, *, strict=False, with_count=False, school=False, kind=None,
               query="", unit_scope="all", profile_state="all", core_problem_state="all", unit_id=None,
               year_from=None, year_to=None, link_review="all"):
    target = BytesIO()
    kinds = SCHOOL_KINDS if kind == "research" or school and kind is None else None
    if kind not in (None, "all", "research"):
        if kind not in SPECS:
            raise ValueError("无法识别 Excel 导出类别")
        kinds = (kind,)
    filters = []
    if (query or unit_scope != "all" or profile_state != "all" or core_problem_state != "all"
            or year_from is not None or year_to is not None or link_review != "all"):
        if kind not in SPECS:
            raise ValueError("搜索和筛选须指定单独导出的类别")
        filters = record_filters(records[kind], query, None, unit_scope=unit_scope, profile_state=profile_state,
                                 core_problem_state=core_problem_state, year_from=year_from, year_to=year_to,
                                 link_review=link_review)
    with db.engine.connect() as conn:
        conn.exec_driver_sql("BEGIN")
        if unit_id is not None:
            match, _ = unit_record_filter(conn, kind, unit_id)
            filters.append(match)
        count = save_excel(conn, review, target, strict, kinds_filter=kinds, filters=filters, db=db)
    content = target.getvalue()
    return (content, count) if with_count else content


def iter_json(conn, kinds, review, *, as_of=None, db=None):
    for kind in kinds:
        spec = SPECS[kind]
        for result in export_records(conn, kind, review, as_of=as_of, db=db):
            values = result["values"]
            fields = spec.fields + POLICY_CALCULATED if kind == "policies" else spec.fields
            row = {field: values.get(field) for field in fields}
            for name, fields in spec.sections:
                row[name] = [{field: item.get(field) for field in fields} for item in values.get(name, [])]
            if len(kinds) > 1:
                row = {"类别": spec.label, "字段": row}
            yield json.dumps(row, ensure_ascii=False) + "\n"


def json_lines(db, kinds, review):
    with db.engine.connect() as conn:
        conn.exec_driver_sql("BEGIN")
        yield from iter_json(conn, kinds, review, db=db)


def jsonl_download(db, kinds, review):
    # Finish the consistent snapshot before a slow HTTP client can pin the WAL.
    with SpooledTemporaryFile(max_size=1024 * 1024) as stream:
        for line in json_lines(db, kinds, review):
            stream.write(line.encode("utf-8"))
        stream.seek(0)
        yield from iter(lambda: stream.read(1024 * 1024), b"")


@cache
def private_export_folder():
    return TemporaryDirectory(prefix="jianxi-export-", ignore_cleanup_errors=True)


def export_folder():
    folder = Path(gettempdir()) / "jianxi-export"
    try:
        folder.mkdir(exist_ok=True, mode=0o700)
    except PermissionError:
        return Path(private_export_folder().name)
    if folder.is_symlink() or folder.resolve() != folder.absolute():
        raise ValueError("导出目录不能是链接")
    return folder


def open_export(suffix):
    # Windows 上目录 ACL 拒绝写入时，NamedTemporaryFile 会把权限错误当成重名反复重试。
    name = f"export-{uuid4().hex}{suffix}"
    try:
        return (export_folder() / name).open("xb")
    except PermissionError:
        try:
            return (Path(private_export_folder().name) / name).open("xb")
        except PermissionError as exc:
            raise ValueError("无法写入导出文件，请检查系统临时目录的写入权限") from exc


class PreparedExports:
    def __init__(self):
        self.lock = Lock()
        self.files = {}
        self.pending = 0
        self.max_bytes = 2 * 1024**3
        for path in export_folder().glob("export-*"):
            try:
                if path.suffix in (".zip", ".jsonl") and not path.is_symlink() and path.stat().st_mtime < time() - 86400:
                    path.unlink(missing_ok=True)
            except OSError:
                continue

    def expire(self):
        with self.lock:
            self._expire(monotonic())

    @contextmanager
    def reserve(self):
        with self.lock:
            self._expire(monotonic())
            if len(self.files) + self.pending >= 16 or self.used_bytes() >= self.max_bytes:
                raise Conflict("待下载文件过多，请稍后重试")
            self.pending += 1
        try:
            yield
        finally:
            with self.lock:
                self.pending -= 1

    def used_bytes(self):
        return sum(item[1].stat().st_size for item in self.files.values() if item[1].exists())

    def _expire(self, now):
        for token, (expires, path, *_) in list(self.files.items()):
            if expires <= now:
                try:
                    path.unlink(missing_ok=True)
                except PermissionError:
                    continue
                del self.files[token]

    def register(self, path, name, media_type, truncated=0):
        try:
            with self.lock:
                now = monotonic()
                self._expire(now)
                if len(self.files) >= 16 or self.used_bytes() + path.stat().st_size > self.max_bytes:
                    raise Conflict("待下载文件过多，请稍后重试")
                token = uuid4().hex
                self.files[token] = (now + 300, path, name, media_type, truncated)
        except BaseException:
            path.unlink(missing_ok=True)
            raise
        return {"url": f"/api/export/download/{token}", "filename": name, "truncated": truncated}

    def take(self, token):
        with self.lock:
            self._expire(monotonic())
            item = self.files.pop(token, None)
        if item is None:
            raise NotFound("下载文件已领取或过期，请重新生成")
        return item[1:]

    def close(self):
        with self.lock:
            self._expire(float("inf"))


def jsonl_file(db, kinds, review):
    with open_export(".jsonl") as stream:
        path = Path(stream.name)
        try:
            for line in json_lines(db, kinds, review):
                stream.write(line.encode("utf-8"))
        except BaseException:
            stream.close()
            path.unlink(missing_ok=True)
            raise
    return path


def bundle_file(db, review, strict=False, *, school=False, include_originals=True, stamp=None, scope="all", as_of=None):
    as_of = as_of or store.local_date()
    scope = "school" if school else scope
    with open_export(".zip") as temporary:
        output = Path(temporary.name)
    try:
        lease = attachment_read_lease(db) if include_originals else nullcontext()
        with lease, TemporaryDirectory() as folder, db.engine.connect() as conn:
            conn.exec_driver_sql("BEGIN")
            workbook = Path(folder) / "knowledge.xlsx"
            school = scope == "school"
            policies = scope == "policies"
            kinds = ("policies",) if policies else SCHOOL_KINDS if school else tuple(SPECS)
            stamp = stamp or as_of.replace("-", "")
            truncated = 0
            workbooks = ("policies",) if policies else ("research",) if school else BUNDLE_WORKBOOKS
            with ZipFile(output, "w", compression=ZIP_DEFLATED, compresslevel=1) as archive:
                evidence = policy_file_evidence(conn) if "policies" in kinds else None
                manifest = (archive_originals(db, conn, archive, review, kinds=kinds, evidence=evidence)
                            if include_originals else None)
                for kind in workbooks:
                    selected = SCHOOL_KINDS if kind == "research" else (kind,)
                    truncated += save_excel(conn, review, workbook, strict, kinds_filter=selected, as_of=as_of, db=db,
                                            policy_manifest=manifest if kind == "policies" and manifest else None,
                                            file_evidence=evidence)
                    archive.write(workbook, "华东师大扶持政策.xlsx" if policies else excel_filename(kind, stamp),
                                  compress_type=ZIP_STORED)
                if include_originals:
                    if school:
                        archive.writestr("院系与采集覆盖.csv", school_coverage_csv(conn, review))
                        archive.writestr("论文院系关联.csv", school_paper_links_csv(conn, review))
                    write_manifest(archive, manifest, review, truncated, scope=scope)
                if truncated:
                    with archive.open("完整记录.jsonl", "w") as full_records:
                        for line in iter_json(conn, kinds, review, as_of=as_of, db=db):
                            full_records.write(line.encode("utf-8"))
        return output, truncated
    except BaseException:
        output.unlink(missing_ok=True)
        raise


def write_manifest(archive, manifest, review, truncated, *, scope):
    headers = {"库": "知识库", "编号": "记录编号", "标题": "记录标题", "种类": "原件类型",
               "状态": "取得状态", "包内": "包内相对路径", "来源": "原始URL", "原因": "失败原因",
               "sha256": "SHA256", "类型": "MIME", "字节": "字节数", "文件名": "文件名"}
    buffer = BytesIO()
    with TextIOWrapper(buffer, encoding="utf-8-sig", newline="") as csv_stream:
        writer = csv.writer(csv_stream)
        writer.writerow(headers.values())
        for item in manifest:
            writer.writerow([csv_value(item[key]) for key in headers])
        csv_stream.flush()
        archive.writestr("manifest.csv", buffer.getvalue())
    totals = dict(Counter(item["状态"] for item in manifest))
    archive.writestr("manifest.json", json.dumps({
        "范围": scope, "审核条件": review or "all", "截断记录数": truncated,
        "取得状态汇总": totals, "包内归档文件数": len({item["包内"] for item in manifest if item["包内"]}),
        "原件": manifest,
    }, ensure_ascii=False, indent=2))


def csv_value(value):
    if isinstance(value, str) and value.lstrip().startswith(("=", "+", "-", "@")):
        return "'" + value
    return value


def archive_component(value):
    # Some Windows ZIP readers cannot list supplementary Unicode characters.
    portable = ZIP_SUPPLEMENTARY_CHAR.sub(lambda match: f"~{ord(match[0]):X}~", str(value))
    return clean_filename(portable)


def policy_archive_path(code, file_id, display_name, source_name, used):
    folder = code if re.fullmatch(r"[0-9]{1,20}", code) else f"file-{file_id}"
    prefix = f"attachments/policy/{folder}/"
    # Excel treats a literal # as a document fragment in a local hyperlink.
    name = archive_component(re.sub(r"(?i)(?:%0[ad])+", "", display_name or source_name)).replace("#", "＃")
    extension = Path(name).suffix
    stem = name.removesuffix(extension)
    if not extension:
        extension = Path(source_name).suffix
    number = 1
    while True:
        tail = (f" ({number})" if number > 1 else "") + extension
        budget = ZIP_MAX_PATH_BYTES - len((prefix + tail).encode("utf-8"))
        short = stem.encode("utf-8")[:budget].decode("utf-8", "ignore").rstrip(" .")
        path = prefix + short + tail
        if path.casefold() not in used:
            used.add(path.casefold())
            return path
        number += 1


def archive_path(group, code, title, file_id, source_name):
    label = archive_component(f"{code}_{title}")
    filename = archive_component(source_name)
    prefix = f"attachments/{group}/{label}/{file_id:04d}_"
    if len((prefix + filename).encode("utf-8")) <= ZIP_MAX_PATH_BYTES:
        return prefix + filename

    # Keep the record number in the path. The manifest carries the full title.
    label = archive_component(code).encode("utf-8")[:64].decode("utf-8", "ignore").rstrip(" .")
    prefix = f"attachments/{group}/{label}/{file_id:04d}_"
    budget = ZIP_MAX_PATH_BYTES - len(prefix.encode("utf-8"))
    if len(filename.encode("utf-8")) > budget:
        extension = Path(filename).suffix
        stem = filename.removesuffix(extension)
        stem_budget = budget - len(extension.encode("utf-8"))
        stem = stem.encode("utf-8")[:stem_budget].decode("utf-8", "ignore").rstrip(" .")
        filename = stem + extension
    return prefix + filename


def archive_originals(db, conn, archive, review, *, kinds, evidence):
    manifest = []
    mirrors = policy_mirrors(db)
    qr_files = defaultdict(set)
    for mirror in mirrors.values():
        if page := mirror.get("qr_page"):
            qr_files[page].add(mirror["url"])
    for kind in kinds:
        spec = SPECS[kind]
        table = records[kind]
        relevant = select(attachments).join(table, attachments.c.record_id == table.c.id).where(attachments.c.kind == kind)
        if review:
            relevant = relevant.where(table.c.review_status == review)
        by_record = defaultdict(list)
        for file in conn.execute(relevant.order_by(attachments.c.id)).mappings():
            if kind == "policies" and (file["role"] in {"page_image", "policy_ocr"} or policy_image(file)):
                continue
            by_record[file["record_id"]].append(file)
        group = f"{spec.sheet}_{spec.label}" if spec.sheet == RESEARCH else spec.sheet
        for row in export_records(conn, kind, review, for_archive=True, db=db):
            title = row["values"].get(spec.title) or ""
            code = row["record_code"] or f'{row["id"]:04d}'
            source = policy_source_url(row, db=db, conn=conn) if kind == "policies" else row["source_url"]
            base = {"库": group, "编号": code, "标题": title, "种类": "", "状态": "no_attachment",
                    "包内": "", "来源": source, "原因": "", "sha256": "", "类型": "", "字节": "", "文件名": ""}
            files = by_record.get(row["id"], ())
            if covered := row.get("covered_policy_files"):
                files = [file for file in files if file["id"] not in covered]
            for copy_id in row.get("reprint_ids", ()):
                files = [*files, *by_record.get(copy_id, ())]
            verified = row.get("verified_policy_files")
            official = policy_originals(row["source_url"], files, evidence, verified) if kind == "policies" else {}
            paths = {}
            reprints = [file for file in files if file["role"] in {"policy_reprint", "contest_reprint"}]
            copy_roles = {file["source_url"]: file["role"] for file in reprints}
            hints = {file["source_url"] for file in files if file["role"] == "attachment_hint"}
            delivery = policy_delivery_paths(code, row["source_url"], files, evidence, official) if kind == "policies" else {}
            packed = set()
            invalid_files = {}
            fallback_landing = None
            expected_by_url, pins = policy_file_pins(files, verified, mirrors) if kind == "policies" else ({}, {})
            verified_files = set()
            for file in files:
                if file["fetch_status"] not in {"downloaded", "manual"}:
                    continue
                path = original_path(db, file["relative_path"])
                if not path:
                    continue
                if kind == "policies":
                    expected = pins.get(file["id"])
                    if not archive_matches(path, file["sha256"], expected):
                        invalid_files[file["id"]] = ("本地附件与已核对的 SHA-256 不一致" if file["sha256"]
                                                     else "本地附件缺少 SHA-256，需重新归档")
                        continue
                    if expected:
                        verified_files.add(file["source_url"])
                paths[file["id"]] = path
            archived_copies = {file["source_url"] for file in reprints if paths.get(file["id"])}
            archived_pages = {file["source_url"] for file in files if file["source_url"] in hints and file["role"] == "page_html"
                              and file["fetch_status"] == "downloaded" and paths.get(file["id"])}
            if expected_by_url:
                if expected_by_url.keys() <= verified_files:
                    files = [f for f in files if f["role"] != "attachment_hint"]
                elif verified.get("landing") not in hints - archived_pages:
                    fallback_landing = verified.get("landing")
            for file in files:
                item = base.copy()
                role = file["role"]
                if role == "attachment_hint" and file["source_url"] in archived_pages:
                    continue
                if kind == "policies" and role == "page_html":
                    if file["source_url"] in archived_copies:
                        continue
                    if file["source_url"] in copy_roles:
                        role = copy_roles[file["source_url"]]
                    elif file["source_url"].startswith(CLOUD_POLICY_PREFIX):
                        role = "policy_reprint"
                display_name = file["filename"]
                if kind == "policies" and role in {"policy_attachment", "manual_upload"}:
                    if role == "policy_attachment" and file["source_url"] in official:
                        role, display_name = "policy_original", official[file["source_url"]]
                    elif display_name:
                        display_name = policy_attachment_name(display_name, row["source_url"], file["source_url"], evidence)
                file_url = source if role == "policy_reprint" and file["source_url"] == row["source_url"] else file["source_url"]
                item.update({"种类": role, "状态": file["fetch_status"], "来源": file_url,
                             "原因": file["error_message"] or "", "sha256": file["sha256"] or "",
                             "类型": file["mime_type"] or "", "字节": file["size_bytes"] or "", "文件名": display_name})
                if role == "attachment_hint" and not item["原因"]:
                    item["原因"] = "附件由原发布页提供，请打开原始入口查看。"
                if file["fetch_status"] in {"downloaded", "manual"}:
                    path = paths.get(file["id"])
                    if reason := invalid_files.get(file["id"]):
                        item.update({"状态": "failed", "原因": reason})
                    elif path:
                        arc = delivery[file["id"]] if kind == "policies" else archive_path(
                            group, code, title, file["id"], file["filename"])
                        if arc not in packed:
                            try:
                                method = ZIP_STORED if Path(arc).suffix.lower() in COMPRESSED_SUFFIXES else ZIP_DEFLATED
                                archive.write(path, arc, compress_type=method)
                            except FileNotFoundError:
                                item.update({"状态": "failed", "原因": "本地原件文件缺失"})
                                manifest.append(item)
                                continue
                            packed.add(arc)
                        if kind == "policies":
                            item["文件名"] = Path(arc).name
                        item["包内"] = arc
                    else:
                        item.update({"状态": "failed", "原因": "本地原件文件缺失"})
                manifest.append(item)
            if fallback_landing:
                manifest.append(base | {"种类": "attachment_hint", "状态": "link_only", "文件名": "见附件发布页",
                                        "来源": fallback_landing, "原因": "已核对的附件尚未全部取得，请查看发布入口。"})
            elif kind == "policies" and re.search(r"（(?:小程序|二维码)）", row["values"].get("政策附件") or ""):
                expected_qr = qr_files.get(row["source_url"])
                if expected_qr and expected_qr <= verified_files and "（小程序）" not in row["values"]["政策附件"]:
                    continue
                manifest.append(base | {"种类": "attachment_hint", "状态": "link_only", "文件名": "见政策附件栏",
                                        "原因": "原文通过小程序或二维码提供附件，请查看原始入口。"})
            elif not files:
                manifest.append(base)
    return manifest


def school_paper_links(review):
    papers = records["papers"]
    assigned = select(papers.c.id.label("paper_id"), papers.c.org_unit_id.label("unit_id")).where(papers.c.org_unit_id.is_not(None))
    linked = select(papers.c.id.label("paper_id"), paper_org.c.unit_id).join(paper_org, paper_org.c.paper_id == papers.c.id)
    if review:
        assigned = assigned.where(papers.c.review_status == review)
        linked = linked.where(papers.c.review_status == review)
    return assigned.union(linked).subquery()


def school_coverage_csv(conn, review):
    nodes = [dict(row) for row in conn.execute(select(org).where(org.c.archived.is_(False)).order_by(org.c.id)).mappings()]
    by_id = {row["id"]: row for row in nodes}
    direct_counts = {}
    for kind in ("faculty", "patents", "projects"):
        table = records[kind]
        counts = select(table.c.org_unit_id, func.count()).group_by(table.c.org_unit_id)
        if review:
            counts = counts.where(table.c.review_status == review)
        direct_counts[kind] = dict(conn.execute(counts).all())
    all_links = school_paper_links(review)
    faculty_counts, patent_counts, project_counts = (direct_counts[kind] for kind in ("faculty", "patents", "projects"))
    paper_counts = dict(conn.execute(select(all_links.c.unit_id, func.count()).group_by(all_links.c.unit_id)).all())
    state = conn.scalar(select(sources.c.cursor_json).where(sources.c.id == "ecnu_faculty")) or {}
    last_seen = state.get("faculty_units", {})
    output = BytesIO()
    with TextIOWrapper(output, encoding="utf-8-sig", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow(("院系ID", "上级院系ID", "院系路径", "类型", "官网", "教师目录", "自身启用",
                         "本节点师资条数", "本节点论文条数", "本节点专利条数", "本节点学院项目条数",
                         "最近尝试采集时间（UTC）"))
        for node in nodes:
            path, seen = [], set()
            parent = node
            while parent and parent["id"] not in seen:
                path.append(parent["name"])
                seen.add(parent["id"])
                parent = by_id.get(parent["parent_id"])
            uid = node["id"]
            writer.writerow([csv_value(value) for value in (uid, node["parent_id"], " / ".join(reversed(path)), node["type"],
                              node["website_url"], node["faculty_url"], "是" if node["enabled"] else "否",
                              faculty_counts.get(uid, 0), paper_counts.get(uid, 0), patent_counts.get(uid, 0),
                              project_counts.get(uid, 0), last_seen.get(str(uid), ""))])
        stream.flush()
        return output.getvalue()


def school_paper_links_csv(conn, review):
    papers = records["papers"]
    links = school_paper_links(review)
    active_links = (select(links.c.paper_id, org.c.id.label("unit_id"), org.c.name)
                    .join(org, (org.c.id == links.c.unit_id) & org.c.archived.is_(False)).subquery())
    statement = (select(papers.c.record_code, papers.c["values"], papers.c.source_url,
                        papers.c.locked_fields, active_links.c.unit_id, active_links.c.name, paper_org.c.basis)
                 .select_from(papers.outerjoin(active_links, papers.c.id == active_links.c.paper_id)
                              .outerjoin(paper_org, (paper_org.c.paper_id == papers.c.id)
                                         & (paper_org.c.unit_id == active_links.c.unit_id)))
                 .order_by(papers.c.id, active_links.c.unit_id))
    if review:
        statement = statement.where(papers.c.review_status == review)
    output = BytesIO()
    with TextIOWrapper(output, encoding="utf-8-sig", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow(("成果编号", "论文标题", "院系ID", "院系", "归属依据", "来源URL"))
        for code, values, url, locked, unit_id, name, basis in conn.execute(statement):
            status = {"source": "署名单位匹配", "inferred": "师资关联推断", "manual": "人工确定"}.get(basis, "归属依据待核")
            if unit_id is None:
                status = "待补充"
            elif "@org_unit_id" in locked and basis is None:
                status = "人工确定"
            writer.writerow([csv_value(value) for value in (code, values.get("论文标题"), unit_id, name, status, url)])
        stream.flush()
        return output.getvalue()
