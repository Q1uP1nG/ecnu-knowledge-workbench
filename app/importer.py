import hashlib
import os
import re
import unicodedata
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import date, datetime
from io import BytesIO
from types import SimpleNamespace
from xml.etree.ElementTree import ParseError
import zlib
from zipfile import BadZipFile, ZipFile, ZIP_DEFLATED, ZIP_STORED

from openpyxl import load_workbook
from openpyxl.utils.cell import column_index_from_string
from openpyxl.utils.exceptions import InvalidFileException
from openpyxl.xml.constants import SHEET_MAIN_NS
from openpyxl.xml.functions import iterparse
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from .db import digest, org, paper_doi_conflicts, paper_keys, patent_keys, patent_publications, patent_revoked_keys, records
from .export import (EXCEL_SHEETS, FACULTY_UNIT_COLUMN, SCHOOL_KINDS, TRUNCATION_NOTE, column_names,
                     export_cell, policy_excel_files, policy_excel_values, policy_file_evidence, save_excel)
from .patent_identity import patent_key, patent_lookup_keys
from .schema import POLICY_CALCULATED, DATES, PATENT_NUMBER_FIELDS, RESEARCH, SPECS, clean_values
from .patent_inventors import clean_inventors
from .store import Conflict, doi_key, find_patent_number, unit_links, write_record

MAX_UPLOAD_BYTES = 25 * 1024 * 1024
MAX_CELL_CHARS = 32767
MAX_TEXT_CHARS = 64_000_000
MAX_EXPANDED_BYTES = 150 * 1024 * 1024
MAX_ROWS = 250000
MAX_GRID_ROWS = 1_048_576
MAX_GRID_COLUMNS = 16_384
MAX_GRID_CELLS = MAX_ROWS * 64
ROW_COORDINATE = re.compile(r"[0-9]{1,7}")
CELL_COORDINATE = re.compile(r"([A-Z]{1,3})([0-9]{1,7})")
SHEET_DATA, SHEET_ROW, SHEET_CELL = (f"{{{SHEET_MAIN_NS}}}{tag}" for tag in ("sheetData", "row", "c"))
TEMPLATE_NAME = "华东师大知识库导入模板.xlsx"
AUX_COLUMNS = {"院系", "所属学院/系"}
LEGACY_SCHOOL_DISPLAY_COLUMNS = {"审核状态", "关联教师", FACULTY_UNIT_COLUMN}
IMPORT_SHEETS = {sheet: kind for kind, sheet in EXCEL_SHEETS.items()} | {"扶持政策库": "policies"}
STATS = ("will_insert", "will_update", "will_skip")
DETAIL_ACTION = "明细操作"
DETAIL_KEYS = {"章节": ("章节名称", "章节标题"), "需求登记": ("需求标题",), "年度经营数据": ("年度",)}


class RollbackImport(Exception):
    pass


def excel_import_write_enabled():
    return os.environ.get("KB_ENABLE_EXCEL_IMPORT_WRITES") == "1"


def require_excel_import_write_enabled():
    if not excel_import_write_enabled():
        raise Conflict("Excel 批量入库已暂时封存，可使用预检查看预计改动")


@dataclass
class InputRow:
    sheet: str
    row: int
    kind: str
    values: dict
    details: dict
    unit: str | None
    explicit_unit: bool = False
    replace_details: tuple = ()
    append_details: tuple = ()

    def issue(self, message, field=None):
        return {"sheet": self.sheet, "row": self.row, "field": field, "message": message}


def template_xlsx():
    buffer = BytesIO()
    save_excel(None, None, buffer, template=True)
    return buffer.getvalue()


def name_key(value):
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", str(value or ""))).casefold()


def identity(kind, values):
    spec = SPECS[kind]
    title = name_key(values.get(spec.title))
    if kind == "faculty":
        return None, (title, name_key(values.get("所属学院/系")))
    if kind == "companies":
        return name_key(values.get("统一社会信用代码")) or None, title
    if kind == "patents":
        return next(iter(patent_import_keys(values)), None), title
    if kind == "papers":
        return doi_key(values.get("DOI/链接")), title
    return None, title


def patent_import_keys(values):
    return tuple(dict.fromkeys(patent_key("", values[field]) for field in PATENT_NUMBER_FIELDS if values.get(field)))


