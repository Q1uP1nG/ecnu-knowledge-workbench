import hashlib
import json
import re
from collections import Counter
from pathlib import Path
from urllib.parse import urlsplit

from sqlalchemy import select, update

from .collectors.faculty import (balanced_brackets, clean_faculty_keywords, is_generated_research_detail,
                                 is_research_keyword, split_keyword_terms)
from sqlalchemy.dialects.sqlite import insert
from .school_data_backfill import ensure_idle
from .db import digest, faculty_keyword_states, now, records, request_refresh
from .enrich import FACULTY_DETAIL, FACULTY_KEYWORDS, enrichment_blocked
from .faculty_keyword_model import serialize_keyword_terms
from .store import research_inputs_changed


MODEL = "deepseek-flash"
SETTINGS = {"thinking": {"type": "disabled"}, "temperature": 0, "max_tokens": 900}


def json_file(path, *, digest=None):
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise ValueError(f"无法读取 {path.name}：{exc.strerror}") from exc
    if digest is not None and hashlib.sha256(raw).hexdigest() != digest:
        raise ValueError(f"{path.name} 的 SHA-256 与汇总不符")
    try:
        return json.loads(raw) if digest is None else [json.loads(line) for line in raw.split(b"\n") if line.strip()]
    except (UnicodeError, ValueError) as exc:
        raise ValueError(f"{path.name} 的 JSON 格式不正确") from exc


def index_records(items, label):
    records_by_id, codes = {}, set()
    for item in items:
        if not isinstance(item, dict):
            raise ValueError(f"{label} 的记录格式不正确")
        record_id, code = item.get("id"), item.get("code")
        if (type(record_id) is not int or record_id < 1 or not isinstance(code, str) or not code
                or code != code.strip() or code in codes or record_id in records_by_id):
            raise ValueError(f"{label} 存在无效或重复的记录标识")
        codes.add(code)
        records_by_id[record_id] = item
    return records_by_id


def serialize_terms(accepted, source):
    terms = []
    for item in accepted:
        if not isinstance(item, dict):
            return None
        term, evidence = item.get("term"), item.get("evidence")
        if not isinstance(term, str) or not isinstance(evidence, str):
            return None
        term, evidence = term.strip(), evidence.strip()
        if (not 2 <= len(term) <= 60 or not evidence or term not in evidence or evidence not in source
                or balanced_brackets(term) != term):
            return None
        if is_research_keyword(term):
            terms.append(term)
    return serialize_keyword_terms(terms)


def load_keyword_results(directory):
    directory = Path(directory)
    summary = json_file(directory / "summary.json")
    if not isinstance(summary, dict) or summary.get("model") != MODEL or summary.get("settings") != SETTINGS:
        raise ValueError("汇总应来自 DeepSeek Flash 非思考模式")
    checksums = (summary.get("input_sha256"), summary.get("results_sha256"))
    if any(not isinstance(key, str) or not re.fullmatch(r"[a-f0-9]{64}", key) for key in checksums):
        raise ValueError("汇总缺少输入或输出的有效 SHA-256")
    inputs = index_records(json_file(directory / "inputs.jsonl", digest=checksums[0]), "inputs.jsonl")
    results = index_records(json_file(directory / "results.jsonl", digest=checksums[1]), "results.jsonl")
    counts = summary.get("counts")
    expected = (summary.get("rows"), summary.get("completed"), counts.get("eligible") if isinstance(counts, dict) else None)
    if (any(type(x) is not int or x != len(inputs) for x in expected) or inputs.keys() != results.keys()):
        raise ValueError("清单未完成或输入与结果的记录标识不一致")

    statuses = Counter()
    prepared = {}
    for record_id, source in inputs.items():
        if (not isinstance(source.get("updated_at"), str) or not source["updated_at"]
                or not isinstance(source.get("source"), str) or not source["source"].strip()
                or type(source.get("truncated")) is not bool or "old_keywords" not in source
                or (source["old_keywords"] is not None and not isinstance(source["old_keywords"], str))):
            raise ValueError(f"输入缺少必要字段或字段类型不正确：{source['code']}")
        result = results[record_id]
        if result["code"] != source["code"] or result.get("group") != "nothink":
            raise ValueError(f"结果的记录编号或生成模式不符：{source['code']}")
        accepted, error = result.get("accepted", []), result.get("error")
        if (not isinstance(accepted, list) or len(accepted) > 12
                or (error is not None and (not isinstance(error, str) or not error))
                or (result.get("model") != MODEL and (not error or result.get("model") is not None))
                or (not error and result.get("finish_reason") != "stop") or (error and accepted)):
            raise ValueError(f"结果状态或候选词结构不正确：{source['code']}")
        statuses[error or ("usable" if accepted else "empty")] += 1
        candidate = serialize_terms(accepted, source["source"]) if accepted else None
        skip = "model_error" if error else "invalid_evidence_or_term" if accepted and not candidate else "empty"
        prepared[record_id] = (source, candidate, skip)
    if dict(statuses) != summary.get("statuses"):
        raise ValueError("结果状态汇总与逐条文件不符")
    return prepared


