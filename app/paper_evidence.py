import gzip
import json
import logging
import re
import zlib

from sqlalchemy import and_, or_, select, update
from sqlalchemy.dialects.sqlite import insert

from .db import digest, paper_authorship_evidence, paper_authorship_latest, snapshots
from .store import doi_key

OPENALEX = "ecnu_openalex_papers"
LENS = "ecnu_lens_scholar"
AUTHORSHIP_SOURCES = (OPENALEX, LENS)
PROFILE_ORCID = re.compile(rb"(?:https?://orcid\.org/|\bORCID\s*(?:iD)?\s*[:=]?\s*)(\d{4}-\d{4}-\d{4}-\d{3}[\dX])\b", re.I)
DOI = re.compile(r"""10\.\d{4,9}/[^\s<>"'，；。）、]+""", re.I)
logger = logging.getLogger(__name__)


def authorship_works(source, payload):
    openalex = source == OPENALEX
    field = "results" if openalex else "data"
    author_field = "authorships" if openalex else "authors"
    works = payload.get(field) if isinstance(payload, dict) else None
    if not isinstance(works, list) or any(not isinstance(work, dict) for work in works):
        raise ValueError("来源论文列表结构无效")
    for work in works:
        if not openalex:
            evidence_objects(work.get("external_ids"))
        for author in evidence_objects(work.get(author_field)):
            affiliations = evidence_objects(author.get("affiliations"))
            if openalex:
                if author.get("author") is not None and not isinstance(author["author"], dict):
                    raise ValueError("来源论文作者结构无效")
                evidence_objects(author.get("institutions"))
            else:
                evidence_objects(author.get("external_ids"))
                for affiliation in affiliations:
                    evidence_objects(affiliation.get("ids"))
    return works


def evidence_objects(value):
    if value is None:
        return ()
    if not isinstance(value, list) or any(not isinstance(item, dict) for item in value):
        raise ValueError("来源论文署名证据结构无效")
    return value


def read_authorship_snapshot(source, compressed):
    try:
        return authorship_works(source, json.loads(gzip.decompress(compressed)))
    except (ValueError, OSError, EOFError, zlib.error):
        return None


def works_in_snapshot(source, compressed, snapshot_id=None):
    works = read_authorship_snapshot(source, compressed)
    if works is None:
        logger.warning("跳过无效论文证据快照，来源 %s，快照 %s", source, snapshot_id)
        return ()
    return works


def faculty_snapshot_evidence(raw):
    return ({item.upper() for item in PROFILE_ORCID.findall(raw)},
            {key for value in DOI.findall(raw.decode("utf-8", errors="replace"))
             if (key := doi_key(value.rstrip(".,;:)]}")))})


def preserve_authorships(conn, candidates):
    query = select(snapshots.c.id, snapshots.c.source_id, snapshots.c.last_seen_at, snapshots.c.content_gzip).where(
        snapshots.c.id.in_(candidates), snapshots.c.source_id.in_(AUTHORSHIP_SOURCES),
        snapshots.c.http_status == 200, snapshots.c.content_type.startswith("application/json"))
    table = paper_authorship_evidence
    stmt = insert(table)
    upsert = stmt.on_conflict_do_update(index_elements=["source_id", "work_key"], set_={
        name: stmt.excluded[name] for name in ("observed_at", "snapshot_id", "content_gzip")
    }, where=or_(stmt.excluded.observed_at > table.c.observed_at,
                 and_(stmt.excluded.observed_at == table.c.observed_at,
                      stmt.excluded.snapshot_id > table.c.snapshot_id)))
    for snapshot_id, source, observed_at, compressed in conn.execute(query):
        works = list(works_in_snapshot(source, compressed, snapshot_id))
        index_authorships(conn, source, observed_at, snapshot_id, works, raw_snapshot=False)
        rows = [dict(source_id=source, work_key=key, observed_at=observed_at, snapshot_id=snapshot_id,
                     content_gzip=compressed_evidence(evidence))
                for key, _, evidence in evidence_rows(source, works)]
        if rows:
            conn.execute(upsert, rows)


def evidence_rows(source, works):
    openalex = source == OPENALEX
    works_key = "results" if openalex else "data"
    fields = ("id", "doi", "authorships") if openalex else ("lens_id", "external_ids", "authors")
    for work in works:
        stable = str(work.get(fields[0]) or "").rstrip("/").rsplit("/", 1)[-1]
        if openalex:
            doi = doi_key(work.get("doi"))
        else:
            dois = {value for item in work.get("external_ids") or []
                    if item.get("type") == "doi" and (value := doi_key(item.get("value")))}
            doi = next(iter(dois)) if len(dois) == 1 else None
        key = stable.upper() or doi
        if key and work.get(fields[2]):
            yield key, doi, {works_key: [{field: work[field] for field in fields if field in work}]}


def compressed_evidence(evidence):
    return gzip.compress(json.dumps(evidence, ensure_ascii=False).encode(), mtime=0)


def index_authorships(conn, source, observed_at, snapshot_id, works, *, raw_snapshot=True):
    table = paper_authorship_latest
    entries = {(key if key.startswith("doi:") else key.upper()): (doi, evidence)
               for key, doi, evidence in evidence_rows(source, works)}
    prior = {key: (observed, ident, fingerprint) for key, observed, ident, fingerprint in conn.execute(
        select(table.c.work_key, table.c.observed_at, table.c.snapshot_id, table.c.content_hash).where(
            table.c.source_id == source, table.c.work_key.in_(entries)))} if entries else {}
    rows = []
    changed = False
    for key, (doi, evidence) in entries.items():
        before = prior.get(key)
        if before and before[:2] > (observed_at, snapshot_id):
            continue
        fingerprint = digest(evidence)
        changed |= before is None or before[2] != fingerprint
        row = dict(source_id=source, work_key=key, doi=doi, observed_at=observed_at, snapshot_id=snapshot_id,
                   content_hash=fingerprint, content_gzip=compressed_evidence(evidence))
        rows.append(row)
    if rows:
        stmt = insert(table)
        conn.execute(stmt.on_conflict_do_update(index_elements=["source_id", "work_key"], set_={
            key: stmt.excluded[key] for key in ("doi", "observed_at", "snapshot_id", "content_hash", "content_gzip")}), rows)
    if raw_snapshot:
        conn.execute(update(snapshots).where(snapshots.c.id == snapshot_id).values(authorship_indexed=True))
    return changed


def backfill_latest_authorships(conn):
    archive = paper_authorship_evidence
    for ident, source, observed, raw in conn.execute(select(archive.c.snapshot_id, archive.c.source_id,
                                                           archive.c.observed_at, archive.c.content_gzip)):
        index_authorships(conn, source, observed, ident, works_in_snapshot(source, raw, ident), raw_snapshot=False)
    for ident, source, observed, raw in conn.execute(select(snapshots.c.id, snapshots.c.source_id,
        snapshots.c.last_seen_at, snapshots.c.content_gzip).where(snapshots.c.source_id.in_(AUTHORSHIP_SOURCES),
        snapshots.c.http_status == 200, snapshots.c.content_type.startswith("application/json"))):
        index_authorships(conn, source, observed, ident, works_in_snapshot(source, raw, ident))