def data_value(cell, field):
    value = cell.value
    if cell.data_type == "f":
        raise ValueError("请粘贴公式计算结果为值")
    if cell.data_type == "e":
        raise ValueError("单元格包含 Excel 错误值")
    if isinstance(value, str):
        return value.strip() or None
    if isinstance(value, date) and field in DATES:
        return value.date().isoformat() if isinstance(value, datetime) else value.isoformat()
    if isinstance(value, (date, datetime)):
        return value.isoformat(sep=" ") if isinstance(value, datetime) else value.isoformat()
    return value


def worksheet_grid_size(sheet, row_budget, cell_budget):
    # Validate the worksheet XML before openpyxl pads gaps in row and column coordinates.
    row = previous_row = column = width = cells = 0
    elements = []

    def invalid():
        return ValueError(f"工作表「{sheet.title}」的行列坐标无效或超出读取范围")

    with sheet._get_source() as source:
        for event, element in iterparse(source, events=("start", "end")):
            if event == "start":
                if element.tag == SHEET_ROW:
                    if not elements or elements[-1].tag != SHEET_DATA:
                        raise invalid()
                    coordinate = element.get("r")
                    if coordinate is not None and not ROW_COORDINATE.fullmatch(coordinate):
                        raise invalid()
                    row = int(coordinate) if coordinate is not None else previous_row + 1
                    if not previous_row < row <= row_budget:
                        raise invalid()
                    previous_row = row
                    column = width = 0
                elif element.tag == SHEET_CELL and elements and elements[-1].tag == SHEET_ROW:
                    coordinate = element.get("r")
                    if coordinate is not None:
                        match = CELL_COORDINATE.fullmatch(coordinate)
                        if match is None or int(match[2]) != row:
                            raise invalid()
                        column = column_index_from_string(match[1])
                    else:
                        column += 1
                    if column > MAX_GRID_COLUMNS:
                        raise invalid()
                    width = max(width, column)
                elements.append(element)
                continue
            elements.pop()
            if element.tag == SHEET_ROW:
                cells += width
                if cells > cell_budget:
                    raise invalid()
            if elements:
                elements[-1].remove(element)
    return previous_row, cells


