import gzip
import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from sqlalchemy import select

from app.db import Database, attachments, now, org, patent_faculty, patent_publications, records, snapshots
from app.patent_backfill import LENS, TRANSFER, backfill_patents
from app.store import Entry, list_records, upsert_entry


def lens_work(lens_id, kind, *, number="202611232307", doc="122799983", published="2026-10-30"):
    return {"lens_id": lens_id, "jurisdiction": "CN", "publication_type": (
        "GRANTED_PATENT" if kind == "B" else "PATENT_APPLICATION"),
        "biblio": {"invention_title": "编号结构验收样例", "application_number": number,
                   "application_reference": {"jurisdiction": "CN", "doc_number": number, "date": "2026-08-14"},
                   "publication_reference": {"jurisdiction": "CN", "doc_number": doc, "kind": kind,
                                             "date": published}}}


class PatentBackfillTest(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.db = Database(Path(folder.name) / "workbench.sqlite3")
        self.addCleanup(self.db.engine.dispose)
        self.db.initialize()

    def snapshot(self, conn, source, key, body, url, mime):
        stamp = now()
        conn.execute(snapshots.insert().values(
            source_id=source, url=url, request_key=key, content_hash=key, content_type=mime, http_status=200,
            fetched_at=stamp, last_seen_at=stamp, content_gzip=gzip.compress(body)))

    def protected_state(self):
        table = records["patents"]
        with self.db.engine.connect() as conn:
            rows = []
            for row in conn.execute(select(table).order_by(table.c.id)).mappings():
                base = dict(row)
                base.pop("updated_at")
                base["values"] = {key: value for key, value in row["values"].items() if key not in
                                  {"申请号", "申请日", "公开/公告号", "公开/公告日"}}
                rows.append(base)
            return rows, conn.execute(select(attachments)).all(), conn.execute(select(patent_faculty)).all()

    def test_rehearsal_preserves_other_data_and_repeated_backfill_updates_zero(self):
        stable_id = "001-001-001-001-001"
        with self.db.write() as conn:
            unit_id = conn.execute(org.insert().values(
                unit_key="test-unit", name="测试院系", type="学院")).inserted_primary_key[0]
            _, faculty_id = upsert_entry(conn, "ecnu_faculty",
                Entry("faculty", "test-inventor", {"姓名": "原有发明人"}, "", org_id=unit_id), return_id=True)
            _, patent_id = upsert_entry(conn, LENS, Entry("patents", "patent:202611232307", {
                "专利名称": "原有标题", "专利号": "202611232307",
                "申请号": "202611232307", "发明人": "原有发明人",
            }, "", org_id=unit_id, aliases=("lens:" + stable_id,)), return_id=True)
            upsert_entry(conn, TRANSFER, Entry("patents", "title:缺来源记录", {"专利名称": "缺来源记录"}, ""))
            conn.execute(attachments.insert().values(kind="patents", record_id=patent_id, identity="existing",
                         role="page_html", filename="existing.html", fetch_status="link_only"))
            conn.execute(patent_faculty.insert().values(
                patent_id=patent_id, faculty_id=faculty_id, inventor_name="原有发明人", source_id=LENS, evidence="manual"))
            application = lens_work("001-001-001-001-002", "A", published="2026-09-01")
            grant = lens_work(stable_id, "B")
            self.snapshot(conn, LENS, "first", json.dumps({"data": [application]}).encode(), "", "application/json")
            self.snapshot(conn, LENS, "second", json.dumps({"data": [grant, None]}).encode(), "", "application/json")
        protected = self.protected_state()
        db_bytes = self.db.path.read_bytes()
        with patch("httpx.Client", side_effect=AssertionError("回填应完全离线")):
            preview = backfill_patents(self.db, dry_run=True)
            self.assertEqual((preview["total"], preview["updated"], preview["missing_evidence"]), (2, 1, 1))
            self.assertEqual(len(preview["anomalies"]["snapshot_errors"]), 1)
            self.assertEqual(self.db.path.read_bytes(), db_bytes)
            with self.db.engine.connect() as conn:
                self.assertEqual(conn.execute(select(patent_publications)).all(), [])
            completed = backfill_patents(self.db)
            self.assertEqual(completed["updated"], 1)
            self.assertEqual(backfill_patents(self.db)["updated"], 0)
        self.assertEqual(self.protected_state(), protected)
        with self.db.engine.connect() as conn:
            pubs = conn.execute(select(patent_publications.c.full_number, patent_publications.c.stage,
                                       patent_publications.c.pub_date).order_by(patent_publications.c.full_number)).all()
            self.assertEqual(pubs, [("CN122799983A", "application_publication", "2026-09-01"),
                                    ("CN122799983B", "grant_announcement", "2026-10-30")])
        for term in ("202611232307", "CN202611232307.3", "202611232307.3", "CN122799983B", "122799983"):
            with self.subTest(term=term):
                result = list_records(self.db, "patents", query=term)
                self.assertEqual([row["id"] for row in result["items"]], [patent_id])
                self.assertEqual(result["items"][0]["values"], {
                    **protected[0][0]["values"], "申请号": "CN202611232307.3", "申请日": "2026-08-14",
                    "公开/公告号": "CN122799983B", "公开/公告日": "2026-10-30"})

    def test_notice_snapshots_add_documents_without_creating_unmatched_patents(self):
        url = "https://kjc.ecnu.edu.cn/test/page.htm"
        notice = """
            <h1 class="arti-title">专利转让公示</h1>
            <div class="wp_articlecontent"><table>
              <tr><th>专利名称</th><th>申请号</th><th>申请日</th><th>授权公告号</th><th>授权公告日</th></tr>
              <tr><td>原有专利</td><td>ZL202011100806.X</td><td>2020-09-01</td><td>CN113004222B</td><td>2021-05-21</td></tr>
              <tr><td>另一专利</td><td>202611232307</td><td>2026-08-14</td><td>CN122799983B</td><td>2026-10-30</td></tr>
            </table></div>
        """
        with self.db.write() as conn:
            _, patent_id = upsert_entry(conn, TRANSFER, Entry("patents", "patent:202011100806.X", {
                "专利名称": "原有专利", "专利号": "ZL202011100806.X",
            }, url), return_id=True)
            self.snapshot(conn, TRANSFER, "notice", notice.encode(), url, "text/html")
        result = backfill_patents(self.db)
        self.assertEqual((result["total"], result["updated"], result["unmatched_snapshot_entries"]), (1, 1, 1))
        item = list_records(self.db, "patents", query="CN113004222B")["items"][0]
        self.assertEqual(item["id"], patent_id)
        self.assertEqual(item["values"]["专利号"], "ZL202011100806.X")
        self.assertEqual(item["values"]["公开/公告日"], "2021-05-21")
        self.assertEqual(list_records(self.db, "patents", query="CN122799983B")["total"], 0)


if __name__ == "__main__":
    unittest.main()
