import gzip
import json

from sqlalchemy import and_, or_, select
from sqlalchemy.dialects.sqlite import insert

from .db import paper_authorship_evidence, snapshots
from .store import doi_key

OPENALEX = "ecnu_openalex_papers"
LENS = "ecnu_lens_scholar"
AUTHORSHIP_SOURCES = (OPENALEX, LENS)


def works_in_snapshot(source, compressed):
    payload = json.loads(gzip.decompress(compressed))
    return payload.get("results" if source == OPENALEX else "data", [])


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
        rows = []
        openalex = source == OPENALEX
        works_key = "results" if openalex else "data"
        fields = ("id", "doi", "authorships") if openalex else ("lens_id", "external_ids", "authors")
        for work in works_in_snapshot(source, compressed):
            stable = str(work.get(fields[0]) or "").rstrip("/").rsplit("/", 1)[-1]
            if openalex:
                key = stable.upper() or doi_key(work.get("doi"))
            else:
                dois = {doi for item in work.get("external_ids") or []
                        if item.get("type") == "doi" and (doi := doi_key(item.get("value")))}
                key = stable or (next(iter(dois)) if len(dois) == 1 else None)
            if key and work.get(fields[2]):
                evidence = {field: work[field] for field in fields if field in work}
                data = gzip.compress(json.dumps({works_key: [evidence]}, ensure_ascii=False).encode())
                rows.append(dict(source_id=source, work_key=key, observed_at=observed_at,
                                 snapshot_id=snapshot_id, content_gzip=data))
        if rows:
            conn.execute(upsert, rows)