def parse_workbook(payload, errors, ignored_columns=None):
    with ZipFile(BytesIO(payload)) as package:
        if sum(item.file_size for item in package.infolist()) > MAX_EXPANDED_BYTES:
            raise ValueError("工作簿解压后超过大小上限")
        # ZipExtFile normally truncates output at the untrusted directory size.
        remaining = MAX_EXPANDED_BYTES
        for info in package.infolist():
            if info.compress_type not in (ZIP_STORED, ZIP_DEFLATED) or info.flag_bits & 1:
                raise ValueError("工作簿压缩方式不支持")
            try:
                with package.open(info) as stream:
                    stream._left = remaining + 1
                    size = 0
                    while chunk := stream.read(65536):
                        size += len(chunk)
                        remaining -= len(chunk)
                        if remaining < 0 or size > info.file_size:
                            raise ValueError("工作簿解压后超过大小上限或声明长度")
                    if size != info.file_size or (stream._decompressor and not stream._decompressor.eof):
                        raise ValueError("工作簿压缩流不完整")
            except (BadZipFile, zlib.error, EOFError) as exc:
                raise ValueError("工作簿压缩内容或声明长度异常") from exc
    text_left = MAX_TEXT_CHARS
    workbook = load_workbook(BytesIO(payload), read_only=True, keep_links=False)
    parsed = []
    total_rows = 0
    grid_rows, grid_cells = MAX_GRID_ROWS, MAX_GRID_CELLS
    try:
        for sheet in workbook:
            legacy_research = sheet.title == RESEARCH
            kind = IMPORT_SHEETS.get(sheet.title)
            if kind is None and not legacy_research:
                errors.append({"sheet": sheet.title, "row": 1, "field": None, "message": "无法识别工作表，请使用模板名称"})
                continue
            sections = {SPECS[key].label: key for key in SCHOOL_KINDS} if legacy_research else {}
            headers = None
            waiting_header = False
            rows, cells = worksheet_grid_size(sheet, grid_rows, grid_cells)
            grid_rows -= rows
            grid_cells -= cells
            # A corrupt or stale dimension must not silently hide rows.
            sheet.reset_dimensions()
            for number, cells in enumerate(sheet.iter_rows(), 1):
                flat = [cell.value for cell in cells]
                for value in flat:
                    if isinstance(value, str):
                        text_left -= len(value)
                        if len(value) > MAX_CELL_CHARS or text_left < 0:
                            raise ValueError("工作簿文本字符数超过上限")
                nonblank = [item for item in flat if item is not None and str(item).strip()]
                if not nonblank:
                    continue
                first = flat[0].strip() if isinstance(flat[0], str) else flat[0]
                if sections and len(nonblank) == 1 and first in sections:
                    if waiting_header:
                        errors.append(InputRow(sheet.title, number, kind, {}, {}, None).issue("上一分区缺少字段表头"))
                    kind, headers, waiting_header = sections[first], None, True
                    continue
                if sections and kind is None:
                    inferred = [key for key in SCHOOL_KINDS if SPECS[key].title in nonblank]
                    if len(inferred) == 1:
                        kind = inferred[0]
                row = InputRow(sheet.title, number, kind, {}, {}, None)
                if kind is None:
                    errors.append(row.issue("请先填写科研分区名及字段表头"))
                    continue
                if headers is None:
                    allowed = set(column_names(kind, include_calculated=True)) | (AUX_COLUMNS if kind in SCHOOL_KINDS else set())
                    if SPECS[kind].sections:
                        allowed.add(DETAIL_ACTION)
                    display_only = LEGACY_SCHOOL_DISPLAY_COLUMNS - allowed if kind in SCHOOL_KINDS else set()
                    labels = [str(value).strip() if value is not None else "" for value in flat]
                    headers = [label if label in allowed or not label else None for label in labels]
                    waiting_header = False
                    names = Counter(name for name in headers if name)
                    if SPECS[kind].title not in names:
                        errors.append(row.issue("表头缺少名称字段", SPECS[kind].title))
                    for name, count in names.items():
                        if count > 1:
                            errors.append(row.issue("表头重复", name))
                    ignored = [label for label, header in zip(labels, headers) if header is None and label not in display_only]
                    if ignored_columns is not None and ignored:
                        prior = ignored_columns.get(sheet.title, [])
                        ignored_columns[sheet.title] = list(dict.fromkeys([*prior, *ignored]))
                    continue
                spec = SPECS[kind]
                faculty_unit_field = next((field for field in (FACULTY_UNIT_COLUMN, "院系") if field in headers), None)
                row.explicit_unit = kind == "faculty" and faculty_unit_field is not None
                detail_fields = {field: section for section, fields in spec.sections for field in fields}
                start_errors = len(errors)
                unit_values = []
                has_data = False
                for index, cell in enumerate(cells):
                    field = headers[index] if index < len(headers) else ""
                    if kind == "policies" and field in POLICY_CALCULATED:
                        continue
                    if field is None or cell.value is None or isinstance(cell.value, str) and not cell.value.strip():
                        continue
                    has_data = True
                    if not field:
                        errors.append(row.issue("该列缺少表头"))
                        continue
                    try:
                        value = data_value(cell, field)
                        if field in detail_fields:
                            section = detail_fields[field]
                            cleaned = clean_values(kind, {section: [{field: value}]}, validate=True)
                            if cleaned[section]:
                                row.details.setdefault(section, {})[field] = cleaned[section][0][field]
                        elif field in spec.fields:
                            row.values.update(clean_values(kind, {field: value}, validate=True))
                        elif field == DETAIL_ACTION:
                            actions = tuple(part.strip() for part in re.split(r"[,，;；]", str(value)))
                            valid = {prefix + name for name, _ in spec.sections for prefix in ("替换", "新增")}
                            if any(action not in valid for action in actions):
                                raise ValueError("明细操作须为「替换」或「新增」加明细组名称")
                            row.replace_details = tuple(action[2:] for action in actions if action.startswith("替换"))
                            row.append_details = tuple(action[2:] for action in actions if action.startswith("新增"))
                        elif field in AUX_COLUMNS | {FACULTY_UNIT_COLUMN} and kind in SCHOOL_KINDS:
                            if not isinstance(value, str):
                                raise ValueError("院系需要填写名称")
                        use_as_unit = field == faculty_unit_field if row.explicit_unit else field in AUX_COLUMNS
                        if use_as_unit and kind in SCHOOL_KINDS and value:
                            unit_values.append(str(value))
                    except ValueError as exc:
                        errors.append(row.issue(str(exc), field))
                if not has_data:
                    continue
                total_rows += 1
                if total_rows > MAX_ROWS:
                    raise ValueError(f"工作簿超过 {MAX_ROWS} 条非空数据行")
                if not row.values.get(spec.title):
                    errors.append(row.issue("请填写名称", spec.title))
                if len({name_key(value) for value in unit_values}) > 1:
                    errors.append(row.issue("辅助列与所属学院/系不一致", "院系"))
                row.unit = next(iter(unit_values), None)
                if len(errors) == start_errors:
                    parsed.append(row)
            if waiting_header:
                errors.append({"sheet": sheet.title, "row": number, "field": None, "message": "科研分区缺少字段表头"})
        return parsed
    finally:
        workbook.close()


