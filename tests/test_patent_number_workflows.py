import os
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from fastapi.testclient import TestClient
from openpyxl import Workbook, load_workbook
from sqlalchemy import delete, select, update

from app.collectors.lens_patents import SOURCE_ID, LensPatentCollector
from app.db import Database, patent_keys, patent_revoked_keys, records
from scripts.backfill_cn_grants import backfill
from app.export import EXCEL_SHEETS, excel_file
from app.importer import import_xlsx
from app.main import create_app
from app.schema import RESEARCH
from app.store import Conflict, batch_review, list_records, upsert_entry


def lens_work(lens_id, doc_number, kind, *, country="CN", application="", published="2026-10-30", title="回归样本"):
    return LensPatentCollector.patent_entry({
        "lens_id": lens_id, "jurisdiction": country, "date_published": published,
        "publication_type": "PATENT_APPLICATION" if kind == "A" else "GRANTED_PATENT",
        "biblio": {"invention_title": title,
                   "application_reference": {"jurisdiction": country, "doc_number": application, "date": "2026-08-14"},
                   "publication_reference": {"jurisdiction": country, "doc_number": doc_number,
                                             "kind": kind, "date": published}},
    })


class PatentNumberWorkflows(TestCase):
    def setUp(self):
        folder = self.enterContext(TemporaryDirectory())
        self.path = Path(folder) / "workbench.sqlite3"
        self.db = Database(self.path)
        self.addCleanup(self.db.engine.dispose)
        self.db.initialize()

    def ingest(self, entry):
        with self.db.write() as conn:
            return upsert_entry(conn, SOURCE_ID, entry, return_id=True)

    def ids(self, query):
        return sorted(row["id"] for row in list_records(self.db, "patents", query=query)["items"])

    def legacy(self, stem, **overrides):
        entry = lens_work("", "122" + stem[-6:], "B", application=stem)
        _, rid = self.ingest(entry)
        table = records["patents"]
        with self.db.write() as conn:
            values = conn.scalar(select(table.c["values"]).where(table.c.id == rid))
            conn.execute(update(table).where(table.c.id == rid).values(
                values=values | {"专利号": stem}, unique_key="patent:" + stem, number_key="patent:" + stem, **overrides))
            conn.execute(delete(patent_keys).where(patent_keys.c.record_id == rid, patent_keys.c.key.like("patent:%._")))
        return entry, rid

    def test_legacy_grant_upgrade_search_and_replay(self):
        entry, rid = self.legacy("202310699603")
        self.assertEqual(entry.values["专利号"], "ZL202310699603.4")
        self.assertEqual(self.ingest(entry), ("updated", rid))
        self.assertEqual(self.ingest(entry), ("skipped", rid))
        for number in ("202310699603", "CN202310699603.4", "ZL202310699603.4"):
            self.assertEqual(self.ids(number), [rid])
        self.assertEqual(self.ids("ZL202310699603.5"), [])

    def test_grant_backfill_guards_and_aliases(self):
        entry, rid = self.legacy("202310699603")
        self.legacy("202310699604", locked_fields=["专利号"])
        self.legacy("202310699605", is_manual_locked=True)
        _, bad = self.legacy("202310699607")
        _, empty = self.legacy("202310699608")
        _, foreign = self.legacy("202310699609")
        table = records["patents"]
        with self.db.write() as conn:
            for index, change in ((bad, {"申请号": "CN202310699607.0"}),
                                  (empty, {"专利号": None}), (foreign, {"申请号": "US202310699609.5"})):
                data = conn.scalar(select(table.c["values"]).where(table.c.id == index))
                conn.execute(update(table).where(table.c.id == index).values(values=data | change))
        self.ingest(lens_work("", "112345678", "A", application="202310699606"))
        self.ingest(lens_work("", "112345679", "B", country="US", application="19/527,061"))

        def snapshot():
            with self.db.engine.connect() as conn:
                return {r.id: dict(r._mapping) for r in conn.execute(select(table))}
        before = snapshot()
        self.assertEqual(backfill(self.db).get("回填"), 1)
        after = snapshot()
        self.assertEqual(backfill(self.db).get("回填", 0), 0)
        self.assertEqual(after, snapshot())
        self.assertEqual([i for i in before if before[i] != after[i]], [rid])
        self.assertEqual(after[rid]["unique_key"], before[rid]["unique_key"])
        self.assertEqual(after[rid]["number_key"], "patent:202310699603.4")
        self.assertEqual(after[rid]["values"]["专利号"], "ZL202310699603.4")
        with self.db.engine.connect() as conn:
            keys = set(conn.scalars(select(patent_keys.c.key).where(patent_keys.c.record_id == rid)))
            self.assertTrue({"patent:202310699603", "patent:202310699603.4"} <= keys)
        self.assertEqual(self.ingest(entry), ("skipped", rid))

    def test_live_grant_then_older_publication_preserves_both_and_search_is_exact(self):
        primary = "202611232307"
        _, grant_id = self.ingest(lens_work("060-664-680-582-305", "122799983", "B", application=primary))
        _, app_id = self.ingest(lens_work("060-664-680-582-306", "122799983", "A", application=primary,
                                         published="2026-09-05", title="较早的文献题名"))
        self.assertEqual(grant_id, app_id)
        _, other_country = self.ingest(lens_work("060-664-680-582-307", "122799983", "B", country="US",
                                                application="11888888", title="另一国的同号文献"))
        _, other_kind = self.ingest(lens_work("060-664-680-582-308", "122799984", "A", application="202611232309",
                                             title="仅有申请公布的记录"))
        _, known_checksum = self.ingest(lens_work("060-664-680-582-309", "122799985", "B",
                                                application="202611232310.5", title="有校验位的记录"))
        for query in (primary, "CN202611232307.3", "202611232307.3", "CN122799983B", "CN122799983A", "ＣＮ 122799983Ｂ"):
            self.assertEqual(self.ids(query), [grant_id], query)
        self.assertEqual(self.ids("122799983"), sorted((grant_id, other_country)))
        self.assertEqual(self.ids("US122799983B"), [other_country])
        self.assertEqual(self.ids("CN122799984A"), [other_kind])
        self.assertEqual(self.ids("CN122799984B"), [])
        self.assertEqual(self.ids("EP122799983B"), [])
        self.assertEqual(self.ids("CN202611232310.3"), [])
        self.assertEqual(self.ids("CN202611232310.5"), [known_checksum])
        self.assertEqual(batch_review(self.db, "patents", "approved", query="CN122799983B"), 1)
        with TestClient(create_app(self.path)) as client:
            detail = client.get(f"/api/records/patents/{grant_id}").json()
        self.assertEqual(detail["values"]["专利名称"], "回归样本")
        self.assertEqual(detail["values"]["公开/公告号"], "CN122799983B")
        self.assertEqual(detail["values"]["公开/公告日"], "2026-10-30")
        self.assertEqual([(doc["full_number"], doc["stage"]) for doc in detail["publications"]],
                         [("CN122799983B", "grant_announcement"), ("CN122799983A", "application_publication")])

    def test_primary_correction_retires_document_and_allows_true_owner(self):
        previous = lens_work("060-664-680-582-305", "122799983", "B")
        _, original = self.ingest(previous)
        path = f"/api/records/patents/{original}"
        with TestClient(create_app(self.path)) as client:
            change = client.patch(path, json={"values": {"专利号": "202611232310.5"}})
            self.assertEqual(change.status_code, 200, change.text)
            self.assertEqual(self.ingest(previous), ("skipped", original))
            self.assertEqual(client.get(path).json()["publications"], [])
            self.assertIsNone(client.get(path).json()["values"]["公开/公告日"])
            self.assertEqual(self.ids("CN122799983B"), [])
            real_owner = lens_work("060-664-680-582-306", "122799983", "B", title="旧号真正所有者")
            outcome, other = self.ingest(real_owner)
            self.assertEqual(outcome, "inserted")
            self.assertNotEqual(other, original)
            self.assertEqual(self.ingest(previous), ("skipped", original))
            self.assertEqual(self.ids("CN122799983B"), [other])
            self.assertEqual(client.get(path).json()["publications"], [])
            self.assertEqual(client.get(f"/api/records/patents/{other}").json()["values"]["专利名称"], "旧号真正所有者")
        with self.db.engine.connect() as conn:
            self.assertEqual(conn.scalar(select(patent_keys.c.record_id).where(patent_keys.c.key == "patent:122799983")), other)
            self.assertEqual(conn.scalar(select(patent_revoked_keys.c.record_id)
                                         .where(patent_revoked_keys.c.key == "patent:122799983")), original)

    def test_manual_number_only_correction_does_not_copy_source_date_to_another_document(self):
        old = lens_work("060-664-680-582-305", "122799983", "B", application="202611232307")
        _, record_id = self.ingest(old)
        path = f"/api/records/patents/{record_id}"
        with TestClient(create_app(self.path)) as client:
            response = client.patch(path, json={"values": {"公开/公告号": "CN122799986B"}})
            self.assertEqual(response.status_code, 200, response.text)
            self.ingest(old)
            detail = client.get(path).json()
        self.assertEqual(detail["values"]["公开/公告号"], "CN122799986B")
        self.assertIsNone(detail["values"]["公开/公告日"])
        self.assertEqual([(doc["full_number"], doc["pub_date"]) for doc in detail["publications"]],
                         [("CN122799986B", "")])

    def test_conflicting_source_checksum_cannot_add_an_alias_or_merge_another_document(self):
        stem = "202611232307"
        stable = "060-664-680-582-305"
        _, record_id = self.ingest(lens_work(stable, "122799983", "B", application=stem + ".3"))
        self.assertEqual(self.ingest(lens_work(stable, "122799983", "B", application=stem + ".5")),
                         ("skipped", record_id))
        with self.assertRaisesRegex(Conflict, "校验位冲突"):
            self.ingest(lens_work("060-664-680-582-306", "122799986", "B", application=stem + ".5"))
        self.assertEqual(self.ids(stem + ".3"), [record_id])
        self.assertEqual(self.ids(stem + ".5"), [])
        self.assertEqual(self.ids("CN122799986B"), [])

    def test_calculated_checksum_never_replaces_an_existing_explicit_checksum(self):
        stem = "202611232307"
        stable = "060-664-680-582-305"
        _, record_id = self.ingest(lens_work(stable, "122799983", "B", application=stem + ".5"))
        derived = lens_work(stable, "122799983", "B", application=stem)
        self.assertEqual(derived.values["申请号"], "CN" + stem + ".3")
        self.assertEqual(self.ingest(derived), ("skipped", record_id))
        self.assertEqual(self.ids(stem + ".5"), [record_id])
        self.assertEqual(self.ids(stem + ".3"), [])

    def test_replayed_source_cannot_restore_a_manually_cleared_document_date(self):
        entry = lens_work("060-664-680-582-305", "122799983", "B", application="202611232307")
        _, record_id = self.ingest(entry)
        path = f"/api/records/patents/{record_id}"
        with TestClient(create_app(self.path)) as client:
            response = client.patch(path, json={"values": {"公开/公告日": None}})
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(self.ingest(entry), ("skipped", record_id))
            detail = client.get(path).json()
        self.assertIsNone(detail["values"]["公开/公告日"])
        self.assertEqual(detail["publications"][0]["pub_date"], "")

    def test_new_number_columns_round_trip_as_text_and_legacy_headers_still_import(self):
        _, record_id = self.ingest(lens_work("060-664-680-582-305", "122799983", "B",
                                           application="CN202611232307.3"))
        payload = excel_file(self.db, None, kind="patents", query="CN122799983B")
        sheet = load_workbook(BytesIO(payload))[EXCEL_SHEETS["patents"]]
        header = next(row for row in sheet.iter_rows() if "专利名称" in [cell.value for cell in row])
        cells = {cell.value: sheet.cell(cell.row + 1, cell.column) for cell in header if cell.value}
        for column, expected in {"专利号": "ZL202611232307.3", "申请号": "CN202611232307.3",
                                 "公开/公告号": "CN122799983B"}.items():
            self.assertEqual((cells[column].data_type, cells[column].value), ("s", expected))
        self.assertEqual(cells["申请日"].value, "2026-08-14")
        self.assertEqual(cells["公开/公告日"].value, "2026-10-30")

        legacy = Workbook()
        legacy.active.title = RESEARCH
        legacy.active.append(["成果编号", "专利名称", "专利号"])
        legacy.active.append(["P090", "旧版模板导入", "ZL202011100806.X"])
        stream = BytesIO()
        legacy.save(stream)
        with patch.dict(os.environ, {"KB_ENABLE_EXCEL_IMPORT_WRITES": "1"}):
            self.assertEqual(import_xlsx(self.db, BytesIO(payload))["errors"], [])
            self.assertEqual(import_xlsx(self.db, BytesIO(payload), dry_run=False)["errors"], [])
            self.assertEqual(import_xlsx(self.db, BytesIO(stream.getvalue()), dry_run=False)["errors"], [])
            new_db = Database(self.path.with_name("round-trip.sqlite3"))
            self.addCleanup(new_db.engine.dispose)
            new_db.initialize()
            self.assertEqual(import_xlsx(new_db, BytesIO(payload), dry_run=False)["errors"], [])
            result = list_records(new_db, "patents", query="CN122799983B")
            self.assertEqual(result["items"][0]["values"]["申请号"], "CN202611232307.3")
        self.assertEqual(self.ids("CN122799983B"), [record_id])
        self.assertEqual(len(self.ids("ZL202011100806.X")), 1)
