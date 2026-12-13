import csv
import json
import re
from collections import Counter, defaultdict
from contextlib import contextmanager, nullcontext
from io import BytesIO, TextIOWrapper
from pathlib import Path
from tempfile import NamedTemporaryFile, SpooledTemporaryFile, TemporaryDirectory, gettempdir
from threading import Lock
from time import monotonic, time
from uuid import uuid4
from zipfile import ZIP_DEFLATED, ZipFile

from openpyxl import Workbook
from openpyxl.cell import WriteOnlyCell
from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
from openpyxl.comments import Comment
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter
from sqlalchemy import func, select

from .attachments import attachment_read_lease, clean_filename, original_path
from .db import attachments, org, paper_org, records, sources
from .errors import NotFound
from .schema import (AMOUNTS, CHOICES, COMPANY, DATES, HINTS, INTEGERS, LONG_FIELDS, PATENT_NUMBER_FIELDS,
                     POLICY, RESEARCH, SERVICE, SPECS)
from .store import UNIT_RECORD_KINDS, Conflict, local_date, record_filters, unit_record_filter

GROUPS = {SERVICE: ("services",), POLICY: ("policies",), COMPANY: ("companies",),
          RESEARCH: UNIT_RECORD_KINDS}
SCHOOL_KINDS = GROUPS[RESEARCH]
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


def export_records(conn, kind, review, *, filters=()):
    table = records[kind]
    query = (select(table.c.id, table.c.record_code, table.c.source_url, table.c["values"])
             .where(*record_filters(table, "", review), *filters).order_by(table.c.id))
    if kind == "faculty":
        query = query.outerjoin(org, org.c.id == table.c.org_unit_id).add_columns(org.c.name.label("linked_unit"))
    yield from conn.execute(query).mappings()


def column_names(kind):
    spec = SPECS[kind]
    if kind == "services":
        return spec.fields[:-2] + spec.sections[0][1] + spec.fields[-2:]
    if kind == "faculty":
        return spec.fields + (FACULTY_UNIT_COLUMN,)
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


def write_row(sheet, target, values, *, header=False, widths=None, hyperlink=None):
    cells = []
    sheet.row_dimensions[target].height = 24 if header else data_row_height(values, widths)
    for i, value in enumerate(values, 1):
        if isinstance(value, str):
            value = ILLEGAL_CHARACTERS_RE.sub("", value)
        cell = WriteOnlyCell(sheet, value) if sheet.parent.write_only else sheet.cell(target, i, value)
        cells.append(cell)
        if hyperlink and hyperlink[0] == i and value:
            cell.hyperlink = hyperlink[1]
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


def excel_filename(kind, stamp=None):
    return f"{EXCEL_NAMES[kind]}_{stamp or local_date().replace('-', '')}.xlsx"


def save_excel(conn, review, target, strict=False, *, kinds_filter=None, template=False, filters=()):
    workbook = Workbook(write_only=not template)
    try:
        return _save_excel(workbook, conn, review, target, strict, kinds_filter, template, filters)
    except BaseException:
        if workbook.write_only:
            for sheet in workbook:
                if sheet._writer is not None:
                    if not sheet.closed:
                        sheet.close()
                    if Path(sheet._writer.out).exists():
                        sheet._writer.cleanup()
        raise


def _save_excel(workbook, conn, review, target, strict, kinds_filter, template, filters):
    if template:
        workbook.remove(workbook.active)
    affected = set()
    for kind, sheet_name in EXCEL_SHEETS.items():
        if kinds_filter is not None and kind not in kinds_filter:
            continue
        sheet = workbook.create_sheet(sheet_name)
        sheet.freeze_panes = "B2"
        fields = column_names(kind)
        widths = {i: 46 if field in WIDE_FIELDS else max(16, len(field) * 2 + 3)
                  for i, field in enumerate(fields, 1)}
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
        row_index += 1
        if template:
            write_row(sheet, row_index, [None] * len(fields), widths=widths)
        else:
            for row in export_records(conn, kind, review, filters=filters):
                for entry in horizontal_rows(kind, row["values"]):
                    if kind == "faculty":
                        entry = entry | {FACULTY_UNIT_COLUMN: row["linked_unit"]}
                    if kind == "patents":
                        entry = entry | {field: str(entry[field]) for field in PATENT_NUMBER_FIELDS
                                         if entry.get(field) is not None}
                    values = [export_cell(entry.get(field), strict, affected, (kind, row["id"])) for field in fields]
                    url = row["source_url"] or ""
                    hyperlink = ((fields.index("来源") + 1, url) if kind == "policies"
                                 and url.startswith(("https://", "http://")) else None)
                    write_row(sheet, row_index, values, widths=widths, hyperlink=hyperlink)
                    row_index += 1
        sheet.auto_filter.ref = sheet.dimensions if template else f"A1:{get_column_letter(len(fields))}{row_index-1}"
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
        count = save_excel(conn, review, target, strict, kinds_filter=kinds, filters=filters)
    content = target.getvalue()
    return (content, count) if with_count else content


def iter_json(conn, kinds, review):
    for kind in kinds:
        spec = SPECS[kind]
        for result in export_records(conn, kind, review):
            values = result["values"]
            row = {field: values.get(field) for field in spec.fields}
            for name, fields in spec.sections:
                row[name] = [{field: item.get(field) for field in fields} for item in values.get(name, [])]
            if len(kinds) > 1:
                row = {"类别": spec.label, "字段": row}
            yield json.dumps(row, ensure_ascii=False) + "\n"