class RecordIndex:
    def __init__(self, conn, kind):
        self.kind = kind
        self.conn = conn
        self.policy_files = None
        self.by_id, self.codes, self.strong, self.names = {}, {}, defaultdict(set), defaultdict(set)
        existing = [dict(record) for record in conn.execute(select(records[kind])).mappings()]
        if kind == "papers":
            unit_links(conn, existing)
        for record in existing:
            self.by_id[record["id"]] = record
            if record["record_code"]:
                self.codes[record["record_code"]] = record["id"]
            strong, name = identity(kind, record["values"])
            self.names[name].add(record["id"])
            if strong:
                self.strong[strong].add(record["id"])
        if kind in ("papers", "patents"):
            aliases = paper_keys if kind == "papers" else patent_keys
            alias_query = select(aliases.c.key, aliases.c.record_id)
            if kind == "papers":
                alias_query = alias_query.union_all(select(paper_doi_conflicts))
            for key, record_id in conn.execute(alias_query):
                self.strong[key].add(record_id)

    def displayed_policy(self, record):
        if self.policy_files is None:
            self.policy_files = policy_excel_files(self.conn)
            self.file_evidence = policy_file_evidence(self.conn)
        return policy_excel_values(record["values"], record["source_url"],
                                   self.policy_files[record["id"]], self.file_evidence,
                                   code=record["record_code"] or f'{record["id"]:04d}')

    def find(self, row):
        code = row.values.get(SPECS[self.kind].code)
        strong, name = identity(self.kind, row.values)
        matches = self.strong_matches(row.values, strong)
        if record_id := self.codes.get(code):
            if matches - {record_id}:
                raise ValueError("编号与专利号、DOI 或信用代码指向不同记录")
            return record_id
        if code:
            if matches:
                raise ValueError("新编号与已有专利号或 DOI 冲突，请填写已有记录编号")
            return None
        if not matches:
            matches = {record_id for record_id in self.names[name]
                       if not strong or not identity(self.kind, self.by_id[record_id]["values"])[0]}
        if len(matches) > 1 and self.kind == "policies":
            # Only an unchanged export can disambiguate a title shared by several notices.
            if row.values.get("文件信息") and row.values.get("政策摘要"):
                exact = [ident for ident in matches
                         if row.values.items() <= self.displayed_policy(self.by_id[ident]).items()]
                if len(exact) == 1:
                    return exact[0]
            raise ValueError("匹配到多条同名政策，无法唯一核对原记录，请在工作台中逐条编辑")
        if len(matches) > 1:
            raise ValueError("匹配到多条已有记录，请填写明确的编号、信用代码或 DOI")
        return next(iter(matches), None)

    def strong_matches(self, values, primary):
        keys = patent_lookup_keys(patent_import_keys(values)) if self.kind == "patents" else (primary,)
        matches = {ident for key in keys for ident in self.strong.get(key, ())}
        if self.kind == "patents":
            for key in keys:
                if found := find_patent_number(self.conn, (key,)):
                    matches.add(found["id"])
        return matches


