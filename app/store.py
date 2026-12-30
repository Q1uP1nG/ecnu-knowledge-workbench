import json
import re
import unicodedata
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime
from urllib.parse import quote, unquote, urlsplit
from uuid import uuid4
from zoneinfo import ZoneInfo

from sqlalchemy import Integer, String, and_, case, cast, delete, func, or_, select, update
from sqlalchemy.dialects.sqlite import insert

from .db import (attachments, digest, faculty_person_profiles, now, org, paper_doi_conflicts, paper_faculty, paper_keys, paper_org,
                 paper_org_sources,
                 patent_faculty, patent_keys, patent_publications, patent_revoked_keys, policy_keys, records, request_refresh, research_link_overrides,
                 sequences, tombstones)
from .errors import NotFound
from .paper_authors import (AUTHOR_FIELDS, UNIQUE_SCHOOL_NAME, author_name_updates, linked_author_names,
                            remember_source_authors)
from .patent_documents import publication_document, publication_summary
from .patent_identity import (PUBLICATION_NUMBER, application_parts, patent_key, patent_lookup_keys,
                              patent_number_text, patent_search_numbers)
from .patent_storage import (PATENT_METADATA_FIELDS, application_checksum_conflicts, application_key,
                             document_revocation, revoked_patent_numbers,
                             save_patent_documents, save_patent_keys, source_patent_metadata)
from .policy_calendar import policy_source_url
from .policy_identity import CLOUD_POLICY_PREFIX, INDUSTRY_ACCOUNT, WECHAT_ACCOUNT_SUFFIX, cloud_title_key, wechat_article_url
from .schema import (APPLICATION_STATUS, LEARNING_ACTIVITY, OFFICIAL_REGISTRATION_CLOSED, PENDING_REASON,
                     POLICY_EVIDENCE, POLICY_REVIEW, PATENT_NUMBER_FIELDS, REVIEW, SPECS, clean_values)
from .paper_text import CNKI_SOURCE, first_cnki_author, paper_text_changes
from .patent_text import FIELDS as PATENT_TEXT_FIELDS, patent_text, protect_text, suspect_fields
from .patent_inventors import clean_inventors


class Conflict(ValueError):
    pass


@dataclass
class Entry:
    kind: str
    key: str
    values: dict
    url: str
    org_id: int | None = None
    org_ids: tuple[int, ...] | None = None
    aliases: tuple[str, ...] = ()
    evidence_date: str = ""
    attachments: tuple = ()
    faculty_supplement: bool = False
    allow_new_faculty: bool = False
    org_unit_basis: str = "source"
    checked_profile_keys: tuple[str, ...] = ()
    faculty_roster: bool = False
    patent_documents: tuple[dict, ...] = ()
    patent_application_jurisdiction: str = ""
    patent_application_number_derived: bool = False
    faculty_research_source: tuple[str, str] | None = None
    policy_document_update: bool = False
    policy_reprint: bool = False
    policy_evidence: dict | None = None


FACULTY_DETAIL_FIELDS = ("职称", "研究方向详述", "研究方向关键词", "代表性成果", "联系邮箱")
UNIT_SCOPES = ("all", "academic")
PROFILE_STATES = ("all", "complete", "bare", "bare_with_outputs", "bare_no_outputs")
UNIT_RECORD_KINDS = ("faculty", "patents", "papers", "projects")
YEAR_FIELDS = {"papers": "发表年份", "patents": "授权年份"}
RECORD_SORTS = ("updated_desc", "year_desc", "year_asc")
RESEARCH_INPUTS = {
    "faculty": {"姓名", "联系邮箱", "代表性成果", "研究方向关键词", "研究方向详述"},
    "papers": {"论文标题", "DOI/链接", "技术领域关键词", "作者", "第一作者", "通讯作者/联系人"},
    "patents": {"专利名称", "专利号", "发明人", "技术摘要", "技术领域关键词"},
}


def research_inputs_changed(kind, old, new):
    return any(old.get(field) != new.get(field) for field in RESEARCH_INPUTS.get(kind, ()))


def norm(name):
    return "".join(char for char in unicodedata.normalize("NFKC", name or "").casefold() if char.isalnum())


def education_affiliation(text, aliases):
    text = re.sub(r"华东师范大学|\beast\s+china\s+normal\s+university\b|\becnu\b", ",", text or "", flags=re.I)
    parts = set()
    for piece in re.split(r"[,，;；、。:\n：()（）]", text):
        parts.add(norm(re.sub(r"^\s*the\s+", "", piece, flags=re.I)))
        # English exports sometimes concatenate complete departments without commas.
        for unit in re.split(r"\s+(?:and\s+|&\s+)?(?=(?:the\s+)?(?:faculty of|department of|institute (?:of|for)|"
                             r"school of|center for|shanghai engineering research center)\b)", piece.strip(), flags=re.I):
            parts.add(norm(re.sub(r"^the\s+", "", unit, flags=re.I)))
    return bool(parts & aliases or any(part.removeprefix("教育学部") in aliases for part in parts))


def append_notes(old, additions):
    lines = set((old or "").splitlines())
    new = list(dict.fromkeys(line for line in (additions or "").splitlines() if line and line not in lines))
    return "\n".join(filter(None, [old, *new]))


def company_name_key(name):
    return "name:" + re.sub(r"\s+", "", unicodedata.normalize("NFKC", str(name or ""))).casefold()


def supplement_faculty(conn, source_id, entry, values, prior_faculty):
    table = records["faculty"]
    candidates = [row for row in conn.execute(select(table).where(table.c.org_unit_id == entry.org_id)).mappings()
                  if norm(row["values"].get("姓名")) == norm(values["姓名"])]
    known = set(conn.scalars(select(table.c.id).where(table.c.unique_key.in_((entry.key, *entry.aliases)))))
    if len(candidates) > 1 or known and (not candidates or known != {candidates[0]["id"]}):
        return "skipped", None
    if entry.faculty_roster and not known:
        names = conn.scalars(select(table.c["values"]["姓名"].as_string()))
        if sum(norm(name) == norm(values["姓名"]) for name in names) > len(candidates):
            return "skipped", None
    if not candidates:
        if not entry.allow_new_faculty:
            return "skipped", None
        return upsert_entry(conn, source_id, Entry("faculty", entry.key, values, entry.url,
                            org_id=entry.org_id, aliases=entry.aliases), return_id=True, prior_faculty=prior_faculty)
    row = candidates[0]
    if conn.scalar(select(tombstones.c.key).where(tombstones.c.kind == "faculty",
                                                 tombstones.c.key == row["unique_key"])):
        return "skipped", None
    old = row["values"]
    if prior_faculty is not None:
        prior_faculty["detail"] = old.get("研究方向详述")
    changes = {field: values[field] for field in FACULTY_DETAIL_FIELDS
               if values.get(field) and not old.get(field) and field not in row["locked_fields"]
               and (field != "研究方向关键词" or not old.get("研究方向详述")
                    or old["研究方向详述"] == values.get("研究方向详述"))}
    if entry.faculty_roster and values.get("备注") and "备注" not in row["locked_fields"]:
        note = append_notes(old.get("备注"), values["备注"])
        if note != old.get("备注"):
            changes["备注"] = note
    if not changes:
        return "skipped", row["id"]
    conn.execute(update(table).where(table.c.id == row["id"]).values(values=old | changes, updated_at=now()))
    return "updated", row["id"]


@dataclass
class Unit:
    key: str
    name: str
    type: str
    parent_key: str | None = None
    website_url: str = ""
    faculty_url: str = ""
    aliases: tuple[str, ...] = field(default_factory=tuple)


def local_date():
    return datetime.now(ZoneInfo("Asia/Shanghai")).date().isoformat()


def policy_attachment_missing(record_id, covered=()):
    return select(attachments.c.id).where(attachments.c.kind == "policies",
        attachments.c.record_id == record_id, attachments.c.role == "policy_attachment",
        attachments.c.id.not_in(covered) if covered else True,
        attachments.c.fetch_status.in_(("link_only", "failed"))).exists()


def verified_policy_files(db, row):
    if db is None or row.get("source_id") != "shanghai_policies":
        return None
    verified = db.config["sources"]["shanghai_policies"].get("verified_attachments", {}).get(row["source_url"])
    return verified if verified and verified["title"] == row["values"].get("政策名称") else None


def covered_policy_files(db, conn, row, verified):
    """Match failed standalone links only to an intact, reviewed combined file of this notice."""
    combined = {f["url"]: f for f in verified["files"] if f.get("includes")}
    if not combined:
        return ()
    from .attachments import archive_matches, original_path
    files = conn.execute(select(attachments.c.id, attachments.c.source_url, attachments.c.fetch_status,
                                attachments.c.relative_path, attachments.c.sha256).where(
        attachments.c.kind == "policies", attachments.c.record_id == row["id"],
        attachments.c.role == "policy_attachment")).all()
    covered = set()
    for file in files:
        case = combined.get(file.source_url)
        if (case and file.fetch_status in ("downloaded", "manual")
                and archive_matches(original_path(db, file.relative_path), file.sha256, case["sha256"])):
            covered.update(case["includes"])
    return tuple(f.id for f in files if f.source_url in covered and f.fetch_status in ("failed", "link_only"))


def policy_archive_status(query):
    table = records["policies"]
    title = func.json_extract(table.c["values"], "$.政策名称")
    peers = (select(title.label("title"), func.json_group_array(table.c.id).label("peer_ids"))
             .group_by(title).having(func.count() > 1).subquery())
    return query.outerjoin(peers, title == peers.c.title).add_columns(
        policy_attachment_missing(table.c.id).label("missing_policy_attachment"), peers.c.peer_ids)