def plan_keyword_import(conn, prepared):
    table = records["faculty"]
    columns = (table.c.id, table.c.record_code, table.c.source_url, table.c["values"], table.c.updated_at,
               table.c.locked_fields, enrichment_blocked("faculty", table).label("blocked"))
    live = {row["id"]: row for row in conn.execute(select(*columns)).mappings()}
    reasons = Counter()
    changes = []
    for record_id, (source, candidate, skip) in prepared.items():
        row = live.get(record_id)
        if candidate is None:
            reasons[skip] += 1
            continue
        if row is None or row["record_code"] != source["code"]:
            reasons["identity_conflict"] += 1
            continue
        if row["blocked"] or FACULTY_KEYWORDS in row["locked_fields"]:
            reasons["blocked" if row["blocked"] else "locked"] += 1
            continue
        values = row["values"]
        candidate = clean_faculty_keywords(candidate, values.get("姓名"), model_output=True)
        if not candidate:
            reasons["no_research_topics"] += 1
            continue
        current = values.get(FACULTY_KEYWORDS)
        if current == candidate:
            reasons["unchanged"] += 1
            continue
        if row["updated_at"] != source["updated_at"] or current != source["old_keywords"]:
            # Earlier imports wrapped terms containing separators. Recognize
            # the old serialization on replay without rewriting stored data.
            previous = [part[1:-1] if part.startswith("（") and part.endswith("）")
                        and len(list(split_keyword_terms(part[1:-1]))) > 1 else part
                        for part in split_keyword_terms(current or "")]
            equivalent = ",".join(previous) == " ".join(candidate.split())
            reasons["unchanged" if equivalent else "snapshot_conflict"] += 1
            continue
        if source["truncated"]:
            reasons["truncated"] += 1
            continue
        host = urlsplit(row["source_url"] or "").hostname or ""
        detail = str(values.get(FACULTY_DETAIL) or "").strip()
        if not (host == "ecnu.edu.cn" or host.endswith(".ecnu.edu.cn")) or not detail or is_generated_research_detail(detail):
            reasons["ineligible"] += 1
            continue
        proposed = values | {FACULTY_KEYWORDS: candidate}
        if research_inputs_changed("faculty", values, proposed):
            changes.append((record_id, proposed))
    conflict_count = reasons["identity_conflict"] + reasons["snapshot_conflict"]
    unchanged = reasons["unchanged"]
    return changes, {"total": len(prepared), "updated": len(changes), "unchanged": unchanged,
                     "conflicts": conflict_count, "skipped": sum(reasons.values()) - conflict_count - unchanged,
                     "reasons": dict(reasons),
                     "research_refresh": {"status": "would_enqueue" if changes else "unchanged"}}


def apply_faculty_keyword_results(db, directory, *, dry_run=False):
    prepared = load_keyword_results(directory)
    if dry_run:
        with db.preview_copy(require_existing=True) as preview, preview.engine.connect() as conn:
            _, result = plan_keyword_import(conn, prepared)
        return {"dry_run": True, "backup": None, **result}
    if not db.path.is_file():
        raise ValueError("数据库文件不存在")
    table = records["faculty"]
    backup = None
    with db.write() as conn:
        ensure_idle(conn)
        changes, result = plan_keyword_import(conn, prepared)
        if changes:
            backup = db.backup_existing("before-faculty-keyword-results")
            stamp = now()
            for record_id, values in changes:
                conn.execute(update(table).where(table.c.id == record_id).values(values=values, updated_at=stamp))
                state = dict(completed_hash=digest(values.get(FACULTY_DETAIL) or ""), pending=False)
                conn.execute(insert(faculty_keyword_states).values(faculty_id=record_id, **state)
                             .on_conflict_do_update(index_elements=["faculty_id"], set_=state))
            request_refresh(conn, retry=True)
            result["research_refresh"] = {"status": "pending"}
    return {"dry_run": False, "backup": str(backup) if backup else None, **result}