def group_rows(conn, rows, errors, risks):
    indexes = {kind: RecordIndex(conn, kind) for kind in {row.kind for row in rows}}
    groups = {}
    company_codes = defaultdict(set)
    for row in rows:
        if row.kind == "companies":
            strong, name = identity(row.kind, row.values)
            if strong:
                company_codes[name].add(strong)
    for row in rows:
        index = indexes[row.kind]
        code = row.values.get(SPECS[row.kind].code)
        strong = None
        try:
            strong, name = identity(row.kind, row.values)
            if row.kind == "companies" and not strong and company_codes[name]:
                if len(company_codes[name]) != 1:
                    raise ValueError("同名企业有多个信用代码，请为该行填写信用代码")
                strong = next(iter(company_codes[name]))
                row.values["统一社会信用代码"] = strong.upper()
            if row.kind == "faculty" and not row.explicit_unit and row.unit and not row.values.get("所属学院/系"):
                row.values["所属学院/系"] = row.unit
                strong, name = identity(row.kind, row.values)
            record_id = index.find(row)
        except ValueError as exc:
            errors.append(row.issue(str(exc), SPECS[row.kind].title))
            if code:
                try:
                    candidates = index.strong_matches(row.values, strong)
                except Conflict:
                    candidates = index.strong.get(strong, set())
                candidates |= {index.codes[code]} if code in index.codes else set()
                for ident in sorted(candidates):
                    risks.append(match_risk(row, index.by_id[ident], "identity_conflict"))
            continue
        if code and record_id is None:
            for ident in sorted(index.names[name]):
                risks.append(match_risk(row, index.by_id[ident], "weak_match_ignored"))
        key = (row.kind, ("existing", record_id) if record_id else ("new", code or strong or name))
        groups.setdefault(key, []).append(row)
    return indexes, groups


def match_risk(row, old, reason):
    return row.issue(reason) | {"target_id": old["id"], "target_code": old["record_code"],
                               "target_title": old["values"].get(SPECS[row.kind].title),
                               "fields": [field for field, value in row.values.items()
                                          if old["values"].get(field) != value]}


def detail_identity(section, entry):
    return next(((field, name_key(entry[field])) for field in DETAIL_KEYS[section] if name_key(entry.get(field))), None)


def merge_details(section, existing, incoming, errors):
    merged = [entry.copy() for entry in existing]
    seen = {}
    for row, detail in incoming:
        key = detail_identity(section, detail)
        exact = any(all(entry.get(field) == value for field, value in detail.items()) for entry in existing)
        if key is None:
            if not exact:
                errors.append(row.issue("局部明细必须填写可识别的章节名称、需求标题或年度", section))
            continue
        field, value = key
        matches = [i for i, entry in enumerate(merged) if name_key(entry.get(field)) == value]
        if len(matches) > 1:
            if not exact:
                errors.append(row.issue("明细标识匹配到多行，请明确更换标识或显式替换整组", field))
            continue
        if not matches:
            if existing and section not in row.append_details:
                errors.append(row.issue("找不到这条已有明细，新增时请标记「新增" + section + "」", field))
                continue
            merged.append(detail.copy())
            matches = [len(merged) - 1]
        elif section in row.append_details:
            errors.append(row.issue("新增明细的标识已存在", field))
            continue
        ident = matches[0]
        submitted = seen.setdefault(ident, {})
        if any(field in submitted and submitted[field] != value for field, value in detail.items()):
            errors.append(row.issue("同一明细的多行填写不一致", section))
            continue
        submitted.update(detail)
        merged[ident].update(detail)
    return merged


def merge_rows(rows, previous, errors, replacements):
    values, details = {}, defaultdict(list)
    changed_by = {}
    for row in rows:
        for field, value in row.values.items():
            if value is None or field == "章节数":
                continue
            if row.kind == "patents" and field == "发明人":
                value = clean_inventors(value)
            if isinstance(value, str) and value.endswith(TRUNCATION_NOTE):
                if export_cell(previous.get(field), False, set(), None) != value:
                    errors.append(row.issue("截断文本与库中原文不对应，请补入完整文本或清空该单元格", field))
                continue
            if field in values and values[field] != value:
                if value == previous.get(field):
                    continue
                if values[field] != previous.get(field):
                    errors.append(row.issue(f"同一记录与第 {changed_by[field]} 行填写不一致", field))
                    continue
            values[field], changed_by[field] = value, row.row
        for section, detail in row.details.items():
            restored = detail.copy()
            for field, value in detail.items():
                if not isinstance(value, str) or not value.endswith(TRUNCATION_NOTE):
                    continue
                originals = {entry[field] for entry in previous.get(section, []) if isinstance(entry.get(field), str)
                             and export_cell(entry[field], False, set(), None) == value}
                if len(originals) == 1:
                    restored[field] = originals.pop()
                else:
                    errors.append(row.issue("无法唯一核对截断的明细原文，请补入完整文本", field))
            details[section].append((row, restored))
    replace = {section for row in rows for section in row.replace_details}
    for section in sorted(details.keys() | replace):
        existing = previous.get(section, [])
        incoming = details[section]
        if section in replace:
            if any(section in row.append_details for row in rows):
                errors.append(rows[0].issue("同一记录的明细组不能同时替换和新增", section))
                continue
            values[section] = [detail for _, detail in incoming]
            removed = []
            for entry in existing:
                matches = [new for new in values[section] if detail_identity(section, new) is not None
                           and detail_identity(section, new) == detail_identity(section, entry)]
                if len(matches) != 1 and entry not in values[section]:
                    removed.append({"entry": entry})
                elif len(matches) == 1:
                    cleared = [field for field, value in entry.items() if value is not None and field not in matches[0]]
                    if cleared:
                        removed.append({"entry": dict([detail_identity(section, entry)]), "fields": cleared})
            replacements.append(rows[0].issue("显式替换整组", section) | {"removed": removed})
        else:
            values[section] = merge_details(section, existing, incoming, errors)
    if rows[0].kind == "services":
        values["章节数"] = len(values.get("章节", previous.get("章节", [])))
    return clean_values(rows[0].kind, values, validate=True)


