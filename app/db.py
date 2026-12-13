import hashlib
import json
import os
import sqlite3
import time
from sqlalchemy.exc import OperationalError
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path
from shutil import copyfile
from tempfile import TemporaryDirectory

import yaml
from sqlalchemy import (
    JSON, Boolean, CheckConstraint, Column, ForeignKey, Index, Integer, LargeBinary, MetaData,
    String, Table, Text, UniqueConstraint, case, create_engine, event, func, select, update,
)
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.engine import URL

from .schema import SPECS
from .patent_identity import patent_key, patent_lookup_keys
from .errors import ResearchInputsChanged

ROOT = Path(__file__).resolve().parent.parent
CONFIG = ROOT / "config" / "sources.yaml"
metadata = MetaData()

@contextmanager
def detached_sqlite(path):
    """Copy a quiescent SQLite database without opening the original WAL index."""
    path = Path(path).resolve(strict=True)
    with TemporaryDirectory() as folder:
        target = Path(folder) / path.name
        copies = []
        for suffix in ("", "-wal"):
            source = path.with_name(path.name + suffix)
            if suffix and not source.exists():
                continue
            copy = target.with_name(target.name + suffix)
            copyfile(source, copy)
            copies.append((source, copy))
        for source, copy in copies:
            with source.open("rb") as original, copy.open("rb") as replica:
                if hashlib.file_digest(original, "sha256").digest() != hashlib.file_digest(replica, "sha256").digest():
                    raise ValueError("复制期间数据库发生变动，请暂停写入后重试")
        if len(copies) == 1 and path.with_name(path.name + "-wal").exists():
            raise ValueError("复制期间数据库新增 WAL，请暂停写入后重试")
        yield target


def paper_keys_need_cascade(conn):
    return any(row[2] == "kb_papers" and row[6] != "CASCADE"
               for row in conn.exec_driver_sql("PRAGMA foreign_key_list(paper_keys)"))

def research_schema_needs_migration(execute):
    return (any(not list(execute(f"PRAGMA table_info({table})")) for table in (
                "paper_doi_conflicts", "faculty_profile_checks", "research_link_overrides",
                "paper_source_authors", "paper_org_source_units", "paper_authorship_latest", "patent_revoked_keys", "patent_publications",
                "faculty_keyword_states", "research_refresh", "research_revision")) or
            "authorship_indexed" not in {row[1] for row in execute("PRAGMA table_info(raw_snapshots)")} or
            "basis" not in {row[1] for row in execute("PRAGMA table_info(paper_org_units)")} or
            not {"org_unit_basis", "number_key"} <= {row[1] for row in execute("PRAGMA table_info(kb_patents)")})


def schema_backup_needed(conn):
    snapshot_columns = {row[1] for row in conn.exec_driver_sql("PRAGMA table_info(raw_snapshots)")}
    return (bool(snapshot_columns) and ("request_url" not in snapshot_columns or
            not conn.exec_driver_sql("PRAGMA table_info(paper_faculty_links)").first() or
            not conn.exec_driver_sql("PRAGMA table_info(patent_faculty_links)").first() or
            research_schema_needs_migration(conn.exec_driver_sql))) or paper_keys_need_cascade(conn)


def now():
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def digest(payload):
    encoded = json.dumps(payload, sort_keys=True, ensure_ascii=False, allow_nan=False).encode()
    return hashlib.sha256(encoded).hexdigest()


