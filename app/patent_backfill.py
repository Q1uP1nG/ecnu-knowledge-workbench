import gzip
import zlib
import json
from collections import defaultdict
from types import SimpleNamespace

from sqlalchemy import and_, or_, select

from .collectors.lens_patents import SOURCE_ID as LENS, LensPatentCollector
from .collectors.notices import article_lines
from .collectors.transfer import TransferCollector, notice_fields
from .db import patent_keys, patent_revoked_keys, records, snapshots
from .patent_identity import patent_key, patent_lookup_keys
from .patent_storage import PATENT_METADATA_FIELDS
from .store import Entry, backfill_patent_fields


TRANSFER = "ecnu_kjc_transfer"


def snapshot_rows(conn):
    relevant = or_(
        and_(snapshots.c.source_id == LENS, snapshots.c.content_type.startswith("application/json")),
        and_(snapshots.c.source_id == TRANSFER, snapshots.c.content_type.startswith("text/html")),
    )
    return conn.execute(select(snapshots.c.id, snapshots.c.source_id, snapshots.c.url, snapshots.c.content_gzip)
                        .where(snapshots.c.http_status == 200, relevant)
                        .order_by(snapshots.c.source_id == LENS, snapshots.c.last_seen_at.desc(),
                                  snapshots.c.id.desc()))


def transfer_entries(collector, url, raw):
    _, article, _, _ = collector.parts(url, raw, "")
    items, _ = notice_fields(article, article_lines(article))
    for item in items:
        if not item.get("name"):
            continue
        number, fields, documents = collector.patent_identifiers(item)
        if not (any(fields.values()) or documents):
            continue
        aliases = tuple(doc["normalized_key"] for doc in documents)
        values = fields | {"专利名称": item["name"], "专利号": number}
        yield Entry("patents", patent_key(item["name"], number), values, url, aliases=aliases,
                    patent_documents=documents)


def lens_entries(raw):
    page = json.loads(raw)
    if not isinstance(page, dict) or not isinstance(page.get("data"), list):
        raise ValueError("无法识别 Lens 快照的结果列表")
    for position, work in enumerate(page["data"], 1):
        try:
            if not isinstance(work, dict):
                raise ValueError("无法识别 Lens 快照中的专利")
            yield LensPatentCollector.patent_entry(work), ""
        except ValueError as exc:
            yield None, f"第 {position} 条：{exc}"


def match_snapshot(entry, source_id, rows, key_owners, revoked_owners, titles_at_url):
    keys = patent_lookup_keys((entry.key, *entry.aliases))
    stable = set().union(*(key_owners[key] for key in keys if key.startswith("lens:")))
    if len(stable) == 1:
        return next(iter(stable)), (), ""
    if stable:
        return None, stable, "来源记录 ID 对应多件专利"
    owners = set().union(*(key_owners[key] for key in keys if not key.startswith("title:")))
    revoked = set().union(*(revoked_owners[key] for key in keys))
    if revoked:
        return None, owners | revoked, "无可确认的来源记录 ID，快照含已撤销编号"
    if len(owners) > 1:
        return None, owners, "快照编号对应多件专利"
    if source_id == LENS:
        return (next(iter(owners)), (), "") if owners else (None, (), "")

    # A notice URL may list several inventions. Title fallback is limited to that
    # notice and to records whose primary number is still empty.
    title_key = patent_key(entry.values.get("专利名称", ""), "")
    same_notice = titles_at_url.get((entry.url, title_key), set())
    if len(same_notice) > 1 or owners and same_notice and owners != same_notice:
        return None, owners | same_notice, "公示条目与现有编号指向不同专利"
    candidates = owners or {record_id for record_id in same_notice if not rows[record_id]["number_key"]}
    return (next(iter(candidates)), (), "") if candidates else (None, (), "")


def apply_backfill(db):
    db.initialize()
    table = records["patents"]
    collector = TransferCollector(SimpleNamespace(db=db, config=db.config["sources"][TRANSFER], options={}))
    with db.write() as conn:
        rows = {row["id"]: row for row in conn.execute(select(table).order_by(table.c.id)).mappings()}
        key_owners, revoked_owners = defaultdict(set), defaultdict(set)
        titles_at_url = defaultdict(set)
        transfer_urls = set()
        for record_id, row in rows.items():
            for key in patent_lookup_keys((row["unique_key"], row["number_key"])):
                key_owners[key].add(record_id)
            if row["source_id"] == TRANSFER and row["source_url"]:
                transfer_urls.add(row["source_url"])
                title_key = patent_key(row["values"].get("专利名称", ""), "")
                titles_at_url[row["source_url"], title_key].add(record_id)
        for alias_table, index in ((patent_keys, key_owners), (patent_revoked_keys, revoked_owners)):
            for key, record_id in conn.execute(select(alias_table.c.key, alias_table.c.record_id)):
                index[key].add(record_id)

        evidenced, updated = set(), set()
        blocked = defaultdict(set)
        snapshot_errors = []
        unmatched = 0
        for snapshot_id, source_id, url, compressed in snapshot_rows(conn):
            snapshot_info = {"snapshot_id": snapshot_id, "source_id": source_id}
            try:
                raw = gzip.decompress(compressed)
                if source_id == LENS:
                    entries = list(lens_entries(raw))
                else:
                    entries = [(entry, "") for entry in transfer_entries(collector, url, raw)]
            except (OSError, EOFError, ValueError, zlib.error) as exc:
                if source_id == LENS or url in transfer_urls:
                    snapshot_errors.append(snapshot_info | {"reason": str(exc)})
                continue
            for entry, reason in entries:
                if entry is None:
                    snapshot_errors.append(snapshot_info | {"reason": reason})
                    continue
                if entry.values.get("法律状态") == "无效":
                    continue
                record_id, ambiguous, reason = match_snapshot(entry, source_id, rows, key_owners,
                                                              revoked_owners, titles_at_url)
                if record_id is None:
                    unmatched += 1
                    for candidate in ambiguous:
                        blocked[candidate].add(reason)
                    continue
                if not (any(entry.values.get(key) for key in PATENT_METADATA_FIELDS) or entry.patent_documents):
                    continue
                evidenced.add(record_id)
                result = backfill_patent_fields(conn, record_id, entry, source_id)
                if result["updated"]:
                    updated.add(record_id)
                    for key in conn.scalars(select(patent_keys.c.key).where(patent_keys.c.record_id == record_id)):
                        key_owners[key].add(record_id)
                if result["skipped"]:
                    blocked[record_id].update(result.get("reasons") or ("人工锁或编号冲突",))

    missing = sorted(rows.keys() - evidenced - blocked.keys())
    return {
        "total": len(rows),
        "updated": len(updated),
        "missing_evidence": len(missing),
        "blocked_or_conflict": len(blocked),
        "unmatched_snapshot_entries": unmatched,
        "anomalies": {
            "missing_evidence": [rows[record_id]["record_code"] or record_id for record_id in missing],
            "blocked_or_conflict": [{"record_code": rows[record_id]["record_code"] or record_id,
                                      "reasons": sorted(reasons)} for record_id, reasons in sorted(blocked.items())],
            "snapshot_errors": snapshot_errors,
        },
    }


def backfill_patents(db, *, dry_run=False):
    if dry_run:
        with db.preview_copy(require_existing=True) as preview:
            return {"dry_run": True, **apply_backfill(preview)}
    if not db.path.is_file():
        raise ValueError("数据库文件不存在")
    return {"dry_run": False, **apply_backfill(db)}