def patent_import_state(conn, record_id):
    documents = patent_publications.c
    publications = list(conn.execute(select(documents.full_number, documents.pub_date, documents.stage)
        .where(documents.patent_id == record_id)))
    return {"文献": {number: [date, stage] for number, date, stage in publications},
            "编号别名": dict.fromkeys(conn.scalars(select(patent_keys.c.key).where(patent_keys.c.record_id == record_id))),
            "撤销编号": dict.fromkeys(conn.scalars(select(patent_revoked_keys.c.key).where(
                patent_revoked_keys.c.record_id == record_id)))}


def related_import_changes(previous, current):
    return [{"kind": kind, "key": key, "before": previous[kind].get(key), "after": current[kind].get(key),
             "operation": "新增" if key not in previous[kind] else "移除" if key not in current[kind] else "更新"}
            for kind in previous for key in sorted(previous[kind].keys() | current[kind].keys())
            if (key in previous[kind]) != (key in current[kind]) or previous[kind].get(key) != current[kind].get(key)]


def save_groups(conn, rows, summary, errors, review_status, overwrite_review, risks, replacements, plan):
    indexes, groups = group_rows(conn, rows, errors, risks)
    units = defaultdict(list)
    names = {}
    for unit_id, name, archived in conn.execute(select(org.c.id, org.c.name, org.c.archived)):
        names[unit_id] = name_key(name)
        if not archived:
            units[names[unit_id]].append(unit_id)
    for (kind, (identity_type, ident)), group in groups.items():
        first = group[0]
        old = indexes[kind].by_id.get(ident) if identity_type == "existing" else None
        previous = old["values"] if old else {}
        record_id = old["id"] if old else None
        count = len(errors)
        supplied = set()
        unit_id = None
        paper_units = []
        unit_rows = {name_key(row.unit): row for row in group if row.unit}
        if kind != "papers" and len(unit_rows) > 1:
            errors.append(first.issue("同一记录的院系不一致", "院系"))
        else:
            for unit, row in unit_rows.items():
                if kind == "faculty" and old and (not row.explicit_unit or names.get(old["org_unit_id"]) == unit):
                    continue
                if len(units[unit]) != 1:
                    errors.append(row.issue("院系不存在或有重名，请核对工作台院系名称", "院系"))
                elif kind == "papers":
                    if not old or units[unit][0] not in old["org_unit_ids"]:
                        paper_units.append(units[unit][0])
                elif not old or old["org_unit_id"] != units[unit][0]:
                    unit_id = units[unit][0]
                    supplied.add("org_unit_id")
            if paper_units:
                supplied.add("org_unit_ids")
        values = merge_rows(group, previous, errors, replacements)
        if len(errors) != count:
            continue
        if kind == "policies" and old and ("来源" in values or "政策附件" in values):
            # Excel displays filenames in place of the stored source and attachment metadata.
            displayed = indexes[kind].displayed_policy(old)
            for field in ("来源", "政策附件"):
                if field in values and values[field] == displayed[field]:
                    del values[field]
        actions = summary[kind]
        if old and not supplied and (not overwrite_review or review_status == old["review_status"]) and all(
                previous.get(field) == value for field, value in values.items()):
            actions["will_skip"] += 1
            plan.append([kind, record_id, old["created_at"], old["updated_at"], "skip"])
            continue
        strong, _ = identity(kind, values)
        if kind == "patents" and strong:
            key = strong
        elif kind == "companies" and not strong:
            key = "name:" + name_key(values["企业名称"])
        else:
            key = "import:" + digest([kind, ident])
        body = SimpleNamespace(values=values, expected_updated_at=None, model_fields_set=supplied,
                               review_status=review_status if not old or overwrite_review else None,
                               org_unit_id=unit_id, org_unit_ids=paper_units)
        try:
            with conn.begin_nested():
                before_patent = patent_import_state(conn, record_id) if kind == "patents" else None
                new = write_record(conn, kind, record_id, body, import_key=key)
                related = (related_import_changes(before_patent, patent_import_state(conn, new["id"]))
                           if before_patent is not None else [])
                fields = ("values", "review_status", "locked_fields", "org_unit_id")
                changed = any(new[field] != old[field] for field in fields) if old else True
                if old and paper_units:
                    changed |= set(new["org_unit_ids"]) != set(old["org_unit_ids"])
                if old and not changed and not related:
                    raise RollbackImport
        except RollbackImport:
            actions["will_skip"] += 1
            plan.append([kind, record_id, old["created_at"], old["updated_at"], "skip"])
            continue
        except IntegrityError:
            errors.append(first.issue("记录编号或业务标识重复，请核对"))
            continue
        except ValueError as exc:
            errors.append(first.issue(str(exc)))
            continue
        actions["will_update" if old else "will_insert"] += 1
        plan.append(digest([kind, record_id, old["created_at"] if old else None, old["updated_at"] if old else None,
                     new["record_code"], new["values"], new["review_status"], new["locked_fields"],
                     new["org_unit_id"], sorted(new.get("org_unit_ids", ())), related]))
        if old:
            final = new["values"]
            fields = [field for field in sorted(previous.keys() | final.keys()) if previous.get(field) != final.get(field)]
            cleared = [field for field in fields if final.get(field) is None or final[field] == ""]
            risks.append(match_risk(first, old, "existing_update") | {
                "fields": fields, "cleared_fields": cleared, "related_changes": related})
        elif related:
            risks.append(first.issue("new_record") | {"target_code": new["record_code"], "target_id": None,
                "target_title": new["values"].get(SPECS[kind].title), "fields": [], "related_changes": related})