org = Table("org_units", metadata,
    Column("id", Integer, primary_key=True),
    Column("parent_id", ForeignKey("org_units.id", ondelete="RESTRICT"), index=True),
    Column("unit_key", String, nullable=False, unique=True),
    Column("name", String, nullable=False),
    Column("type", String, nullable=False),
    Column("website_url", Text, nullable=False, default=""),
    Column("faculty_url", Text, nullable=False, default=""),
    Column("enabled", Boolean, nullable=False, default=True),
    Column("manual", Boolean, nullable=False, default=False),
    Column("archived", Boolean, nullable=False, default=False),
)
sources = Table("crawl_sources", metadata,
    Column("id", String, primary_key=True),
    Column("label", String, nullable=False),
    Column("enabled", Boolean, nullable=False, default=False),
    Column("cron", String, nullable=False),
    Column("options", JSON, nullable=False, default=dict),
    Column("last_synced_at", String),
    Column("last_batch_at", String),
    Column("cursor_json", JSON, nullable=False, default=dict),
)
runs = Table("crawl_runs", metadata,
    Column("id", Integer, primary_key=True),
    Column("source_id", ForeignKey("crawl_sources.id"), index=True),
    Column("mode", String, nullable=False),
    Column("trigger", String, nullable=False),
    Column("status", String, nullable=False),
    Column("started_at", String, nullable=False),
    Column("heartbeat_at", String, nullable=False),
    Column("cancel_requested_at", String),
    Column("finished_at", String),
    Column("elapsed_ms", Integer),
    *(Column(name, Integer, nullable=False, default=0) for name in ("inserted", "updated", "skipped", "failed")),
)
Index("one_live_run_per_source", runs.c.source_id, unique=True, sqlite_where=runs.c.status == "running")
logs = Table("crawl_logs", metadata,
    Column("id", Integer, primary_key=True),
    Column("run_id", ForeignKey("crawl_runs.id"), index=True),
    Column("created_at", String, nullable=False),
    Column("level", String, nullable=False),
    Column("message", Text, nullable=False),
    Column("url", Text, nullable=False, default=""),
)
snapshots = Table("raw_snapshots", metadata,
    Column("id", Integer, primary_key=True),
    Column("source_id", ForeignKey("crawl_sources.id")),
    Column("url", Text, nullable=False),
    Column("request_url", String),
    Column("request_key", String, nullable=False),
    Column("content_hash", String, nullable=False),
    Column("content_type", String, nullable=False),
    Column("http_status", Integer, nullable=False),
    Column("fetched_at", String, nullable=False),
    Column("last_seen_at", String, nullable=False),
    Column("content_gzip", LargeBinary, nullable=False),
    Column("authorship_indexed", Boolean, nullable=False, server_default="0"),
    UniqueConstraint("source_id", "request_key", "content_hash"),
)
sequences = Table("record_sequences", metadata,
    Column("kind", String, primary_key=True),
    Column("value", Integer, nullable=False),
)
paper_keys = Table("paper_keys", metadata,
    Column("key", String, primary_key=True),
    Column("record_id", ForeignKey("kb_papers.id", ondelete="CASCADE"), nullable=False, index=True),
)
paper_doi_conflicts = Table("paper_doi_conflicts", metadata,
    Column("key", String, primary_key=True),
    Column("record_id", ForeignKey("kb_papers.id", ondelete="CASCADE"), primary_key=True, index=True),
)
paper_authorship_evidence = Table("paper_authorship_evidence", metadata,
    Column("source_id", ForeignKey("crawl_sources.id"), primary_key=True),
    Column("work_key", String, primary_key=True),
    Column("observed_at", String, nullable=False),
    Column("snapshot_id", Integer, nullable=False),
    Column("content_gzip", LargeBinary, nullable=False),
)
paper_authorship_latest = Table("paper_authorship_latest", metadata,
    Column("source_id", ForeignKey("crawl_sources.id"), primary_key=True),
    Column("work_key", String, primary_key=True),
    Column("doi", String),
    Column("observed_at", String, nullable=False),
    Column("snapshot_id", Integer, nullable=False),
    Column("content_hash", String, nullable=False),
    Column("content_gzip", LargeBinary, nullable=False),
)
Index("ix_paper_authorship_latest_doi", paper_authorship_latest.c.source_id, paper_authorship_latest.c.doi)
unindexed_authorship = Index("ix_raw_unindexed_authorship", snapshots.c.source_id, snapshots.c.last_seen_at.desc(),
    snapshots.c.id.desc(), sqlite_where=snapshots.c.authorship_indexed.is_(False) & (snapshots.c.http_status == 200))