def record_view(kind, row, *, as_of=None, db=None, conn=None):
    result = dict(row)
    if kind != "policies":
        return result
    today = as_of or local_date()
    if db is not None and conn is not None and result.get("source_id") == "shanghai_policies":
        from .collectors.policies import archived_policy_values
        values = archived_policy_values(db, conn, result, today)
    else:
        values = dict(result["values"])
    if result.get("source_url"):
        result["source_url"] = policy_source_url(row, db=db, conn=conn)
    source = values.get("来源")
    locked = result.get("locked_fields") or ()
    if (not values.get("发布部门") and "发布部门" not in locked
            and isinstance(source, str) and source.endswith(WECHAT_ACCOUNT_SUFFIX)
            and len(source) > len(WECHAT_ACCOUNT_SUFFIX) and wechat_article_url(result.get("source_url"))):
        values["发布部门"] = source
    evidence = values.pop("_policy_evidence", {})
    missing = result.pop("missing_policy_attachment", False)
    if missing and db is not None and conn is not None:
        covered = result.get("covered_policy_files")
        if covered is None and (verified := verified_policy_files(db, row)):
            covered = covered_policy_files(db, conn, row, verified)
        if covered:
            missing = conn.scalar(select(policy_attachment_missing(row["id"], covered)))
    reason = ""
    start = values.get("申报开始时间")
    deadline = values.get("申报截止时间")
    try:
        if start and date.fromisoformat(start).isoformat() != start:
            raise ValueError
        if deadline and deadline != "长期" and date.fromisoformat(deadline).isoformat() != deadline:
            raise ValueError
        if start and deadline and deadline != "长期" and start > deadline:
            reason = "申报开始日晚于截止日，两项日期冲突"
            raise ValueError
    except (ValueError, TypeError):
        status = "待确认"
        reason = reason or "申报日期格式无效"
    else:
        if start and today < start:
            status = "未开始"
        elif deadline == "长期":
            status = "长期受理"
        elif not deadline:
            collection_status = str(values.get("状态") or "").split(" · ")
            status = "已截止" if OFFICIAL_REGISTRATION_CLOSED in collection_status else "待确认"
            if status == "待确认":
                if "预测" in collection_status:
                    reason = "月历预测时间仅供参考，待发布正式通知"
                elif "全年申报" in collection_status:
                    reason = "全年分批受理，待确认具体批次日期"
                elif "益企活动" in collection_status:
                    reason = "月历未注明报名截止日，活动日期不作为报名截止日"
                elif "OCR申报日期冲突" in collection_status:
                    reason = "OCR 识别出多个不同的申报截止日，需核对原文"
                elif missing or re.search(r"见原发布页附件|（(?:二维码|小程序)）", values.get("政策附件") or ""):
                    reason = "附件或附件入口待核对，尚未确认截止日"
                elif "原文待核对" in (values.get("状态") or ""):
                    reason = "转载内容缺少可确认的截止日，原发布页待核对"
                elif any(word in (values.get("状态") or "") for word in ("待补全文", "OCR待核对")):
                    reason = "正文尚待补全或 OCR 核对，尚未确认截止日"
                elif start:
                    reason = "已取得申报开始日，尚未提取到截止日"
                elif period := re.search(r"报名时间：([^。；\n]{1,34}月[上中下]旬)(?:。|\n|$)", values.get("政策摘要") or ""):
                    reason = f"原文报名时间为{period[1]}，未明确具体截止日"
                elif relative := re.search(
                    r"(?:自|在)[^，。；\n]{1,28}(?:之日起|当月起)\s*\d+(?:个月|年)(?:（\d+个月）)?内(?:提出)?申请",
                    values.get("政策摘要") or "",
                ):
                    reason = f"按申请人实际日期计算，原文要求{relative[0]}"
                elif re.search(r"(?:申报|报名|受理)(?:时间|期限|安排).{0,12}(?:另行通知|另行公布|以.{0,10}通知为准)",
                               values.get("政策摘要") or ""):
                    reason = "原文说明申报时间另行公布或以单独通知为准"
                elif re.search(r"管理(?:暂行)?办法|实施意见|行动方案|实施细则|若干措施", values.get("政策名称") or ""):
                    reason = "办法、意见或方案中尚未提取到具体申报批次的截止日"
                else:
                    reason = "现有记录未提取到明确的申报截止日"
        elif today > deadline:
            status = "已截止"
        else:
            status = "申报中" if start else "未截止"
    notes = []
    if missing:
        notes.append("有附件未取得，请核对原始下载入口")
    if deadline and values.get("状态") == "政策申报 · 全年申报" and "申报截止时间" not in locked:
        notes.append("截止日来自全年申报月历，具体批次及期限请核对当期通知")
    peers = sorted(i for i in json.loads(result.pop("peer_ids", None) or "[]") if i != result.get("id"))
    if peers:
        notes.append("同名记录 " + "、".join(f"#{i}" for i in peers) + "，请核对批次、条件和原件")
    published = values.get("政策发布时间")
    if (isinstance(published, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", published)
            and isinstance(deadline, str) and deadline != "长期" and deadline and deadline < published):
        notes.append("截止日早于发布日期，请核对转载时间和原文")
    quotes = [f"{field}｜{item['来源']}｜{item['原句']}" for field, item in evidence.items()
              if values.get(field) == item["值"] and field not in locked]
    return result | {"values": values | {APPLICATION_STATUS: status, PENDING_REASON: reason,
                                         POLICY_REVIEW: "；".join(notes), POLICY_EVIDENCE: "\n".join(quotes)}}


def next_code(conn, kind):
    table = sequences
    stmt = insert(table).values(kind=kind, value=1).on_conflict_do_update(
        index_elements=["kind"], set_={"value": table.c.value + 1})
    number = conn.execute(stmt.returning(table.c.value)).scalar_one()
    while True:
        code = f"{SPECS[kind].prefix}{number:03d}"
        target = records[kind]
        if not conn.scalar(select(target.c.id).where(target.c.record_code == code)):
            return code
        number = conn.execute(stmt.returning(table.c.value)).scalar_one()


def re_cn_application(key):
    return re.fullmatch(r"patent:20\d{2}[12389]\d{7}", key)


def find_patent_number(conn, keys):
    table = records["patents"]
    filters = [table.c.unique_key.in_(keys), table.c.number_key.in_(keys)]
    for key in keys:
        if re_cn_application(key):
            filters.extend(col.like(key + "._") for col in (table.c.unique_key, table.c.number_key))
    filters.append(table.c.id.in_(select(patent_keys.c.record_id).where(patent_keys.c.key.in_(keys))))
    hits = conn.execute(select(table).where(or_(*filters)).limit(2)).mappings().all()
    if len(hits) > 1:
        raise Conflict("专利编号分别命中不同记录，请人工核对")
    if hits:
        return hits[0]


def find_patent(conn, keys, title, found=None):
    if hit := find_patent_number(conn, keys):
        if found and found["id"] != hit["id"]:
            raise Conflict("专利编号分别命中不同记录，请人工核对")
        return hit
    table = records["patents"]
    title_key = patent_key(title, "")
    number = table.c["values"]["专利号"].as_string()
    # A published application can have no grant number yet still have a distinct identity.
    candidates = select(table).where(table.c.unique_key == title_key, or_(number.is_(None), number == ""),
                                     blank_field(table, "申请号"), blank_field(table, "公开/公告号"))
    if not any(key.startswith("patent:") for key in keys):
        candidates = select(table).where(table.c["values"]["专利名称"].as_string() == title)
    hits = conn.execute(candidates.limit(2)).mappings().all()
    if len(hits) > 1:
        raise Conflict("专利名称匹配多条记录，请提供专利号码")
    return hits[0] if hits else found


def patent_source_lookup(conn, keys, number):
    stable_keys = tuple(key for key in keys if key.startswith("lens:"))
    stable = find_patent_number(conn, stable_keys) if stable_keys else None
    if stable is None:
        return keys, None
    record_id = stable["id"]
    revoked = set(conn.scalars(select(patent_revoked_keys.c.key).where(patent_revoked_keys.c.record_id == record_id)))
    allowed = set(patent_lookup_keys((stable["number_key"],)))
    if "专利号" in stable["locked_fields"] and number not in allowed:
        # Older libraries may already have a correction but no revocation history.
        # A different primary number does not authorize new aliases for a locked record.
        allowed.update(conn.scalars(select(patent_keys.c.key).where(patent_keys.c.record_id == record_id)))
        keys = tuple(key for key in keys if not key.startswith("patent:") or key in allowed)
    return tuple(key for key in keys if key not in revoked), stable


def find_paper(conn, table, entry_key, lookup, found):
    matches = {(key, record_id) for key, record_id in conn.execute(
        select(paper_keys).where(paper_keys.c.key.in_(lookup)).union_all(
            select(paper_doi_conflicts).where(paper_doi_conflicts.c.key.in_(lookup))))}
    if found:
        matches.add((doi_key(entry_key) or entry_key, found["id"]))
    stable_ids = {record_id for key, record_id in matches if not key.startswith("doi:")}
    if len(stable_ids) == 1 and any(key.startswith("doi:") for key, _ in matches):
        stable_id = next(iter(stable_ids))
        stable = (found if found and found["id"] == stable_id else
                  conn.execute(select(table).where(table.c.id == stable_id)).mappings().one())
        if "DOI/链接" in stable["locked_fields"]:
            canonical = doi_key(stable["values"].get("DOI/链接"))
            matches = {(key, record_id) for key, record_id in matches
                       if not key.startswith("doi:") or key == canonical}
            found = stable
    ids = {record_id for _, record_id in matches}
    if len(ids) > 1:
        raise Conflict("论文标识分别命中不同记录，请人工核对")
    if ids and (not found or found["id"] not in ids):
        return conn.execute(select(table).where(table.c.id == next(iter(ids)))).mappings().one()
    return found


def policy_attachment_match(conn, entry, values):
    """Only identify a new mirror with the same terms and multiple shared official files."""
    host = urlsplit(entry.url).hostname or ""
    if not host.endswith((".gov.cn", ".edu.cn")):
        return None
    urls = {item.url for item in entry.attachments if item.role == "policy_attachment"}
    if any(not (urlsplit(url).hostname or "").endswith(".gov.cn") for url in urls):
        return None
    if (len(urls) < 2 or not values.get("申报截止时间") or not values.get("发布部门")
            or len(values.get("政策摘要") or "") < 120 or not values.get("支持对象")):
        return None
    table = records["policies"]
    matching = (select(attachments.c.record_id).where(attachments.c.kind == "policies",
                attachments.c.role == "policy_attachment", attachments.c.source_url.in_(urls),
                attachments.c.fetch_status == "downloaded").group_by(attachments.c.record_id)
                .having(func.count(func.distinct(attachments.c.source_url)) == len(urls)))

    def terms(data):
        fields = ("政策名称", "政策类型", "政策摘要", "支持对象", "资助金额/力度", "申报开始时间", "申报截止时间", "所属区域")
        punctuation = str.maketrans("（）；，：", "();,:")
        return tuple((data.get(field) or "").translate(punctuation) for field in fields)

    matches = []
    for row in conn.execute(select(table).where(table.c.id.in_(matching),
                            table.c.source_id == "shanghai_policies")).mappings():
        prior = row["values"]
        old_host = urlsplit(row["source_url"]).hostname or ""
        if not (host.endswith(".gov.cn") and old_host.endswith(".edu.cn")
                or host.endswith(".edu.cn") and old_host.endswith(".gov.cn")):
            continue
        if terms(prior) != terms(values) or row["locked_fields"] or row["is_manual_locked"]:
            continue
        if (prior.get("来源") or "").startswith("企业服务云转载") or row["review_status"] != "pending":
            continue
        if (prior.get("发布部门") or "").removeprefix("上海市") != values["发布部门"].removeprefix("上海市"):
            continue
        try:
            delta = date.fromisoformat(prior["政策发布时间"]) - date.fromisoformat(values["政策发布时间"])
        except (KeyError, TypeError, ValueError):
            continue
        prior_urls = set(conn.scalars(select(attachments.c.source_url).where(
            attachments.c.kind == "policies", attachments.c.record_id == row["id"],
            attachments.c.role == "policy_attachment")))
        if abs(delta.days) <= 1 and prior_urls == urls:
            matches.append(row["id"])
    return matches[0] if len(matches) == 1 else None


def upsert_entry(conn, source_id, entry, *, return_id=False, prior_faculty=None, live_collection=False):
    spec, table = SPECS[entry.kind], records[entry.kind]
    values = clean_values(entry.kind, entry.values)
    if entry.kind == "patents" and values.get("法律状态") == "无效":
        # Only a live, exact Lens identity can retire an existing patent. Never match by title.
        if source_id == "ecnu_lens_patents" and live_collection:
            ids = tuple(key for key in entry.aliases if key.startswith("lens:"))
            existing = find_patent_number(conn, ids) if ids else None
            if (existing and existing["source_id"] == source_id and not existing["is_manual_locked"]
                    and not existing["locked_fields"] and existing["source_url"] == entry.url):
                delete_row(conn, "patents", existing)
                request_refresh(conn, retry=True)
        return ("skipped", None) if return_id else "skipped"
    if live_collection and entry.kind == "patents" and values.get("法律状态") != "授权":
        return ("skipped", None) if return_id else "skipped"
    preserve_policy_original = False
    if entry.kind == "patents":
        if "发明人" in values:
            values["发明人"] = clean_inventors(values["发明人"])
        for field in PATENT_TEXT_FIELDS:
            if field in values:
                values[field] = patent_text(values[field])
    if entry.kind == "papers":
        values.update(paper_text_changes(values))
        if source_id == CNKI_SOURCE and not values.get("第一作者") and (first := first_cnki_author(values.get("作者"))):
            values["第一作者"] = first
    if not values.get(spec.title):
        raise ValueError(f"缺少{spec.title}")
    if spec.code:
        values.pop(spec.code, None)
    lookup = (entry.key, *entry.aliases)
    aliases_table = {"papers": paper_keys, "patents": patent_keys, "policies": policy_keys}.get(entry.kind)
    stable_patent = None
    structured_patent = entry.kind == "patents" and (entry.patent_documents or any(
        entry.values.get(field) for field in PATENT_METADATA_FIELDS))
    application = application_key(entry) if structured_patent else None
    if entry.kind == "patents":
        primary = patent_record_number(values.get("专利号"))
        if structured_patent:
            lookup = (entry.key, primary, application, *(doc["normalized_key"] for doc in entry.patent_documents),
                      *(key for key in entry.aliases if key.startswith("lens:")))
        lookup, stable_patent = patent_source_lookup(conn, patent_lookup_keys(lookup),
                                                      primary)
        for field in PATENT_METADATA_FIELDS:
            values.pop(field, None)
    elif entry.kind == "papers":
        lookup = tuple(dict.fromkeys(doi_key(key) or key for key in lookup))
        if doi := doi_key(values.get("DOI/链接")):
            lookup = tuple(dict.fromkeys((*lookup, doi)))
    blocked = [tombstones.c.key.in_(lookup)]
    if entry.kind == "patents":
        blocked.extend(tombstones.c.key.like(key + "._") for key in lookup if re_cn_application(key))
    if conn.scalar(select(tombstones.c.key).where(tombstones.c.kind == entry.kind, or_(*blocked)).limit(1)):
        return ("skipped", None) if return_id else "skipped"
    if entry.kind == "faculty" and entry.faculty_supplement:
        result, record_id = supplement_faculty(conn, source_id, entry, values, prior_faculty)
        return (result, record_id) if return_id else result
    if entry.kind == "policies":
        conn.execute(delete(policy_keys).where(~policy_keys.c.record_id.in_(select(table.c.id))))
    fingerprint = digest([values, entry.url, entry.org_id, sorted(entry.org_ids or ()), entry.evidence_date])
    found = stable_patent or conn.execute(select(table).where(table.c.unique_key == entry.key)).mappings().one_or_none()
    if entry.kind == "patents":
        if source_id == "ecnu_kjc_transfer" and any(key.startswith("patent:") for key in lookup):
            # Never use a notice title to join otherwise unrelated applications.
            found = find_patent_number(conn, lookup)
        else:
            found = find_patent(conn, lookup, values[spec.title], found)
        if not found and suspect_fields(values):
            return ("skipped", None) if return_id else "skipped"
        if found:
            if entry.patent_application_number_derived and application_checksum_conflicts(conn, found, primary):
                # A computed digit cannot override an explicit source digit or become its alias.
                values.pop("专利号", None)
                lookup = tuple(key for key in lookup if key != primary)
            if application_checksum_conflicts(conn, found, application or primary):
                if stable_patent is None:
                    raise Conflict("来源申请号与已保存申请号的校验位冲突")
                return ("skipped", found["id"]) if return_id else "skipped"
            revoked = revoked_patent_numbers(conn, found["id"])
            lookup = tuple(key for key in lookup if key not in revoked)
            if revoked.intersection(patent_lookup_keys((patent_record_number(values.get("专利号")),))):
                values.pop("专利号", None)
    elif entry.kind == "papers":
        found = find_paper(conn, table, entry.key, lookup, found)
    elif entry.kind == "policies":
        ids = set(conn.scalars(select(policy_keys.c.record_id).where(policy_keys.c.key.in_(lookup))))
        ids.update(conn.scalars(select(table.c.id).where(table.c.unique_key.in_(lookup))))
        # Older disputed copies lack a cloud alias. Require the same code, dated issue and title.
        if not ids and not found and not entry.policy_reprint and entry.evidence_date:
            code = next((key.removeprefix("policy-cloud:") for key in lookup if key.startswith("policy-cloud:")), "")
            if code:
                page = CLOUD_POLICY_PREFIX + quote(code, safe="")
                # A second reprint can change the source URL while the initial key stays intact.
                matches = conn.execute(select(table.c.id, table.c["values"]).where(
                    table.c.unique_key.startswith("policy-reprint-conflict:" + CLOUD_POLICY_PREFIX),
                    table.c.source_url.startswith(CLOUD_POLICY_PREFIX),
                    or_(table.c.unique_key == f"policy-reprint-conflict:{page}", table.c.source_url == page),
                    table.c.evidence_date == entry.evidence_date)).mappings().all()
                if len(matches) == 1 and cloud_title_key(matches[0]["values"].get("政策名称") or "") == cloud_title_key(
                        values["政策名称"]):
                    ids.add(matches[0]["id"])
        if not ids and not entry.policy_reprint and source_id == "shanghai_policies":
            if mirror_id := policy_attachment_match(conn, entry, values):
                ids.add(mirror_id)
        if not found and entry.policy_reprint and entry.url.startswith(CLOUD_POLICY_PREFIX):
            disputed_key = f"policy-reprint-conflict:{entry.url}"
            alternate_key = {entry.url: disputed_key, disputed_key: entry.url}.get(entry.key)
            if alternate_key and values.get("政策摘要"):
                prior = conn.execute(select(table.c.id, table.c["values"]).where(
                    table.c.unique_key == alternate_key, table.c.source_url == entry.url,
                    table.c.evidence_date == entry.evidence_date)).mappings().one_or_none()
                if prior and all(prior["values"].get(field) == values.get(field) for field in ("政策名称", "政策摘要")):
                    ids.add(prior["id"])
        if len(ids) > 1:
            if entry.policy_document_update and found and found["id"] in ids:
                ids = {found["id"]}
            else:
                raise Conflict("政策来源标识对应多条旧记录，请先核对重复条目")
        if ids:
            found = conn.execute(select(table).where(table.c.id == ids.pop())).mappings().one()
    elif entry.kind == "companies" and not found and entry.key.startswith("name:"):
        matches = [row for row in conn.execute(select(table)).mappings()
                   if company_name_key(row["values"].get(spec.title)) == entry.key]
        if len(matches) > 1:
            raise Conflict("同名企业有多条记录，请核对统一社会信用代码")
        found = next(iter(matches), None)
    if source_id == "ecnu_crossref" and (entry.kind != "papers" or not found or found["is_manual_locked"]):
        return ("skipped", None) if return_id else "skipped"
    source_authors = {field: values[field] for field in AUTHOR_FIELDS if field in values} if entry.kind == "papers" else {}
    if entry.kind == "papers" and found:
        previous = found["values"]
        if source_id in {"ecnu_lens_scholar", "ecnu_crossref"}:
            abstract = values.get("技术摘要")
            if (abstract and not previous.get("技术摘要") and "技术摘要" not in found["locked_fields"]
                    and doi_key(previous.get("DOI/链接")) == doi_key(values.get("DOI/链接"))
                    and doi_key(values.get("DOI/链接"))):
                conn.execute(update(table).where(table.c.id == found["id"]).values(
                    values=previous | {"技术摘要": abstract}, updated_at=now()))
                result = "updated"
            else:
                result = "skipped"
            if entry.org_ids is not None and "@org_unit_id" not in found["locked_fields"]:
                if sync_paper_source_units(conn, found["id"], source_id, entry.org_ids):
                    conn.execute(update(table).where(table.c.id == found["id"]).values(updated_at=now()))
                    result = "updated"
            return (result, found["id"]) if return_id else result
        if not values.get("技术摘要") and previous.get("技术摘要"):
            values.pop("技术摘要", None)
        if any(values.get(field) for field in AUTHOR_FIELDS):
            linked = [(faculty_id, credited, name)
                      for _, faculty_id, credited, name in linked_author_names(conn, found["id"])]
            revisions, _ = author_name_updates(values, found["locked_fields"], linked)
            values.update(revisions)
    if entry.kind == "faculty" and found:
        if prior_faculty is not None:
            prior_faculty["detail"] = found["values"].get("研究方向详述")
        for field in FACULTY_DETAIL_FIELDS:
            if not values.get(field) and found["values"].get(field):
                values.pop(field, None)
        previous_note = found["values"].get("备注") or ""
        if values.get("备注") and any(line.startswith(("学部学科：", "学部内系所/学科：")) for line in previous_note.splitlines()):
            values["备注"] = append_notes(previous_note, values["备注"])
    if entry.kind == "companies":
        if found and found["evidence_date"] > entry.evidence_date:
            return ("skipped", found["id"]) if return_id else "skipped"
        if found and found["source_url"] != entry.url and values.get("技术特色") is None:
            values.pop("技术特色", None)
        values["采集日期"] = local_date()
    if entry.kind == "services":
        previous = found["values"] if found else {}
        values["上传时间"] = previous.get("上传时间") or (found["created_at"][:10] if found else local_date())
        values["更新时间"] = local_date()
        values["状态"] = previous.get("状态") or "有效"
    if entry.kind == "policies":
        previous = found["values"] if found else {}
        previous_is_reprint = bool(found and (urlsplit(found["source_url"]).hostname == "shpolicy.ssme.sh.gov.cn"
                                   or previous.get("来源") == INDUSTRY_ACCOUNT + WECHAT_ACCOUNT_SUFFIX
                                   or (previous.get("来源") or "").startswith(("企业服务云转载", "赛事平台转载"))))
        campus_copy = (found and (urlsplit(found["source_url"]).hostname or "").endswith(".gov.cn")
                       and (urlsplit(entry.url).hostname or "").endswith(".edu.cn"))
        preserve_policy_original = bool(
            found and (campus_copy or entry.policy_reprint or urlsplit(entry.url).hostname == "shpolicy.ssme.sh.gov.cn")
            and found["source_url"] and not previous_is_reprint
        )
        if preserve_policy_original:
            values = {key: value for key, value in values.items() if not previous.get(key)}
            deadline = previous.get("申报截止时间") or ""
            period = previous.get("_policy_evidence", {}).get("政策有效性", {})
            if previous.get("政策类型") == LEARNING_ACTIVITY:
                values.pop("政策有效性", None)
            elif (re.fullmatch(r"20\d{2}-\d{2}-\d{2}", deadline) and deadline < local_date()
                  and (not period or period["原句"].startswith("按申报截止日推定："))):
                values["政策有效性"] = "结束"
        elif found and entry.url != found["source_url"] and not (previous_is_reprint and not entry.policy_reprint):
            values = {key: value for key, value in values.items() if value or not previous.get(key)}
        values["上传时间"] = previous.get("上传时间") or (found["created_at"][:10] if found else local_date())
    source_url, org_id, evidence_date = entry.url, entry.org_id, entry.evidence_date
    if entry.kind == "policies" and entry.policy_evidence is not None:
        evidence = dict(previous.get("_policy_evidence", {}))
        for field in ("申报截止时间", "政策有效性", "资助金额/力度"):
            if field in values and field not in (found["locked_fields"] if found else ()):
                evidence.pop(field, None)
                item = entry.policy_evidence.get(field)
                if item and item["值"] == values[field]:
                    evidence[field] = item
        if evidence or "_policy_evidence" in previous:
            values["_policy_evidence"] = evidence
            fingerprint = digest([values, entry.url, entry.org_id, sorted(entry.org_ids or ()), entry.evidence_date])
    if preserve_policy_original:
        source_url, evidence_date = found["source_url"], found["evidence_date"]
        fingerprint = digest([found["values"] | values, source_url, entry.org_id, sorted(entry.org_ids or ()), evidence_date])
    if found and entry.kind == "projects" and source_id == "ecnu_kjc_transfer" and org_id is None:
        org_id = found["org_unit_id"]
    patent_basis = entry.org_unit_basis if org_id is not None else None
    patent_metadata, documents, document_keys = {}, [], set()
    if structured_patent:
        patent_metadata, documents, document_keys, _ = source_patent_metadata(
            conn, found, entry, source_id, allowed_keys=lookup)
    if entry.kind == "patents" and found:
        previous = found["values"]
        same_source = source_id == found["source_id"]
        if same_source and found["evidence_date"] > entry.evidence_date:
            # Keep the latest bibliographic record, but retain separately identified older documents.
            if structured_patent:
                save_patent_keys(conn, found["id"], document_keys | {key for key in lookup if key.startswith("lens:")})
            if entry.patent_documents and (patent_metadata or documents):
                conn.execute(update(table).where(table.c.id == found["id"]).values(
                    values=previous | patent_metadata, updated_at=now()))
                save_patent_documents(conn, found["id"], documents)
                return ("updated", found["id"]) if return_id else "updated"
            return ("skipped", found["id"]) if return_id else "skipped"
        values = {key: value for key, value in values.items() if value is not None or not previous.get(key)}
        protect_text(previous, values)
        if source_id == "ecnu_kjc_transfer":
            # A notice may supplement an identified record, never replace its bibliography.
            values = {k: v for k, v in values.items() if v and not previous.get(k)}
            source_url, source_id = found["source_url"], found["source_id"]
            if found["org_unit_id"] is not None:
                org_id, patent_basis = found["org_unit_id"], found["org_unit_basis"]
            evidence_date = found["evidence_date"]
        elif source_id == "ecnu_lens_patents" and not same_source:
            # Keep the school notice as primary evidence while allowing Lens to fill gaps.
            old = previous.get("专利号") or ""
            upgrade = (re.fullmatch(r"[0-9]{12}", old) and not found["is_manual_locked"]
                       and (values.get("专利号") or "").startswith("ZL" + old + "."))
            values = {key: value for key, value in values.items()
                      if not previous.get(key) or key in {"授权年份", "法律状态", "技术领域关键词"}
                      or (key == "专利号" and upgrade)}
            for key in ("授权年份", "法律状态", "技术领域关键词"):
                if values.get(key) is None:
                    values.pop(key, None)
            source_url, source_id, evidence_date = found["source_url"] or source_url, found["source_id"] or source_id, found["evidence_date"]
        if ("@org_unit_id" in found["locked_fields"] or org_id is None or
                patent_basis == "inferred" and found["org_unit_basis"] in {"source", "manual", "legacy"}):
            org_id, patent_basis = found["org_unit_id"], found["org_unit_basis"]
        if source_id == "ecnu_kjc_transfer" and previous.get("法律状态") == "无效" and values.get("法律状态") == "授权":
            if conn.scalar(select(patent_keys.c.key).where(patent_keys.c.record_id == found["id"],
                                                          patent_keys.c.key.like("lens:%")).limit(1)):
                values.pop("法律状态")
        if found["is_manual_locked"] or "专利号" in found["locked_fields"]:
            values.pop("专利号", None)
        if previous.get("专利号") and values.get("专利号"):
            old_key = patent_key("", previous["专利号"])
            new_key = patent_key("", values["专利号"])
            if ((old_key != new_key and ("." in old_key or "." not in new_key))
                    or (str(previous["专利号"]).upper().startswith("ZL")
                        and not str(values["专利号"]).upper().startswith("ZL"))):
                values.pop("专利号")
    values.update(patent_metadata)
    if entry.kind == "patents" and found:
        locked = set(found["locked_fields"])
        merged = found["values"] | {key: value for key, value in values.items() if key not in locked}
        patent_unchanged = (merged == found["values"] and
                            (source_url == found["source_url"] or "@source_url" in locked) and
                            (org_id == found["org_unit_id"] or "@org_unit_id" in locked) and
                            evidence_date == found["evidence_date"] and source_id == found["source_id"] and
                            patent_basis == found["org_unit_basis"])
    else:
        patent_unchanged = False
    if found and ((entry.kind != "patents" and found["content_hash"] == fingerprint) or patent_unchanged):
        result, record_id = "skipped", found["id"]
    elif found:
        locked = set(found["locked_fields"])
        revisions = {key: value for key, value in values.items() if key not in locked}
        patent_columns = {}
        if entry.kind == "patents":
            patent_columns = dict(org_unit_basis=patent_basis,
                number_key=patent_record_number((found["values"] | revisions).get("专利号")))
        conn.execute(update(table).where(table.c.id == found["id"]).values(
            values=found["values"] | revisions, content_hash=fingerprint,
            source_url=found["source_url"] if "@source_url" in locked else source_url,
            source_id=source_id or found["source_id"],
            org_unit_id=found["org_unit_id"] if "@org_unit_id" in locked else org_id,
            evidence_date=evidence_date, updated_at=now(), **patent_columns))
        result, record_id = "updated", found["id"]
    else:
        code = next_code(conn, entry.kind) if spec.code else None
        if code is not None:
            values[spec.code] = code
        stamp = now()
        patent_columns = {}
        if entry.kind == "patents":
            patent_columns = dict(org_unit_basis=patent_basis, number_key=patent_record_number(values.get("专利号")))
        record_id = conn.execute(insert(table).values(unique_key=entry.key, values=values, record_code=code,
            org_unit_id=entry.org_id, evidence_date=entry.evidence_date, content_hash=fingerprint,
            source_id=source_id, source_url=entry.url, created_at=stamp, updated_at=stamp,
            **patent_columns)).inserted_primary_key[0]
        result = "inserted"
    if source_authors:
        remember_source_authors(conn, record_id, source_authors)
    if documents:
        save_patent_documents(conn, record_id, documents)
        if result == "skipped":
            conn.execute(update(table).where(table.c.id == record_id).values(updated_at=now()))
            result = "updated"
    if aliases_table is not None:
        if structured_patent:
            primary_keys = set(patent_lookup_keys((patent_record_number(values.get("专利号")),)))
            aliases = document_keys | {key for key in lookup if key in primary_keys or key.startswith("lens:")}
        else:
            aliases = lookup if entry.kind == "patents" else tuple(doi_key(key) or key for key in entry.aliases)
        if entry.kind == "papers" and (doi := doi_key(values.get("DOI/链接"))):
            aliases = tuple(dict.fromkeys((*aliases, doi)))
        for alias in aliases:
            if preserve_policy_original and alias.startswith(("policy-body:", "policy-doc:")):
                continue
            if (entry.kind == "papers" and found and alias.startswith("doi:") and
                    "DOI/链接" in found["locked_fields"] and alias != doi_key(found["values"].get("DOI/链接"))):
                continue
            if not alias.startswith("title:"):
                conn.execute(insert(aliases_table).values(key=alias, record_id=record_id).on_conflict_do_nothing())
    if entry.kind == "papers" and entry.org_ids is not None and not (
            found and "@org_unit_id" in found["locked_fields"]):
        if sync_paper_source_units(conn, record_id, source_id, entry.org_ids) and result == "skipped":
            conn.execute(update(table).where(table.c.id == record_id).values(updated_at=now()))
            result = "updated"
    return (result, record_id) if return_id else result


def sync_paper_source_units(conn, record_id, source_id, unit_ids):
    desired = set(unit_ids)
    if source_id is None:
        if not desired:
            return False
        added = conn.execute(insert(paper_org).on_conflict_do_nothing(),
                             [{"paper_id": record_id, "unit_id": unit_id, "basis": "legacy"}
                              for unit_id in sorted(desired)])
        return added.rowcount > 0
    evidence = paper_org_sources
    scope = (evidence.c.paper_id == record_id, evidence.c.source_id == source_id)
    prior = set(conn.scalars(select(evidence.c.unit_id).where(*scope)))
    if prior == desired:
        return False
    if removed := prior - desired:
        conn.execute(delete(evidence).where(*scope, evidence.c.unit_id.in_(removed)))
        still_supported = select(evidence.c.unit_id).where(evidence.c.paper_id == record_id)
        conn.execute(delete(paper_org).where(paper_org.c.paper_id == record_id, paper_org.c.basis == "source",
                                             paper_org.c.unit_id.in_(removed), paper_org.c.unit_id.not_in(still_supported)))
    if added := desired - prior:
        conn.execute(insert(evidence), [{"paper_id": record_id, "source_id": source_id, "unit_id": unit_id}
                                        for unit_id in sorted(added)])
        conn.execute(insert(paper_org).on_conflict_do_update(index_elements=["paper_id", "unit_id"],
                     set_={"basis": "source"}, where=paper_org.c.basis != "manual"),
                     [{"paper_id": record_id, "unit_id": unit_id, "basis": "source"} for unit_id in sorted(added)])
    return True


def backfill_patent_fields(conn, record_id, entry, source_id):
    table = records["patents"]
    found = conn.execute(select(table).where(table.c.id == record_id)).mappings().one()
    patch, documents, keys, reasons = source_patent_metadata(conn, found, entry, source_id)
    if patch or documents:
        save_patent_documents(conn, record_id, documents)
        save_patent_keys(conn, record_id, keys | {key for key in entry.aliases if key.startswith("lens:")})
        conn.execute(update(table).where(table.c.id == record_id).values(
            values=found["values"] | patch, updated_at=now()))
    return {"updated": bool(patch or documents), "skipped": bool(reasons), "reasons": reasons}


def unit_links(conn, rows):
    grouped = {row["id"]: {row["org_unit_id"]} if row["org_unit_id"] else set() for row in rows}
    for paper_id, unit_id in conn.execute(select(paper_org.c.paper_id, paper_org.c.unit_id)
            .where(paper_org.c.paper_id.in_(grouped)).order_by(paper_org.c.unit_id)):
        grouped[paper_id].add(unit_id)
    for row in rows:
        row["org_unit_ids"] = sorted(grouped[row["id"]])
    return rows


def save_record(db, kind, record_id, body):
    with db.write() as conn:
        row = write_record(conn, kind, record_id, body)
        if kind == "policies":
            table = records[kind]
            row = dict(conn.execute(policy_archive_status(select(table).where(table.c.id == row["id"]))).mappings().one())
        return row


def manual_patent_change(conn, found, values, merged):
    old = found["values"] if found else {}
    record_id = found["id"] if found else None
    locked = set(found["locked_fields"] if found else ())
    changed = {field for field in (*PATENT_NUMBER_FIELDS, "公开/公告日")
               if field in values and old.get(field) != merged.get(field)}
    if not changed:
        return set(), set(), None

    def keys_for(data, names):
        return set(patent_lookup_keys(tuple(patent_record_number(data.get(field)) for field in names)))

    old_primary = keys_for(old, ("专利号",))
    revoked_primary = old_primary - keys_for(merged, ("专利号",)) if "专利号" in changed else set()
    if "专利号" not in changed and "专利号" not in locked and not str(old.get("专利号")).upper().startswith("ZL"):
        mirrored = next((field for field in ("申请号", "公开/公告号")
                         if field in changed and old_primary.intersection(keys_for(old, (field,)))), None)
        if mirrored:
            merged["专利号"] = merged.get(mirrored)
            changed.add("专利号")
            revoked_primary = old_primary - keys_for(merged, ("专利号",))

    if revoked_primary:
        for field, dated in (("申请号", "申请日"), ("公开/公告号", "公开/公告日")):
            if field not in changed and field in locked and keys_for(old, (field,)) & revoked_primary:
                raise Conflict(f"{field}已锁定，请同时核对并修改关联号码")
            if field not in changed and field not in locked and keys_for(old, (field,)) & revoked_primary:
                merged[field] = None
                if dated not in locked and (dated not in values or values[dated] == old.get(dated)):
                    merged[dated] = None

    primary_parts = application_parts(merged.get("专利号"))
    app_parts = application_parts(merged.get("申请号"))
    if (primary_parts and app_parts and primary_parts[1] == app_parts[1]
            and primary_parts[2] and app_parts[2] and primary_parts[2] != app_parts[2]):
        raise Conflict("专利号和申请号的校验位不一致，请同时核对")

    if "申请号" in changed and "申请日" not in values:
        if old.get("申请号") and not keys_for(old, ("申请号",)).intersection(keys_for(merged, ("申请号",))):
            if "申请日" in locked:
                raise Conflict("申请号已变更，请同时确认人工锁定的申请日")
            merged["申请日"] = None

    doc = (publication_document(merged.get("公开/公告号"), pub_date=merged.get("公开/公告日"))
           if changed & {"公开/公告号", "公开/公告日"} else None)
    old_doc = publication_document(old.get("公开/公告号")) if "公开/公告号" in changed else None
    if old_doc and doc and old_doc["full_number"] == doc["full_number"]:
        old_doc = None
    if old_doc and "公开/公告日" not in values:
        if "公开/公告日" in locked:
            raise Conflict("公开/公告号已变更，请同时确认人工锁定的公开/公告日")
        merged["公开/公告日"] = None
        if doc:
            doc["pub_date"] = ""

    removed = set()
    remaining = []
    if found:
        documents = patent_publications.c
        discard = documents.normalized_key.in_(revoked_primary)
        if old_doc:
            discard = or_(discard, documents.full_number == old_doc["full_number"])
        removed = set(conn.scalars(delete(patent_publications).where(documents.patent_id == record_id, discard)
                                   .returning(documents.normalized_key)))
        remaining = list(conn.execute(select(patent_publications).where(
            documents.patent_id == record_id)).mappings())
        if doc:
            previous_document = next((item for item in remaining if item["full_number"] == doc["full_number"]), None)
            if previous_document:
                doc["stage"] = previous_document["stage"]
        if (removed and "公开/公告号" not in changed and "公开/公告号" not in locked
                and not merged.get("公开/公告号") and remaining):
            for field, value in publication_summary(remaining).items():
                if field not in locked and (field not in values or values[field] == old.get(field)):
                    merged[field] = value or None

    kept = keys_for(merged, PATENT_NUMBER_FIELDS) | {item["normalized_key"] for item in remaining}
    revoked = revoked_primary | ((removed | keys_for(old, changed & set(PATENT_NUMBER_FIELDS))) - kept)
    if old_doc:
        revoked.add(document_revocation(old_doc))
    new_keys = keys_for(merged, changed & set(PATENT_NUMBER_FIELDS))
    if doc:
        new_keys.update((doc["normalized_key"], document_revocation(doc)))
    new_keys -= revoked
    for key in new_keys:
        if key.startswith("patent:") and (hit := find_patent_number(conn, patent_lookup_keys((key,)))) and hit["id"] != record_id:
            raise Conflict("专利号码已关联另一条记录")
    return revoked, new_keys, doc


def write_record(conn, kind, record_id, body, *, import_key=None):
    spec, table = SPECS[kind], records[kind]
    values = clean_values(kind, body.values, validate=True)
    found = (conn.execute(select(table).where(table.c.id == record_id)).mappings().one_or_none()
             if record_id is not None else None)
    if record_id is not None and not found:
        raise NotFound("记录不存在")
    if found and body.expected_updated_at and body.expected_updated_at != found["updated_at"]:
        raise Conflict("记录已有更新，请重新打开后编辑")
    old = found["values"] if found else {}
    merged = old | values
    if not merged.get(spec.title):
        raise ValueError(f"请填写{spec.title}")
    if kind == "services" and "章节" in values:
        merged["章节数"] = len(merged["章节"])
        values["章节数"] = merged["章节数"]
    supplied = body.model_fields_set
    source_url = body.source_url or "" if "source_url" in supplied else found["source_url"] if found else ""
    unit_id = body.org_unit_id if "org_unit_id" in supplied else found["org_unit_id"] if found else None
    edit_paper_units = kind == "papers" and bool({"org_unit_id", "org_unit_ids"} & supplied)
    paper_units = list(dict.fromkeys(body.org_unit_ids or [])) if "org_unit_ids" in supplied else ([unit_id] if unit_id else [])
    requested_units = paper_units if edit_paper_units else (
        [unit_id] if "org_unit_id" in supplied and unit_id is not None else [])
    if requested_units and set(requested_units) != set(conn.scalars(select(org.c.id).where(
            org.c.id.in_(requested_units), org.c.archived.is_(False)))):
        raise ValueError("院系不存在")
    if edit_paper_units and import_key is None:
        unit_id = None
    review = body.review_status or (found["review_status"] if found else "pending")
    if review not in REVIEW:
        raise ValueError("审核状态无效")
    old_doi = None
    if kind == "papers" and "DOI/链接" in values:
        doi = doi_key(merged.get("DOI/链接"))
        old_doi = doi_key(old.get("DOI/链接"))
        owners = set(conn.scalars(select(paper_keys.c.record_id).where(paper_keys.c.key == doi))) if doi else set()
        if doi:
            owners.update(conn.scalars(select(paper_doi_conflicts.c.record_id).where(paper_doi_conflicts.c.key == doi)))
            owners.update(conn.scalars(select(table.c.id).where(table.c.unique_key == doi)))
        if owners - {record_id}:
            raise Conflict("该 DOI 已关联另一条论文")
    else:
        doi = None
    number = None
    revoked_numbers, new_number_keys, manual_document = set(), set(), None
    if kind == "patents":
        revoked_numbers, new_number_keys, manual_document = manual_patent_change(conn, found, values, merged)
        number = patent_record_number(merged.get("专利号"))
        if "专利号" in values and number:
            hit = find_patent_number(conn, patent_lookup_keys((number,)))
            if hit and hit["id"] != record_id:
                raise Conflict("专利号码已关联另一条记录")
    code = merged.get(spec.code) if spec.code else None
    if spec.code:
        if not code:
            code = found["record_code"] if found else next_code(conn, kind)
        code = str(code)
        existing = conn.scalar(select(table.c.id).where(table.c.record_code == code))
        if existing and existing != record_id:
            raise Conflict(f"{spec.code}已存在")
        merged[spec.code] = code
    locked = set(found["locked_fields"] if found else ())
    locked.update(key for key in values if merged.get(key) != old.get(key))
    if kind == "policies" and found and "发布部门" in values and not values["发布部门"]:
        if record_view(kind, found)["values"].get("发布部门"):
            locked.add("发布部门")
    if found:
        if found["source_url"] != source_url:
            locked.add("@source_url")
        if found["org_unit_id"] != unit_id:
            locked.add("@org_unit_id")
    if edit_paper_units or import_key and "org_unit_id" in supplied:
        locked.add("@org_unit_id")
    stamp = now()
    row = dict(values=merged, review_status=review, source_url=source_url, org_unit_id=unit_id,
               record_code=code, is_manual_locked=bool(locked), locked_fields=sorted(locked), updated_at=stamp)
    if kind == "patents":
        row["number_key"] = number
        row["org_unit_basis"] = ((None if unit_id is None else "manual") if "org_unit_id" in supplied
                                 else found["org_unit_basis"] if found else None)
    if found:
        if old_doi and old_doi != doi:
            old_keys = [key for key in conn.scalars(select(paper_keys.c.key).where(paper_keys.c.record_id == record_id,
                                                                                   paper_keys.c.key.like("doi:%")))
                        if key == old_doi or doi_key("https://doi.org/" + key.removeprefix("doi:")) == old_doi]
            conn.execute(delete(paper_keys).where(paper_keys.c.record_id == record_id, paper_keys.c.key.in_(old_keys)))
            conn.execute(delete(paper_doi_conflicts).where(paper_doi_conflicts.c.record_id == record_id,
                                                          paper_doi_conflicts.c.key == old_doi))
            if found["unique_key"] in old_keys or doi_key(found["unique_key"]) == old_doi:
                row["unique_key"] = f"manual:{uuid4().hex}"
        if revoked_numbers:
            conn.execute(delete(patent_keys).where(patent_keys.c.record_id == record_id,
                                                  patent_keys.c.key.in_(revoked_numbers)))
            conn.execute(insert(patent_revoked_keys).on_conflict_do_nothing(),
                         [{"record_id": record_id, "key": key} for key in sorted(revoked_numbers)])
            if found["unique_key"] in revoked_numbers:
                row["unique_key"] = f"manual:{uuid4().hex}"
        conn.execute(update(table).where(table.c.id == record_id).values(**row))
    else:
        record_id = conn.execute(insert(table).values(**row, unique_key=import_key or f"manual:{uuid4().hex}",
                     content_hash=digest(merged), created_at=stamp)).inserted_primary_key[0]
    if doi:
        conn.execute(insert(paper_keys).values(key=doi, record_id=record_id).on_conflict_do_nothing())
    if new_number_keys:
        conn.execute(delete(patent_revoked_keys).where(patent_revoked_keys.c.record_id == record_id,
                                                       patent_revoked_keys.c.key.in_(new_number_keys)))
        save_patent_keys(conn, record_id, {key for key in new_number_keys if key.startswith("patent:")})
    if manual_document:
        save_patent_documents(conn, record_id, [manual_document | {"source_id": "manual"}])
    if edit_paper_units:
        if import_key is None:
            conn.execute(delete(paper_org).where(paper_org.c.paper_id == record_id))
        if paper_units:
            conn.execute(insert(paper_org).on_conflict_do_update(index_elements=["paper_id", "unit_id"],
                                                                set_={"basis": "manual"}),
                         [{"paper_id": record_id, "unit_id": unit, "basis": "manual"} for unit in paper_units])
    if kind in RESEARCH_INPUTS and (
            found is None or edit_paper_units or found["org_unit_id"] != unit_id or found["source_url"] != source_url
            or kind == "patents" and found["org_unit_basis"] != row["org_unit_basis"]
            or research_inputs_changed(kind, old, merged)):
        request_refresh(conn, retry=True)
    result = dict(conn.execute(select(table).where(table.c.id == record_id)).mappings().one())
    return unit_links(conn, [result])[0] if kind == "papers" else result


def doi_key(value):
    if not isinstance(value, str):
        return None
    value = value.strip()
    if value.lower().startswith(("https://", "http://")):
        try:
            url = urlsplit(value)
            if url.hostname not in {"doi.org", "dx.doi.org"}:
                return None
            value = unquote(url.path.removeprefix("/"))
        except ValueError:
            return None
    value = value.casefold().removeprefix("doi:").strip()
    return f"doi:{value}" if value.startswith("10.") and "/" in value else None


def patent_record_number(value):
    key = patent_key("", value)
    return key if key.startswith("patent:") else None


def blank_field(table, field):
    return func.trim(func.coalesce(func.json_extract(table.c["values"], f'$."{field}"'), ""),
                     " \t\r\n\u3000") == ""


def faculty_filters(unit_scope, profile_state):
    if unit_scope not in UNIT_SCOPES or profile_state not in PROFILE_STATES:
        raise ValueError("无法识别师资院系范围或画像状态")
    table = records["faculty"]
    filters = []
    if unit_scope == "academic":
        filters.append(table.c.org_unit_id.in_(select(org.c.id).where(
            org.c.type.in_(("学部", "书院", "学院", "系", "研究机构")), ~org.c.archived)))
    if profile_state != "all":
        bare = and_(*(blank_field(table, field) for field in FACULTY_DETAIL_FIELDS))
        filters.append(~bare if profile_state == "complete" else bare)
        if profile_state in {"bare_with_outputs", "bare_no_outputs"}:
            self_profile = faculty_person_profiles.alias()
            member = faculty_person_profiles.alias()
            siblings = select(member.c.faculty_id).join(self_profile, member.c.person_id == self_profile.c.person_id
                ).where(self_profile.c.faculty_id == table.c.id).correlate(table)
            def has_outputs(link):
                query = select(1).where(or_(link.c.faculty_id == table.c.id, link.c.faculty_id.in_(siblings)))
                if link is paper_faculty:
                    query = query.where(link.c.evidence != UNIQUE_SCHOOL_NAME)
                return query.exists()

            outputs = or_(has_outputs(paper_faculty), has_outputs(patent_faculty))
            filters.append(outputs if profile_state == "bare_with_outputs" else ~outputs)
    return filters


def paper_core_problem_conditions():
    table = records["papers"]
    empty = blank_field(table, "解决的核心问题")
    no_abstract = blank_field(table, "技术摘要")
    return {"filled": ~empty, "pending": and_(empty, ~no_abstract), "no_abstract": and_(empty, no_abstract)}


def record_year(table):
    field = next((field for kind, field in YEAR_FIELDS.items() if table is records[kind]), None)
    if field is None:
        raise ValueError("年份筛选和排序仅适用于论文和专利")
    raw = func.trim(cast(func.json_extract(table.c["values"], f'$."{field}"'), String))
    return case((raw.op("GLOB")("[0-9][0-9][0-9][0-9]"), cast(raw, Integer)))


def ambiguous_research_links(table):
    if table is records["papers"]:
        links, work_id = paper_faculty, paper_faculty.c.paper_id
    elif table is records["patents"]:
        links, work_id = patent_faculty, patent_faculty.c.patent_id
    else:
        raise ValueError("关联核对仅适用于论文和专利")
    faculty, people = records["faculty"], faculty_person_profiles
    name = func.lower(func.trim(faculty.c["values"]["姓名"].as_string(), " \t\r\n\u3000"))
    person = func.coalesce(people.c.person_id, -faculty.c.id)
    active = (select(faculty.c.id, name.label("name"), person.label("person"))
              .select_from(faculty.outerjoin(org, faculty.c.org_unit_id == org.c.id)
                           .outerjoin(people, people.c.faculty_id == faculty.c.id))
              .where(org.c.archived.is_not(True)).cte("named_faculty", nesting=True))
    namesakes = (select(active.c.name).where(active.c.name != "").group_by(active.c.name)
                 .having(func.count(active.c.person.distinct()) >= 2))
    profile_ids = select(active.c.id).where(active.c.name.in_(namesakes))
    candidates = select(work_id).where(links.c.faculty_id.in_(profile_ids), links.c.evidence.not_in(
        ("manual", "orcid", "email", "profile_doi", "author_id", "profile_title")))
    return table.c.id.in_(candidates)


def patent_number_search(table, number):
    visible = [func.upper(func.replace(func.coalesce(table.c["values"][field].as_string(), ""), " ", ""))
               for field in PATENT_NUMBER_FIELDS]

    def allowed(*keys):
        return ~table.c.id.in_(select(patent_revoked_keys.c.record_id).where(patent_revoked_keys.c.key.in_(keys)))

    if parsed := application_parts(number):
        stem, checksum = parsed.groups()
        bare = [stem, "CN" + stem, "ZL" + stem]
        key = "patent:" + stem
        aliases = select(patent_keys.c.record_id)
        foreign = table.c.id.in_(aliases.where(or_(patent_keys.c.key.like("patent:__" + stem),
                                                  patent_keys.c.key.like("patent:__" + stem + "._"))))
        domestic = or_(*(column.in_(bare[1:]) for column in visible),
                       table.c.id.in_(aliases.where(or_(patent_keys.c.key == key,
                                                        patent_keys.c.key.like(key + "._")))))
        country_match = or_(~foreign, domestic)
        same_stem = [column.like(base + "._") for column in visible for base in bare]
        if checksum:
            known = [base + "." + checksum for base in bare]
            conflicting = [and_(column.like(base + "._"), column.not_in(known))
                           for column in visible for base in bare]
            conflict_aliases = aliases.where(patent_keys.c.key.like(key + "._"),
                                             patent_keys.c.key != key + "." + checksum)
            exact = [column.in_(known) for column in visible]
            exact.append(table.c.id.in_(aliases.where(patent_keys.c.key == key + "." + checksum)))
            fallback = [column.in_(bare) for column in visible]
            fallback.append(table.c.id.in_(aliases.where(patent_keys.c.key == key)))
            return and_(country_match, allowed(key, key + "." + checksum), or_(*exact, *fallback),
                        ~or_(*conflicting, table.c.id.in_(conflict_aliases)))
        return and_(country_match, allowed(key), or_(*(column.in_(bare) for column in visible), *same_stem,
                                      table.c.id.in_(aliases.where(or_(patent_keys.c.key == key,
                                                                      patent_keys.c.key.like(key + "._"))))))
    if parsed := PUBLICATION_NUMBER.fullmatch(number):
        country, doc_number, kind = parsed.groups()
        documents = patent_publications.c
        document_matches = [documents.doc_number == doc_number]
        if country:
            document_matches.append(documents.jurisdiction == country)
        if kind:
            document_matches.append(documents.kind_code == kind)
        key = patent_key("", (country or "") + doc_number)
        display_allowed = allowed(key, "patent-document:" + number)
        conditions = [table.c.id.in_(select(documents.patent_id).where(*document_matches)),
                      and_(display_allowed, or_(*(column == number for column in visible)))]
        if not country and not kind:
            conditions.append(and_(allowed(key), table.c.id.in_(select(patent_keys.c.record_id).where(
                patent_keys.c.key == key))))
        return or_(*conditions)
    if re.fullmatch(r"(?:CN|ZL)?\d{8}\.[0-9X]", number):
        bare = patent_number_text(number).removeprefix("CN").removeprefix("ZL")
        key = patent_key("", bare)
        return and_(allowed(key), or_(*(column.in_((bare, "CN" + bare, "ZL" + bare)) for column in visible),
                                      table.c.id.in_(select(patent_keys.c.record_id).where(patent_keys.c.key == key))))


def record_filters(table, query, review, *, unit_scope="all", profile_state="all", core_problem_state="all",
                   year_from=None, year_to=None, link_review="all"):
    filters = []
    if query:
        values = func.json_tree(table.c["values"]).table_valued("type", "atom").alias()
        value_match = select(1).select_from(values).where(values.c.type.in_(("text", "integer", "real")),
                    cast(values.c.atom, String).contains(query, autoescape=True)).correlate(table).exists()
        text_match = or_(value_match, table.c.record_code.contains(query, autoescape=True))
        numbers = patent_search_numbers(query) if table is records["patents"] else ()
        checks = [condition for number in numbers if (condition := patent_number_search(table, number)) is not None]
        exact_number = len(numbers) == 1 and patent_number_text(query) == numbers[0]
        if not checks or not exact_number:
            checks.append(text_match)
        else:
            checks.append(func.upper(table.c.record_code) == numbers[0])
            if numbers[0].isdigit():
                key = patent_key("", numbers[0])
                revoked = select(patent_revoked_keys.c.record_id).where(patent_revoked_keys.c.key == key)
                checks.append(and_(text_match, ~table.c.id.in_(revoked)))
        filters.append(or_(*checks))
    if review:
        filters.append(table.c.review_status == review)
    if unit_scope != "all" or profile_state != "all":
        if table is not records["faculty"]:
            raise ValueError("院系范围和画像状态仅用于师资")
        filters.extend(faculty_filters(unit_scope, profile_state))
    if core_problem_state != "all":
        if table is not records["papers"]:
            raise ValueError("核心问题状态仅用于论文")
        states = paper_core_problem_conditions()
        if core_problem_state not in states:
            raise ValueError("无法识别核心问题状态")
        filters.append(states[core_problem_state])
    if link_review == "ambiguous":
        filters.append(ambiguous_research_links(table))
    elif table is records["patents"] and link_review in {"legacy", "unlinked"}:
        linked = select(patent_faculty.c.patent_id)
        if link_review == "legacy":
            filters.append(table.c.id.in_(linked.where(patent_faculty.c.evidence.startswith("legacy:"))))
        else:
            filters.append(~table.c.id.in_(linked))
    elif link_review != "all":
        raise ValueError("无法识别关联核对条件")
    if year_from is not None or year_to is not None:
        year = record_year(table)
        if any(value is not None and not 1600 <= value <= 2200 for value in (year_from, year_to)):
            raise ValueError("年份须在 1600–2200 之间")
        if year_from is not None and year_to is not None and year_from > year_to:
            raise ValueError("起始年份不能晚于截止年份")
        if year_from is not None:
            filters.append(year >= year_from)
        if year_to is not None:
            filters.append(year <= year_to)
    return filters


def research_platform_query():
    papers, patents = records["papers"], records["patents"]
    return select(org.c.id).where(~org.c.archived, org.c.faculty_url == "", or_(
        org.c.type == "研究机构", and_(org.c.type == "直属单位", or_(
            select(1).where(paper_org.c.unit_id == org.c.id).exists(),
            select(1).where(papers.c.org_unit_id == org.c.id).exists(),
            select(1).where(patents.c.org_unit_id == org.c.id).exists(),
        )),
    ))


def research_platform_units(db):
    with db.engine.connect() as conn:
        return set(conn.scalars(research_platform_query()))


def platform_scholars(unit_ids):
    patents = records["patents"]
    linked = select(paper_faculty.c.faculty_id).join_from(paper_faculty, paper_org,
        paper_faculty.c.paper_id == paper_org.c.paper_id).where(
            paper_org.c.unit_id.in_(unit_ids), paper_faculty.c.evidence != UNIQUE_SCHOOL_NAME).union(
        select(patent_faculty.c.faculty_id).join(patents, patents.c.id == patent_faculty.c.patent_id)
        .where(patents.c.org_unit_id.in_(unit_ids))).subquery()
    faculty, people = records["faculty"], faculty_person_profiles
    return (select(func.min(faculty.c.id)).join_from(linked, faculty, faculty.c.id == linked.c.faculty_id)
            .join(org, org.c.id == faculty.c.org_unit_id).outerjoin(people, people.c.faculty_id == faculty.c.id)
            .where(~org.c.archived).group_by(func.coalesce(people.c.person_id, -faculty.c.id)))


def resolve_record_unit_ids(conn, unit_id):
    rows = conn.execute(select(org.c.id, org.c.parent_id).where(~org.c.archived)).mappings()
    return descendants(list(rows), unit_id)


def unit_record_filter(conn, kind, unit_id, *, unit_ids=None):
    if kind not in UNIT_RECORD_KINDS:
        raise ValueError("所属院系筛选仅适用于师资、专利、论文和学院项目")
    if unit_ids is None:
        unit_ids = resolve_record_unit_ids(conn, unit_id)
    table = records[kind]
    match = table.c.org_unit_id.in_(unit_ids)
    if kind == "papers":
        affiliations = select(paper_org.c.paper_id).where(paper_org.c.unit_id.in_(unit_ids))
        match = or_(match, table.c.id.in_(affiliations))
    if (kind == "faculty" and unit_ids
            and conn.scalar(research_platform_query().where(org.c.id == unit_id)) is not None
            and conn.scalar(select(1).where(match).limit(1)) is None):
        return table.c.id.in_(platform_scholars(unit_ids)), True
    return match, False


def unit_record_counts(db, unit_id):
    with db.engine.connect() as conn:
        conn.exec_driver_sql("BEGIN")
        unit_ids = resolve_record_unit_ids(conn, unit_id)
        if not unit_ids:
            raise NotFound("院系不存在")
        counts = {}
        for kind in UNIT_RECORD_KINDS:
            match, _ = unit_record_filter(conn, kind, unit_id, unit_ids=unit_ids)
            counts[kind] = conn.scalar(select(func.count()).select_from(records[kind]).where(match))
        return counts


def list_records(db, kind, *, query="", review=None, unit_id=None, limit=25, offset=0,
                 unit_scope="all", profile_state="all", core_problem_state="all", after_id=None,
                 year_from=None, year_to=None, sort="updated_desc", link_review="all"):
    table = records[kind]
    filters = record_filters(table, query, review, unit_scope=unit_scope, profile_state=profile_state,
                             core_problem_state=core_problem_state, year_from=year_from, year_to=year_to,
                             link_review=link_review)
    if sort not in RECORD_SORTS:
        raise ValueError("无法识别排序方式")
    year = record_year(table) if sort != "updated_desc" else None
    order = (table.c.updated_at.desc(), table.c.id.desc())
    if year is not None:
        order = ((year.desc() if sort == "year_desc" else year.asc()).nulls_last(), *order)
    with db.engine.connect() as conn:
        conn.exec_driver_sql("BEGIN")
        aggregated = False
        if unit_id is not None:
            match, aggregated = unit_record_filter(conn, kind, unit_id)
            filters.append(match)
        if after_id is not None:
            columns = (table.c.updated_at,) if year is None else (table.c.updated_at, year)
            cursor = conn.execute(select(*columns).where(table.c.id == after_id)).one_or_none()
            if cursor is None:
                raise NotFound("当前记录已删除，请刷新列表")
            stamp = cursor[0]
            older = or_(table.c.updated_at < stamp, and_(table.c.updated_at == stamp, table.c.id < after_id))
            if year is not None:
                cursor_year = cursor[1]
                if cursor_year is None:
                    older = and_(year.is_(None), older)
                else:
                    later_year = year < cursor_year if sort == "year_desc" else year > cursor_year
                    older = or_(later_year, year.is_(None), and_(year == cursor_year, older))
            filters.append(older)
        if query:
            # Compute the count in the same pass over the matching IDs. Only hydrate a page.
            page = select(table.c.id, func.count().over()).where(*filters).order_by(*order).offset(offset).limit(limit)
            matches = conn.execute(page).all()
            total = matches[0][1] if matches else (
                conn.scalar(select(func.count()).select_from(table).where(*filters)) if offset else 0)
            filters = [table.c.id.in_([row[0] for row in matches])]
            offset = 0
        else:
            total = conn.scalar(select(func.count()).select_from(table).where(*filters))
        statement = select(table).where(*filters).order_by(*order).offset(offset).limit(limit)
        if kind == "policies":
            statement = policy_archive_status(statement)
        as_of = local_date() if kind == "policies" else None
        rows = [record_view(kind, row, as_of=as_of, db=db, conn=conn) for row in conn.execute(statement).mappings()]
        result = {"total": total, "items": unit_links(conn, rows) if kind == "papers" else rows}
        return result | {"platform_scholars": True} if aggregated else result


def check_bulk_targets(targets, rows):
    expected = {row["id"]: (row["created_at"], row["updated_at"]) for row in targets}
    if len(expected) != len(targets):
        raise ValueError("选中的记录 ID 重复")
    found = {ident: (created, updated) for ident, created, updated in rows}
    stale = [str(ident) for ident, version in expected.items() if found.get(ident) != version]
    if stale:
        display = "、".join(stale[:15])
        raise Conflict(f"{len(stale)} 条选择已失效（ID {display}），请刷新列表后重新选择")


def batch_review(db, kind, target, *, ids=None, targets=None, query="", review=None, unit_scope="all", profile_state="all",
                 core_problem_state="all", unit_id=None, year_from=None, year_to=None, link_review="all"):
    table = records[kind]
    if targets is not None:
        ids = [row["id"] for row in targets]
    if ids is not None:
        filters = [table.c.id.in_(ids), *record_filters(table, "", None, year_from=year_from,
                                                      year_to=year_to, link_review=link_review)]
    else:
        filters = record_filters(table, query, review, unit_scope=unit_scope, profile_state=profile_state,
                                 core_problem_state=core_problem_state, year_from=year_from, year_to=year_to,
                                 link_review=link_review)
    with db.write() as conn:
        if unit_id is not None:
            match, _ = unit_record_filter(conn, kind, unit_id)
            filters.append(match)
        if targets is not None:
            rows = conn.execute(select(table.c.id, table.c.created_at, table.c.updated_at).where(table.c.id.in_(ids)))
            check_bulk_targets(targets, rows)
        result = conn.execute(update(table).where(table.c.review_status != target, *filters).values(
            review_status=target, updated_at=now()))
        return result.rowcount


def delete_record(db, kind, record_id, expected, *, block_recrawl=True):
    table = records[kind]
    with db.write() as conn:
        row = conn.execute(select(table).where(table.c.id == record_id)).mappings().one_or_none()
        if row is None:
            raise NotFound("记录不存在")
        if expected and expected != row["updated_at"]:
            raise Conflict("记录已有更新，请重新打开后删除")
        delete_row(conn, kind, row, block_recrawl=block_recrawl)
        if kind in RESEARCH_INPUTS:
            request_refresh(conn, retry=True)


def delete_row(conn, kind, row, *, block_recrawl=True):
    table, record_id = records[kind], row["id"]
    keys = [row["unique_key"]]
    if block_recrawl and kind == "policies":
        keys.extend(conn.scalars(select(policy_keys.c.key).where(policy_keys.c.record_id == record_id)))
    if block_recrawl and kind == "patents":
        keys.extend(conn.scalars(select(patent_keys.c.key).where(patent_keys.c.record_id == record_id)))
        keys.extend(patent_lookup_keys((row["number_key"],)))
    if block_recrawl and kind == "companies":
        name_key = company_name_key(row["values"].get("企业名称"))
        other_names = conn.scalars(select(table.c["values"]["企业名称"].as_string()).where(table.c.id != record_id))
        if all(company_name_key(name) != name_key for name in other_names):
            keys.append(name_key)
    if kind == "papers":
        if block_recrawl:
            keys.extend(conn.scalars(select(paper_keys.c.key).where(paper_keys.c.record_id == record_id)))
        conn.execute(delete(paper_keys).where(paper_keys.c.record_id == record_id))
        conn.execute(delete(paper_org).where(paper_org.c.paper_id == record_id))
    if block_recrawl:
        conn.execute(insert(tombstones).on_conflict_do_nothing(),
                     [{"kind": kind, "key": key, "record_key": row["unique_key"]} for key in set(keys)])
    if kind in ("papers", "patents"):
        conn.execute(delete(research_link_overrides).where(
            research_link_overrides.c.target_kind == kind, research_link_overrides.c.record_id == record_id))
    conn.execute(delete(attachments).where(attachments.c.kind == kind, attachments.c.record_id == record_id))
    conn.execute(delete(table).where(table.c.id == record_id))


def list_tombstones(db, kind=None):
    query = select(tombstones).order_by(tombstones.c.kind, tombstones.c.key)
    if kind:
        query = query.where(tombstones.c.kind == kind)
    with db.engine.connect() as conn:
        return [dict(row) for row in conn.execute(query).mappings()]


def restore_tombstone(db, kind, key):
    with db.write() as conn:
        row = conn.execute(select(tombstones.c.record_key).where(
            tombstones.c.kind == kind, tombstones.c.key == key)).one_or_none()
        if row is None:
            raise NotFound("找不到指定的采集拦截标记")
        matches = tombstones.c.key == key
        if row.record_key:
            matches = or_(matches, tombstones.c.record_key == row.record_key)
        restored = conn.execute(delete(tombstones).where(tombstones.c.kind == kind, matches)).rowcount
        if kind == "faculty" and row.record_key and row.record_key != key:
            request_refresh(conn, retry=True)
        return restored


def units(db, include_archived=False):
    query = select(org).order_by(org.c.id)
    if not include_archived:
        query = query.where(org.c.archived.is_(False))
    with db.engine.connect() as conn:
        return [dict(row) for row in conn.execute(query).mappings()]


def descendants(rows, unit_id, *, respect_enabled=False):
    pending, found = [unit_id], set()
    by_id = {row["id"]: row for row in rows}
    children = {}
    for row in rows:
        children.setdefault(row["parent_id"], []).append(row["id"])
    while pending:
        target = pending.pop()
        node = by_id.get(target)
        if not node or target in found or respect_enabled and not node["enabled"]:
            continue
        found.add(target)
        pending.extend(children.get(target, ()))
    return found


def sync_units(db, data, guard=None):
    data = tuple(data)
    with db.write() as conn:
        if guard:
            guard(conn)
        lookup = {row["unit_key"]: row for row in conn.execute(select(org)).mappings()}
        assigned = {lookup[item.key]["id"] for item in data if item.key in lookup}
        by_parent_name = defaultdict(dict)
        for row in lookup.values():
            by_parent_name[row["parent_id"], norm(row["name"])][row["id"]] = row
        changed = False
        for item in data:
            parent = lookup.get(item.parent_key)
            if item.parent_key and (parent is None or parent["archived"]):
                continue
            parent_id = parent["id"] if parent else None
            identity = (parent_id, norm(item.name))
            old = lookup.get(item.key)
            if old is None:
                candidates = [row for row in by_parent_name[identity].values() if row["id"] not in assigned]
                active = [row for row in candidates if not row["archived"]]
                if by_parent_name[identity] and all(row["archived"] for row in by_parent_name[identity].values()):
                    continue
                candidates = active or candidates
                if len(candidates) == 1:
                    old = candidates[0]
            if old and (old["manual"] or old["archived"]):
                lookup[item.key] = old
                assigned.add(old["id"])
                continue
            row = dict(name=item.name, type=item.type, parent_id=parent_id,
                       website_url=item.website_url or (old["website_url"] if old else ""),
                       faculty_url=item.faculty_url or (old["faculty_url"] if old else ""))
            if old:
                unit_id = old["id"]
                if any(old[key] != value for key, value in row.items()):
                    conn.execute(update(org).where(org.c.id == unit_id).values(**row))
                    changed = True
                by_parent_name[old["parent_id"], norm(old["name"])].pop(unit_id, None)
            else:
                unit_id = conn.execute(insert(org).values(**row, unit_key=item.key)).inserted_primary_key[0]
                changed = True
            lookup[item.key] = row | {"id": unit_id, "manual": False, "archived": False}
            assigned.add(unit_id)
            by_parent_name[identity][unit_id] = lookup[item.key]
        if changed:
            request_refresh(conn)