def import_xlsx(db, stream, *, dry_run=True, review_status="pending", overwrite_review=False, expected_plan=None):
    if not dry_run:
        require_excel_import_write_enabled()
    if review_status not in {"pending", "approved"}:
        raise ValueError("导入审核状态须为待审核或已通过")
    errors = []
    summary = {kind: dict.fromkeys(STATS, 0) for kind in SPECS}
    result = {"dry_run": dry_run, "committed": False, "tables": summary, "errors": errors,
              "ignored_columns": {}, "match_details": [], "detail_replacements": [], "failed": 0}
    try:
        payload = stream.read(MAX_UPLOAD_BYTES + 1)
        if len(payload) > MAX_UPLOAD_BYTES:
            raise ValueError("工作簿超过 25 MiB")
        rows = parse_workbook(payload, errors, result["ignored_columns"])
        with db.write() as conn:
            plan = []
            save_groups(conn, rows, summary, errors, review_status, overwrite_review,
                         result["match_details"], result["detail_replacements"], plan)
            if not errors:
                result["plan"] = digest([hashlib.sha256(payload).hexdigest(), review_status, overwrite_review, plan])
            if expected_plan is not None and (errors or expected_plan != result.get("plan")):
                raise Conflict("工作簿、导入选项或预检目标已有变化，请重新预检")
            if dry_run or errors:
                raise RollbackImport
        result["committed"] = True
    except RollbackImport:
        pass
    except Conflict:
        raise
    except (BadZipFile, InvalidFileException, ParseError, OSError, KeyError, ValueError) as exc:
        if expected_plan is not None:
            raise Conflict("工作簿、导入选项或预检目标已有变化，请重新预检") from exc
        message = str(exc) if isinstance(exc, ValueError) else "无法读取 .xlsx 工作簿，请用 Excel 另存为后重试"
        errors.append({"sheet": None, "row": None, "field": None, "message": message})
    result["failed"] = len(errors)
    return result