research_refresh = Table("research_refresh", metadata,
    Column("id", Integer, primary_key=True),
    Column("requested", Integer, nullable=False, default=0),
    Column("completed", Integer, nullable=False, default=0),
    Column("status", String, nullable=False, default="idle"),
    Column("started_at", String),
    Column("finished_at", String),
    Column("owner", String),
    Column("results", JSON, nullable=False, default=dict),
)


def request_refresh(conn, *, retry=False):
    table = research_refresh
    stmt = insert(table).values(id=1, requested=1, status="pending",
                               results={"_retry_generation": 1} if retry else {})
    changes = {"requested": table.c.requested + 1,
               "status": case((table.c.status.in_(("failed", "cancelled")), "pending"), else_=table.c.status)}
    if retry:
        changes["status"] = case((table.c.status == "running", "running"), else_="pending")
        changes["results"] = func.json_set(table.c.results, "$._retry_generation", table.c.requested + 1)
    conn.execute(stmt.on_conflict_do_update(index_elements=["id"], set_=changes))


news_items = Table("park_news_items", metadata,
    Column("url", Text, primary_key=True),
    Column("content_hash", String, nullable=False),
    Column("company_count", Integer, nullable=False),
)
attachments = Table("record_attachments", metadata,
    Column("id", Integer, primary_key=True),
    Column("kind", String, nullable=False),
    Column("record_id", Integer, nullable=False),
    Column("identity", String, nullable=False),
    Column("role", String, nullable=False),
    Column("source_url", Text, nullable=False, default=""),
    Column("filename", Text, nullable=False),
    Column("relative_path", Text),
    Column("mime_type", String),
    Column("size_bytes", Integer),
    Column("sha256", String),
    Column("fetch_status", String, nullable=False),
    Column("error_message", Text),
    Column("fetched_at", String),
    UniqueConstraint("kind", "record_id", "identity"),
)
tombstones = Table("record_tombstones", metadata,
    Column("kind", String, primary_key=True),
    Column("key", String, primary_key=True),
    Column("record_key", String),
)
records = {
    kind: Table(f"kb_{kind}", metadata,
        Column("id", Integer, primary_key=True),
        Column("unique_key", String, nullable=False, unique=True),
        Column("content_hash", String, nullable=False),
        Column("source_url", Text, nullable=False, default=""),
        Column("source_id", ForeignKey("crawl_sources.id")),
        Column("review_status", String, index=True, nullable=False, default="pending"),
        Column("is_manual_locked", Boolean, nullable=False, default=False),
        Column("locked_fields", JSON, nullable=False, default=list),
        Column("values", JSON, nullable=False),
        Column("record_code", String, unique=True),
        Column("org_unit_id", ForeignKey("org_units.id", ondelete="SET NULL"), index=True),
        *([Column("org_unit_basis", String), Column("number_key", String)] if kind == "patents" else []),
        Column("evidence_date", String, nullable=False, default=""),
        Column("created_at", String, nullable=False),
        Column("updated_at", String, nullable=False),
    )
    for kind in SPECS
}
papers = records["papers"]
paper_order_indexes = (
    Index("ix_kb_papers_updated_order", papers.c.updated_at.desc(), papers.c.id.desc()),
    Index("ix_kb_papers_review_updated_order", papers.c.review_status, papers.c.updated_at.desc(), papers.c.id.desc()),
)
paper_org = Table("paper_org_units", metadata,
    Column("paper_id", ForeignKey("kb_papers.id", ondelete="CASCADE"), primary_key=True),
    Column("unit_id", ForeignKey("org_units.id", ondelete="CASCADE"), primary_key=True, index=True),
    Column("basis", String, nullable=False, default="source", server_default="legacy"),
)
paper_org_sources = Table("paper_org_source_units", metadata,
    Column("paper_id", ForeignKey("kb_papers.id", ondelete="CASCADE"), primary_key=True),
    Column("source_id", ForeignKey("crawl_sources.id"), primary_key=True),
    Column("unit_id", ForeignKey("org_units.id", ondelete="CASCADE"), primary_key=True),
)
paper_faculty = Table("paper_faculty_links", metadata,
    Column("paper_id", ForeignKey("kb_papers.id", ondelete="CASCADE"), primary_key=True),
    Column("faculty_id", ForeignKey("kb_faculty.id", ondelete="CASCADE"), primary_key=True, index=True),
    Column("author_name", String, nullable=False),
    Column("source_id", String, nullable=False),
    Column("author_ref", String, nullable=False),
    Column("evidence", String, nullable=False),
)
paper_source_authors = Table("paper_source_authors", metadata,
    Column("paper_id", ForeignKey("kb_papers.id", ondelete="CASCADE"), primary_key=True),
    Column("fields", JSON, nullable=False),
)
patent_faculty = Table("patent_faculty_links", metadata,
    Column("patent_id", ForeignKey("kb_patents.id", ondelete="CASCADE"), primary_key=True),
    Column("faculty_id", ForeignKey("kb_faculty.id", ondelete="CASCADE"), primary_key=True, index=True),
    Column("inventor_name", String, nullable=False),
    Column("source_id", String, nullable=False),
    Column("evidence", String, nullable=False),
)
research_link_overrides = Table("research_link_overrides", metadata,
    Column("target_kind", String, CheckConstraint("target_kind IN ('papers', 'patents')"), primary_key=True),
    Column("record_id", Integer, primary_key=True),
    Column("faculty_id", ForeignKey("kb_faculty.id", ondelete="CASCADE"), primary_key=True, index=True),
    Column("action", String, CheckConstraint("action IN ('include', 'exclude')"), nullable=False),
    Column("updated_at", String, nullable=False),
)
patent_keys = Table("patent_keys", metadata,
    Column("key", String, primary_key=True),
    Column("record_id", ForeignKey("kb_patents.id", ondelete="CASCADE"), nullable=False, index=True),
)
policy_keys = Table("policy_keys", metadata,
    Column("key", String, primary_key=True),
    Column("record_id", ForeignKey("kb_policies.id", ondelete="CASCADE"), nullable=False, index=True),
)
patent_revoked_keys = Table("patent_revoked_keys", metadata,
    Column("record_id", ForeignKey("kb_patents.id", ondelete="CASCADE"), primary_key=True),
    Column("key", String, primary_key=True),
)
patent_publications = Table("patent_publications", metadata,
    Column("patent_id", ForeignKey("kb_patents.id", ondelete="CASCADE"), primary_key=True, index=True),
    Column("jurisdiction", String, primary_key=True, default="", server_default=""),
    Column("doc_number", String, primary_key=True),
    Column("kind_code", String, primary_key=True, default="", server_default=""),
    Column("full_number", String, nullable=False),
    Column("stage", String, CheckConstraint("stage IN ('application_publication', 'grant_announcement', 'publication')"),
           nullable=False),
    Column("pub_date", String, nullable=False, default="", server_default=""),
    Column("normalized_key", String, nullable=False, index=True),
    Column("source_id", String, nullable=False),
)
Index("ix_patent_publications_doc_number", patent_publications.c.doc_number)
patent_number_index = Index("ix_kb_patents_number_key", records["patents"].c.number_key)
faculty_profile_checks = Table("faculty_profile_checks", metadata,
    Column("profile_key", String, primary_key=True),
    Column("faculty_id", ForeignKey("kb_faculty.id", ondelete="CASCADE"), nullable=False, index=True),
    Column("checked_at", String, nullable=False),
)
faculty_people = Table("faculty_people", metadata, Column("id", Integer, primary_key=True))
faculty_keyword_states = Table("faculty_keyword_states", metadata,
    Column("faculty_id", ForeignKey("kb_faculty.id", ondelete="CASCADE"), primary_key=True),
    Column("completed_hash", String),
    Column("pending", Boolean, nullable=False, default=False),
)
faculty_person_profiles = Table("faculty_person_profiles", metadata,
    Column("faculty_id", ForeignKey("kb_faculty.id", ondelete="CASCADE"), primary_key=True),
    Column("person_id", ForeignKey("faculty_people.id", ondelete="CASCADE"), nullable=False, index=True),
)


