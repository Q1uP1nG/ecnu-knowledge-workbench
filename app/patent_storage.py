from sqlalchemy import case, select
from sqlalchemy.dialects.sqlite import insert

from .db import patent_keys, patent_publications, patent_revoked_keys
from .patent_documents import publication_summary
from .patent_identity import application_parts, patent_key, patent_lookup_keys


PATENT_METADATA_FIELDS = ("申请号", "申请日", "公开/公告号", "公开/公告日")
DOCUMENT_ID = ("patent_id", "jurisdiction", "doc_number", "kind_code")


def patent_detail(conn, row):
    documents = patent_publications
    order = case((documents.c.stage == "grant_announcement", 0),
                 (documents.c.stage == "application_publication", 1), else_=2)
    details = conn.execute(select(documents).where(documents.c.patent_id == row["id"])
                           .order_by(documents.c.pub_date.desc(), order, documents.c.full_number)).mappings()
    return dict(row) | {"publications": [dict(item) for item in details]}


def document_revocation(document):
    return "patent-document:" + document["full_number"]


def revoked_patent_numbers(conn, record_id):
    return set(conn.scalars(select(patent_revoked_keys.c.key).where(patent_revoked_keys.c.record_id == record_id)))


def document_identity(document):
    return tuple(document[field] for field in DOCUMENT_ID[1:])


def application_key(entry):
    value = entry.values.get("申请号")
    if not value:
        return None
    if entry.patent_application_number_derived:
        return patent_key("", value.split(".", 1)[0])
    country = entry.patent_application_jurisdiction
    if country not in ("", "CN") and str(value)[0].isdigit():
        value = country + str(value)
    return patent_key("", value)


def application_checksum_conflicts(conn, row, key):
    if not row or not key or not (number := application_parts(key.removeprefix("patent:"))) or not number[2]:
        return False
    stem, check = number.groups()
    for field in ("申请号", "专利号"):
        stored = application_parts(row["values"].get(field))
        if stored and stored[1] == stem and stored[2] and stored[2] != check:
            return True
    return conn.scalar(select(patent_keys.c.key).where(
        patent_keys.c.record_id == row["id"], patent_keys.c.key.like("patent:" + stem + "._"),
        patent_keys.c.key != key).limit(1)) is not None


def source_patent_metadata(conn, found, entry, source_id, allowed_keys=None):
    previous = found["values"] if found else {}
    locked = set(found["locked_fields"] if found else ())
    record_id = found["id"] if found else None
    revoked = revoked_patent_numbers(conn, record_id) if found else set()
    incoming_primary = patent_key("", entry.values.get("专利号"))
    if allowed_keys is None and found and "专利号" in locked:
        compatible = patent_lookup_keys((found["number_key"],))
        if incoming_primary not in compatible:
            allowed_keys = set(compatible) | set(conn.scalars(select(patent_keys.c.key).where(
                patent_keys.c.record_id == record_id)))
    if allowed_keys is not None:
        allowed_keys = set(allowed_keys)

    app = entry.values.get("申请号")
    app_key = application_key(entry)
    source_key = patent_key("", app) if app else None
    reasons = set()
    if application_checksum_conflicts(conn, found, source_key):
        reason = "来源申请号与已保存申请号的校验位冲突"
        if not entry.patent_application_number_derived:
            return {}, [], set(), [reason]
        reasons.add(reason)
        app = app_key = None
    proposed_keys = {doc["normalized_key"] for doc in entry.patent_documents}
    proposed_keys.update(patent_lookup_keys((app_key,)))
    owned_elsewhere = set()
    if found and proposed_keys:
        owned_elsewhere = {key for key, owner in conn.execute(select(patent_keys.c.key, patent_keys.c.record_id)
                          .where(patent_keys.c.key.in_(proposed_keys))) if owner != record_id}
    def permitted(key, equivalents):
        if revoked.intersection(equivalents):
            reasons.add("编号已由人工撤销")
        elif owned_elsewhere.intersection(equivalents):
            reasons.add("编号已归属其他记录")
        elif allowed_keys is not None and key not in allowed_keys:
            reasons.add("编号受专利主号锁限制")
        else:
            return True
        return False

    existing = {}
    if found:
        existing = {document_identity(doc): dict(doc) for doc in conn.execute(select(patent_publications)
                    .where(patent_publications.c.patent_id == record_id)).mappings()}
    changes = []
    keys = set()
    for raw in entry.patent_documents:
        key = raw["normalized_key"]
        if not permitted(key, (key, document_revocation(raw))):
            continue
        identity = document_identity(raw)
        before = existing.get(identity)
        if before is None:
            document = raw | {"source_id": source_id}
        else:
            # A second source can fill an absent date or resolve an unclassified document.
            date_locked = before["source_id"] == "manual" or (
                "公开/公告日" in locked and before["full_number"] == previous.get("公开/公告号"))
            document = before | {"pub_date": before["pub_date"] if date_locked else before["pub_date"] or raw["pub_date"],
                                 "stage": raw["stage"] if before["stage"] == "publication" else before["stage"]}
        if document != before:
            changes.append(document)
            existing[identity] = document
        keys.add(key)

    patch = {}

    def assign(name, value):
        if not value or previous.get(name) == value:
            return
        if name in locked:
            reasons.add("字段已人工锁定：" + name)
        else:
            patch[name] = value

    if app and permitted(app_key, patent_lookup_keys((app_key, source_key))):
        old_app = previous.get("申请号")
        old_key = patent_key("", old_app)
        old_parts, parts = application_parts(old_app), application_parts(app)
        if not old_app or old_key == source_key or old_app == app:
            if not old_app:
                assign("申请号", app)
            compatible = True
        elif old_parts and parts and old_parts[1] == parts[1] and not old_parts[2] and parts[2]:
            assign("申请号", app)
            compatible = True
        else:
            compatible = bool(old_parts and parts and old_parts[1] == parts[1] and not parts[2])
            if not compatible:
                reasons.add("来源申请号与已保存申请号冲突")
        if compatible:
            if not previous.get("申请日"):
                assign("申请日", entry.values.get("申请日"))
            if old_app or "申请号" not in locked:
                keys.update(patent_lookup_keys((app_key,)))
    elif not entry.values.get("申请号") and keys and not previous.get("申请日"):
        assign("申请日", entry.values.get("申请日"))

    if existing:
        summary = publication_summary(existing.values())
        preferred = summary["公开/公告号"]
        assign("公开/公告号", preferred)
        visible = patch.get("公开/公告号") or previous.get("公开/公告号")
        if visible == preferred:
            assign("公开/公告日", summary["公开/公告日"])
            if patch.get("公开/公告号") and not summary["公开/公告日"] and "公开/公告日" not in locked:
                patch["公开/公告日"] = None

    return patch, changes, keys, sorted(reasons)


def save_patent_documents(conn, record_id, documents):
    for document in documents:
        row = document | {"patent_id": record_id}
        conn.execute(insert(patent_publications).values(row).on_conflict_do_update(
            index_elements=DOCUMENT_ID,
            set_={key: row[key] for key in ("stage", "pub_date", "source_id")}))


def save_patent_keys(conn, record_id, keys):
    for key in sorted(keys):
        conn.execute(insert(patent_keys).values(key=key, record_id=record_id).on_conflict_do_nothing())