def json_lines(db, kinds, review):
    with db.engine.connect() as conn:
        conn.exec_driver_sql("BEGIN")
        yield from iter_json(conn, kinds, review)


def jsonl_download(db, kinds, review):
    # Finish the consistent snapshot before a slow HTTP client can pin the WAL.
    with SpooledTemporaryFile(max_size=1024 * 1024) as stream:
        for line in json_lines(db, kinds, review):
            stream.write(line.encode("utf-8"))
        stream.seek(0)
        yield from iter(lambda: stream.read(1024 * 1024), b"")


def export_folder():
    folder = Path(gettempdir()) / "jianxi-export"
    folder.mkdir(exist_ok=True, mode=0o700)
    if folder.is_symlink() or folder.resolve() != folder.absolute():
        raise ValueError("导出目录不能是链接")
    return folder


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
    with NamedTemporaryFile(dir=export_folder(), prefix="export-", suffix=".jsonl", delete=False) as stream:
        path = Path(stream.name)
        try:
            for line in json_lines(db, kinds, review):
                stream.write(line.encode("utf-8"))
        except BaseException:
            stream.close()
            path.unlink(missing_ok=True)
            raise
    return path


def bundle_file(db, review, strict=False, *, school=False, include_originals=True, stamp=None):
    with NamedTemporaryFile(dir=export_folder(), prefix="export-", suffix=".zip", delete=False) as temporary:
        output = Path(temporary.name)
    try:
        lease = attachment_read_lease(db) if include_originals else nullcontext()
        with lease, TemporaryDirectory() as folder, db.engine.connect() as conn:
            conn.exec_driver_sql("BEGIN")
            workbook = Path(folder) / "knowledge.xlsx"
            kinds = SCHOOL_KINDS if school else tuple(SPECS)
            stamp = stamp or local_date().replace("-", "")
            truncated = 0
            with ZipFile(output, "w", compression=ZIP_DEFLATED) as archive:
                for kind in ("research",) if school else BUNDLE_WORKBOOKS:
                    selected = SCHOOL_KINDS if kind == "research" else (kind,)
                    truncated += save_excel(conn, review, workbook, strict, kinds_filter=selected)
                    archive.write(workbook, excel_filename(kind, stamp))
                if include_originals:
                    if school:
                        archive.writestr("院系与采集覆盖.csv", school_coverage_csv(conn, review))
                        archive.writestr("论文院系关联.csv", school_paper_links_csv(conn, review))
                    manifest = archive_originals(db, conn, archive, review, kinds=kinds)
                    write_manifest(archive, manifest, review, truncated, school=school)
                if truncated:
                    with archive.open("完整记录.jsonl", "w") as full_records:
                        for line in iter_json(conn, kinds, review):
                            full_records.write(line.encode("utf-8"))
        return output, truncated
    except BaseException:
        output.unlink(missing_ok=True)
        raise


def write_manifest(archive, manifest, review, truncated, *, school):
    headers = {"库": "知识库", "编号": "记录编号", "标题": "记录标题", "种类": "原件类型",
               "状态": "取得状态", "包内": "包内相对路径", "来源": "原始URL", "原因": "失败原因",
               "sha256": "SHA256", "类型": "MIME", "字节": "字节数"}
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
        "范围": "school" if school else "all", "审核条件": review or "all", "截断记录数": truncated,
        "取得状态汇总": totals, "原件": manifest,
    }, ensure_ascii=False, indent=2))


def csv_value(value):
    if isinstance(value, str) and value.lstrip().startswith(("=", "+", "-", "@")):
        return "'" + value
    return value


def archive_component(value):
    # Some Windows ZIP readers cannot list supplementary Unicode characters.
    portable = ZIP_SUPPLEMENTARY_CHAR.sub(lambda match: f"~{ord(match[0]):X}~", str(value))
    return clean_filename(portable)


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


def archive_originals(db, conn, archive, review, *, kinds):
    manifest = []
    for kind in kinds:
        spec = SPECS[kind]
        table = records[kind]
        relevant = select(attachments).join(table, attachments.c.record_id == table.c.id).where(attachments.c.kind == kind)
        if review:
            relevant = relevant.where(table.c.review_status == review)
        by_record = defaultdict(list)
        for file in conn.execute(relevant.order_by(attachments.c.id)).mappings():
            by_record[file["record_id"]].append(file)
        group = f"{spec.sheet}_{spec.label}" if spec.sheet == RESEARCH else spec.sheet
        for row in export_records(conn, kind, review):
            title = row["values"].get(spec.title) or ""
            code = row["record_code"] or f'{row["id"]:04d}'
            for file in by_record.get(row["id"]) or [None]:
                item = {"库": group, "编号": code, "标题": title, "种类": "", "状态": "no_attachment",
                        "包内": "", "来源": row["source_url"], "原因": "", "sha256": "", "类型": "", "字节": ""}
                if file:
                    item.update({"种类": file["role"], "状态": file["fetch_status"], "来源": file["source_url"],
                                 "原因": file["error_message"] or "", "sha256": file["sha256"] or "",
                                 "类型": file["mime_type"] or "", "字节": file["size_bytes"] or ""})
                    if file["fetch_status"] in {"downloaded", "manual"}:
                        path = original_path(db, file["relative_path"])
                        if path:
                            arc = archive_path(group, code, title, file["id"], file["filename"])
                            try:
                                archive.write(path, arc)
                            except FileNotFoundError:
                                pass
                            else:
                                item["包内"] = arc
                        if not item["包内"]:
                            item.update({"状态": "failed", "原因": "本地原件文件缺失"})
                manifest.append(item)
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