def finish_write(operation):
    """Retry the complete short transaction, including a busy commit."""
    for delay in (0.1, 0.5, None):
        try:
            return operation()
        except OperationalError as exc:
            code = getattr(exc.orig, "sqlite_errorcode", 0) or 0
            if delay is None or (code & 255) not in {sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED}:
                raise
            time.sleep(delay)


def install_research_revision(conn):
    conn.exec_driver_sql("CREATE INDEX IF NOT EXISTS ix_snapshot_profile_order "
                         "ON raw_snapshots(source_id,http_status,last_seen_at DESC,id DESC)")
    conn.exec_driver_sql("CREATE TABLE IF NOT EXISTS research_revision "
                         "(id INTEGER PRIMARY KEY CHECK(id=1), revision INTEGER NOT NULL)")
    conn.exec_driver_sql("INSERT OR IGNORE INTO research_revision VALUES(1,0)")
    for table in ("kb_faculty", "kb_papers", "kb_patents", "org_units", "faculty_person_profiles",
                  "paper_keys", "paper_doi_conflicts", "paper_authorship_latest", "paper_authorship_evidence",
                  "paper_source_authors", "paper_org_units", "paper_org_source_units", "research_link_overrides",
                  "paper_faculty_links", "patent_faculty_links", "patent_keys", "raw_snapshots", "record_attachments"):
        for action in ("INSERT", "UPDATE", "DELETE"):
            condition = ""
            if table == "kb_papers" and action == "UPDATE":
                same = " AND ".join(f"NEW.{col.name} IS OLD.{col.name}" for col in papers.columns
                                    if col.name not in {"values", "updated_at", "review_status"})
                condition = (f"WHEN NOT ({same} AND "
                             """json_remove(NEW."values",'$.解决的核心问题') IS json_remove(OLD."values",'$.解决的核心问题'))""")
            if table == "record_attachments":
                refs = {"INSERT": ["NEW"], "DELETE": ["OLD"], "UPDATE": ["NEW", "OLD"]}[action]
                condition = "WHEN " + " OR ".join(f"{ref}.kind IN ('papers','faculty','patents')" for ref in refs)
            if table == "raw_snapshots":
                refs = {"INSERT": ["NEW"], "DELETE": ["OLD"], "UPDATE": ["NEW", "OLD"]}[action]
                condition = "WHEN " + " OR ".join(
                    f"{ref}.source_id IN ('ecnu_faculty','ecnu_openalex_papers','ecnu_lens_scholar',"
                    "'ecnu_lens_patents','ecnu_kjc_transfer','cnki_manual_export')" for ref in refs)
            conn.exec_driver_sql(f"CREATE TRIGGER IF NOT EXISTS revision_{table}_{action} AFTER {action} ON {table} "
                                 f"{condition} BEGIN UPDATE research_revision SET revision=revision+1; END")


