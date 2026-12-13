import sqlite3
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from sqlalchemy import select

from app.collectors.policies import PolicyCollector
from app.db import Database, policy_keys, records
from app.runner import RunManager
from app.store import Entry, upsert_entry


SOURCE = "shanghai_policies"


class PolicyRecovery(TestCase):
    def setUp(self):
        folder = self.enterContext(TemporaryDirectory())
        self.path = Path(folder) / "recovery.sqlite3"
        self.db = Database(self.path)
        self.addCleanup(self.db.engine.dispose)
        self.db.initialize()
        self.db.config["sources"][SOURCE]["ssme_cloud"]["enabled"] = False

    def orphan(self, key, record_id):
        with closing(sqlite3.connect(self.path)) as conn, conn:
            conn.execute("PRAGMA foreign_keys=OFF")
            conn.execute("INSERT INTO policy_keys(key, record_id) VALUES (?, ?)", (key, record_id))

    def entry(self, key, title, aliases=()):
        return Entry("policies", key, {"政策名称": title}, key, aliases=aliases)

    def test_incremental_collection_recovers_after_records_are_cleared(self):
        url = "https://kjy.ecnu.edu.cn/recovery/page.htm"
        with self.db.write() as conn:
            upsert_entry(conn, SOURCE, self.entry(url, "旧政策", (url,)))
        with closing(sqlite3.connect(self.path)) as conn, conn:
            conn.execute("PRAGMA foreign_keys=OFF")
            conn.execute("DELETE FROM kb_policies")
        raw = ('<meta charset="utf-8"><h1 class="title-info">科技创新项目申报通知</h1>'
               '<article class="wp_articlecontent"><p>给予符合条件的企业最高30万元支持。</p></article>').encode()
        with patch.object(PolicyCollector, "articles", return_value=iter([(url, "2026-11-01")])), \
             patch.object(PolicyCollector, "fetch", return_value=raw):
            result = RunManager(self.db).execute(SOURCE)
        self.assertEqual(result["status"], "succeeded", result)
        self.assertEqual((result["inserted"], result["failed"]), (1, 0))
        with self.db.engine.connect() as conn:
            self.assertEqual(conn.execute(select(records["policies"].c["values"])).scalar_one()["政策名称"],
                             "科技创新项目申报通知")
            self.assertEqual(conn.exec_driver_sql("PRAGMA foreign_key_check(policy_keys)").all(), [])

    def test_all_unmatched_orphans_are_removed_before_record_ids_are_reused(self):
        old_url = "https://kjy.ecnu.edu.cn/old/page.htm"
        self.orphan(old_url, 1)
        self.orphan("policy-doc:沪科〔2025〕99号", 2)
        with self.db.write() as conn:
            _, new_id = upsert_entry(conn, SOURCE, self.entry("https://kjy.ecnu.edu.cn/new/page.htm", "另一项新政策"),
                                     return_id=True)
            self.assertEqual(new_id, 1)
            self.assertEqual(conn.execute(select(policy_keys)).all(), [])
            _, old_id = upsert_entry(conn, SOURCE, self.entry(old_url, "重采的旧政策", (old_url,)), return_id=True)
            self.assertNotEqual(new_id, old_id)
        with self.db.engine.connect() as conn:
            titles = {row[0]["政策名称"] for row in conn.execute(select(records["policies"].c["values"]))}
            self.assertEqual(titles, {"另一项新政策", "重采的旧政策"})

    def test_stale_alias_does_not_conflict_with_live_record_or_remove_manual_values(self):
        url = "https://kjy.ecnu.edu.cn/live/page.htm"
        with self.db.write() as conn:
            _, record_id = upsert_entry(conn, SOURCE, self.entry(url, "有效政策", (url,)), return_id=True)
            conn.execute(records["policies"].update().where(records["policies"].c.id == record_id).values(
                         values={"政策名称": "有效政策", "资助金额/力度": "人工确认20万元"},
                         locked_fields=["资助金额/力度"]))
        stale = "policy-doc:沪科〔2025〕100号"
        self.orphan(stale, 9999)
        with self.db.write() as conn:
            _, actual_id = upsert_entry(conn, SOURCE, self.entry(url, "有效政策", (url, stale)), return_id=True)
            self.assertEqual(actual_id, record_id)
            self.assertEqual(conn.scalar(select(policy_keys.c.record_id).where(policy_keys.c.key == stale)), record_id)
            self.assertEqual(conn.scalar(select(policy_keys.c.record_id).where(policy_keys.c.key == url)), record_id)
            values = conn.scalar(select(records["policies"].c["values"]).where(records["policies"].c.id == record_id))
            self.assertEqual(values["资助金额/力度"], "人工确认20万元")

    def test_recovery_is_atomic_with_the_record_write(self):
        stale = "https://kjy.ecnu.edu.cn/old/page.htm"
        self.orphan(stale, 9999)
        with self.assertRaisesRegex(RuntimeError, "rollback"):
            with self.db.write() as conn:
                upsert_entry(conn, SOURCE, self.entry("https://kjy.ecnu.edu.cn/new/page.htm", "新政策"))
                raise RuntimeError("rollback")
        with self.db.engine.connect() as conn:
            self.assertEqual(conn.execute(select(records["policies"])).all(), [])
            self.assertEqual(conn.execute(select(policy_keys)).all(), [(stale, 9999)])
