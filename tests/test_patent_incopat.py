import tempfile
import unittest
from pathlib import Path

from sqlalchemy import select, update

from app.db import Database, records, tombstones
from app.patent_documents import publication_document
from app.store import Entry, upsert_entry
from scripts.patent_incopat import confirmed_expiry, purge_verified


class IncopatTest(unittest.TestCase):
    item = ("CN113045580B", "CN201911365963.0", "华东师范大学", "华东师范大学",
            "失效", "未缴年费", "#法律状态公告日:20241218;\n法律状态:未缴年费专利权终止;", "2024-12-18")

    def test_requires_consistent_final_event(self):
        self.assertTrue(confirmed_expiry(self.item))
        for i, value in [(4, "有效"), (5, "授权"), (7, ""), (7, "2099-01-01"),
                         (6, self.item[6] + "#法律状态公告日:20250101;\n法律状态:权利恢复;")]:
            self.assertFalse(confirmed_expiry(self.item[:i] + (value,) + self.item[i+1:]))

    def test_purge_requires_unique_numbers_and_respects_locks(self):
        with tempfile.TemporaryDirectory() as folder:
            db = Database(Path(folder) / "test.sqlite3")
            db.initialize()
            table = records["patents"]
            entries = [("test.xlsx#2", self.item)]
            try:
                with db.write() as conn:
                    upsert_entry(conn, "ecnu_lens_patents", Entry("patents", "patent:201911365963.0",
                        {"专利名称": "测试", "申请号": self.item[1], "公开/公告号": self.item[0]}, "",
                        patent_documents=(publication_document(self.item[0]),)), return_id=True)
                    conn.execute(update(table).values(locked_fields=["法律状态"]))
                self.assertFalse(purge_verified(db, entries))
                with db.write() as conn:
                    conn.execute(update(table).values(locked_fields=[]))
                wrong = [("other.xlsx#3", (self.item[0], "CN201911365963.1", *self.item[2:]))]
                self.assertFalse(purge_verified(db, wrong))
                self.assertFalse(purge_verified(db, entries + wrong))
                self.assertEqual(len(purge_verified(db, entries)), 1)
                self.assertFalse(purge_verified(db, entries))
                with db.engine.connect() as conn:
                    self.assertTrue(conn.scalar(select(tombstones.c.key)))
            finally:
                db.engine.dispose()