class Database:
    def __init__(self, path=None, config_path=CONFIG):
        self.config_path = Path(config_path)
        self.config = yaml.safe_load(self.config_path.read_text(encoding="utf-8"))
        path = Path(path or os.environ.get("KB_DB_PATH") or ROOT / "data" / "workbench.sqlite3").resolve()
        self.path = path
        self.attachment_root = path.parent / ("attachments" if path.name == "workbench.sqlite3" else f"{path.stem}-attachments")
        self.engine = create_engine(URL.create("sqlite", database=str(path)), connect_args={"timeout": 30},
                                    json_serializer=lambda obj: json.dumps(obj, ensure_ascii=False))

        @event.listens_for(self.engine, "connect")
        def configure_sqlite(conn, _):
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("PRAGMA busy_timeout=30000")
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA journal_size_limit=33554432")

    def initialize(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.write(backup_schema=True) as conn:
            migrate_dois = not conn.exec_driver_sql("PRAGMA table_info(paper_doi_conflicts)").first()
            migrate_source_options = not conn.exec_driver_sql("PRAGMA table_info(research_refresh)").first()
            new_patent_index = conn.exec_driver_sql(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='patent_keys'"
            ).scalar_one_or_none() is None
            rebuild_paper_keys = paper_keys_need_cascade(conn)
            backfill_source_authors = not conn.exec_driver_sql("PRAGMA table_info(paper_source_authors)").first()
            backfill_source_units = not conn.exec_driver_sql("PRAGMA table_info(paper_org_source_units)").first()
            backfill_authorship_index = not conn.exec_driver_sql("PRAGMA table_info(paper_authorship_latest)").first()
            snapshot_columns = {row[1] for row in conn.exec_driver_sql("PRAGMA table_info(raw_snapshots)")}
            if snapshot_columns and "authorship_indexed" not in snapshot_columns:
                conn.exec_driver_sql("ALTER TABLE raw_snapshots ADD COLUMN authorship_indexed BOOLEAN NOT NULL DEFAULT 0")
            metadata.create_all(conn)
            for index in paper_order_indexes:
                index.create(conn, checkfirst=True)
            unindexed_authorship.create(conn, checkfirst=True)
            if backfill_authorship_index:
                from .paper_evidence import backfill_latest_authorships
                backfill_latest_authorships(conn)
            if backfill_source_authors and conn.scalar(select(records["papers"].c.id).limit(1)) is not None:
                request_refresh(conn, retry=True)
            self._migrate_affiliations_and_patent_numbers(conn)
            if backfill_source_units:
                conn.exec_driver_sql(
                    "UPDATE paper_org_units SET basis='legacy' WHERE basis='source' AND paper_id IN "
                    "(SELECT record_id FROM paper_keys WHERE key LIKE 'openalex:%' OR key LIKE 'lens_scholar:%' "
                    "GROUP BY record_id HAVING count(DISTINCT substr(key,1,instr(key,':')))>1)")
                conn.exec_driver_sql(
                    "INSERT INTO paper_org_source_units(paper_id, source_id, unit_id) "
                    "SELECT a.paper_id, p.source_id, a.unit_id FROM paper_org_units a "
                    "JOIN kb_papers p ON p.id=a.paper_id WHERE a.basis='source' AND p.source_id IS NOT NULL")
            if rebuild_paper_keys:
                conn.exec_driver_sql("CREATE TABLE paper_keys_new (key VARCHAR NOT NULL PRIMARY KEY, "
                                     "record_id INTEGER NOT NULL REFERENCES kb_papers(id) ON DELETE CASCADE)")
                conn.exec_driver_sql("INSERT INTO paper_keys_new SELECT key, record_id FROM paper_keys")
                conn.exec_driver_sql("DROP TABLE paper_keys")
                conn.exec_driver_sql("ALTER TABLE paper_keys_new RENAME TO paper_keys")
                conn.exec_driver_sql("CREATE INDEX ix_paper_keys_record_id ON paper_keys (record_id)")
            install_research_revision(conn)
            if migrate_dois:
                self._normalize_paper_dois(conn)
            if new_patent_index:
                by_number = {}
                duplicates = set()
                for record_id, values in conn.execute(select(records["patents"].c.id, records["patents"].c["values"])):
                    if number := values.get("专利号"):
                        for key in patent_lookup_keys((patent_key("", number),)):
                            if key in by_number:
                                duplicates.add(key)
                            by_number[key] = record_id
                aliases = [{"key": key, "record_id": by_number[key]} for key in by_number.keys() - duplicates]
                if aliases:
                    conn.execute(insert(patent_keys), aliases)
            legacy_paper_links = False
            for table_name, new_column in (("crawl_runs", "cancel_requested_at"), ("crawl_sources", "last_batch_at"),
                                           ("record_tombstones", "record_key"), ("raw_snapshots", "request_url")):
                existing = {row[1] for row in conn.exec_driver_sql(f"PRAGMA table_info({table_name})")}
                if new_column not in existing:
                    conn.exec_driver_sql(f"ALTER TABLE {table_name} ADD COLUMN {new_column} VARCHAR")
                    legacy_paper_links |= table_name == "crawl_sources"
            if legacy_paper_links:
                conn.exec_driver_sql(
                    "DELETE FROM paper_org_units WHERE paper_id IN (SELECT id FROM kb_papers p "
                    "WHERE EXISTS (SELECT 1 FROM json_each(p.locked_fields) WHERE value='@org_unit_id'))")
                conn.exec_driver_sql(
                    "INSERT OR IGNORE INTO paper_org_units(paper_id,unit_id,basis) SELECT p.id,p.org_unit_id,'manual' "
                    "FROM kb_papers p WHERE p.org_unit_id IS NOT NULL "
                    "AND EXISTS (SELECT 1 FROM json_each(p.locked_fields) WHERE value='@org_unit_id')")
            conn.exec_driver_sql(
                "UPDATE crawl_sources SET last_batch_at=(SELECT max(finished_at) FROM crawl_runs "
                "WHERE source_id=crawl_sources.id AND failed=0 AND status IN ('succeeded','partial')) "
                "WHERE last_batch_at IS NULL")
            for key, config in self.config["sources"].items():
                stmt = insert(sources).values(id=key, label=config["label"], cron=config["cron"], options={})
                conn.execute(stmt.on_conflict_do_update(index_elements=["id"], set_={"label": config["label"]}))
            if migrate_source_options:
                for key, options in conn.execute(select(sources.c.id, sources.c.options)).all():
                    defaults = self.config["sources"].get(key, {}).get("options", {})
                    overrides = {name: value for name, value in options.items()
                                 if name not in defaults or value != defaults[name]}
                    if overrides != options:
                        conn.execute(update(sources).where(sources.c.id == key).values(options=overrides))

    def _normalize_paper_dois(self, conn):
        from .store import doi_key

        papers = records["papers"]
        current = {record_id: doi_key(values.get("DOI/链接")) for record_id, values in conn.execute(
            select(papers.c.id, papers.c["values"]))}
        owners = {}
        for record_id, canonical in current.items():
            if canonical:
                owners.setdefault(canonical, set()).add(record_id)
        for key, record_id in conn.execute(select(paper_keys)):
            canonical = doi_key(key)
            if canonical and "%" in canonical:
                decoded = doi_key("https://doi.org/" + canonical.removeprefix("doi:"))
                if decoded == current.get(record_id):
                    canonical = decoded
            if canonical:
                owners.setdefault(canonical, set()).add(record_id)
        existing = dict(conn.execute(select(paper_keys)).all())
        new, conflicts = [], []
        for key, ids in owners.items():
            if len(ids) > 1:
                conflicts.extend(dict(key=key, record_id=record_id) for record_id in ids)
            elif key not in existing:
                new.append(dict(key=key, record_id=next(iter(ids))))
        if new:
            conn.execute(insert(paper_keys), new)
        if conflicts:
            conn.execute(insert(paper_doi_conflicts), conflicts)

    def _migrate_affiliations_and_patent_numbers(self, conn):
        paper_columns = {row[1] for row in conn.exec_driver_sql("PRAGMA table_info(paper_org_units)")}
        if "basis" not in paper_columns:
            conn.exec_driver_sql("ALTER TABLE paper_org_units ADD COLUMN basis VARCHAR NOT NULL DEFAULT 'legacy'")
        patent_columns = {row[1] for row in conn.exec_driver_sql("PRAGMA table_info(kb_patents)")}
        if "org_unit_basis" not in patent_columns:
            conn.exec_driver_sql("ALTER TABLE kb_patents ADD COLUMN org_unit_basis VARCHAR")
            conn.exec_driver_sql("UPDATE kb_patents SET org_unit_basis=CASE WHEN EXISTS "
                                 "(SELECT 1 FROM json_each(locked_fields) WHERE value='@org_unit_id') "
                                 "THEN 'manual' ELSE 'legacy' END WHERE org_unit_id IS NOT NULL")
        if "number_key" not in patent_columns:
            conn.exec_driver_sql("ALTER TABLE kb_patents ADD COLUMN number_key VARCHAR")
            patents = records["patents"]
            keys = [(patent_key("", number), record_id)
                    for record_id, values in conn.execute(select(patents.c.id, patents.c["values"]))
                    if (number := values.get("专利号")) and patent_key("", number).startswith("patent:")]
            if keys:
                conn.exec_driver_sql("UPDATE kb_patents SET number_key=? WHERE id=?", keys)
        patent_number_index.create(conn, checkfirst=True)

    def backup_before_migration(self):
        return self.backup_existing("before-schema")

    def backup_existing(self, label):
        folder = self.path.parent / "backups"
        folder.mkdir(exist_ok=True)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S-%fZ")
        target = folder / f"{label}-{self.path.stem}-{stamp}.sqlite3"
        with target.open("xb"):
            pass
        try:
            with closing(sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True, timeout=30)) as source, \
                 closing(sqlite3.connect(target)) as backup:
                source.backup(backup)
        except BaseException:
            target.unlink(missing_ok=True)
            raise
        return target

    @contextmanager
    def preview_copy(self, *, require_existing=False):
        with TemporaryDirectory() as folder:
            target = Path(folder) / self.path.name
            if self.path.is_file():
                with closing(sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True, timeout=30)) as source, \
                     closing(sqlite3.connect(target)) as copy:
                    source.backup(copy)
            elif require_existing:
                raise ValueError("数据库文件不存在")
            preview = Database(target, self.config_path)
            try:
                yield preview
            finally:
                preview.engine.dispose()

    @contextmanager
    def research_preview(self):
        if not self.path.is_file():
            raise ValueError("数据库文件不存在")
        with TemporaryDirectory() as folder:
            target = Path(folder) / self.path.name
            with closing(sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True, timeout=30)) as source:
                needs_migration = research_schema_needs_migration(source.execute)
                if needs_migration:
                    with closing(sqlite3.connect(target)) as copy:
                        source.backup(copy)
            if not needs_migration:
                yield self
                return
            preview = Database(target, self.config_path)
            # Merge previews use the sizes recorded in SQLite. They do not need the attachment files.
            try:
                preview.initialize()
                yield preview
            finally:
                preview.engine.dispose()

    def _begin_schema_write(self, conn):
        for _ in range(3):
            backed_up_version = None
            if schema_backup_needed(conn):
                backed_up_version = conn.exec_driver_sql("PRAGMA data_version").scalar_one()
                self.backup_before_migration()
            conn.exec_driver_sql("BEGIN IMMEDIATE")
            if not schema_backup_needed(conn) or backed_up_version == conn.exec_driver_sql("PRAGMA data_version").scalar_one():
                return
            # A concurrent commit may have changed the database since the backup.
            conn.rollback()
        raise RuntimeError("数据库在备份期间持续有写入，请暂停采集后重试升级")

    @contextmanager
    def write(self, *, backup_schema=False):
        with self.engine.connect() as conn:
            try:
                if backup_schema:
                    self._begin_schema_write(conn)
                else:
                    conn.exec_driver_sql("BEGIN IMMEDIATE")
                yield conn
                conn.commit()
            except BaseException:
                conn.rollback()
                raise

    def source(self, source_id):
        with self.engine.connect() as conn:
            row = conn.execute(select(sources).where(sources.c.id == source_id)).mappings().one_or_none()
        if row is None:
            raise ValueError(f"未知采集源：{source_id}")
        config = self.config["sources"][source_id]
        defaults = config.get("options", {})
        overrides = row["options"]
        return dict(row) | {"options": defaults | overrides, "default_options": defaults,
                            "option_overrides": overrides}

    def apply_research_plan(self, plan, *, dry_run):
        with self.engine.connect() as conn:
            for _ in range(3):
                conn.exec_driver_sql("BEGIN")
                version = conn.exec_driver_sql("SELECT revision FROM research_revision").scalar_one()
                report, writes = plan(conn)
                conn.rollback()
                if dry_run:
                    return report
                conn.exec_driver_sql("BEGIN IMMEDIATE")
                if conn.exec_driver_sql("SELECT revision FROM research_revision").scalar_one() != version:
                    conn.rollback()
                    continue
                for statement, parameters in writes:
                    conn.execute(statement, parameters)
                conn.commit()
                return report
        raise ResearchInputsChanged("科研关联计算期间工作库已变动，请稍后重试")
