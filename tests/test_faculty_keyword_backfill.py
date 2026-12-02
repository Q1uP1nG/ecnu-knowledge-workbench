import json
import os
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from sqlalchemy import select, update

from app.db import ROOT, Database, paper_faculty, records
from app.faculty_keyword_backfill import backfill_faculty_keywords
from app.store import Entry, upsert_entry


class FacultyKeywordBackfillTest(TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(TemporaryDirectory())) / "workbench-copy.sqlite3"
        self.db = Database(self.path)
        self.addCleanup(self.db.engine.dispose)
        self.db.initialize()

    def teacher(self, conn, key, *, detail=None, keywords=None, locked=False):
        _, record_id = upsert_entry(conn, None, Entry("faculty", key, {
            "姓名": key, "研究方向详述": detail, "研究方向关键词": keywords,
            "职称": "教授", "代表性成果": "既有代表成果",
        }, ""), return_id=True)
        if locked:
            table = records["faculty"]
            conn.execute(update(table).where(table.c.id == record_id).values(
                locked_fields=["研究方向关键词"], is_manual_locked=True))
        return record_id

    def rows(self):
        table = records["faculty"]
        with self.db.engine.connect() as conn:
            return {row["id"]: dict(row) for row in conn.execute(select(table)).mappings()}

    def command(self, *args, explicit=True):
        target = ["--db", str(self.path)] if explicit else []
        return subprocess.run([sys.executable, "cli.py", *target, "backfill-faculty-keywords", *args],
                              cwd=ROOT, capture_output=True, encoding="utf-8", timeout=25,
                              env=os.environ | {"PYTHONIOENCODING": "utf-8"})

    def test_recompute_preserves_protected_values_backs_up_and_is_idempotent(self):
        with self.db.write() as conn:
            locked = self.teacher(conn, "锁定", detail="分子动力学", keywords="人工核对", locked=True)
            cleaned = self.teacher(conn, "有旧词", detail="方向一：量子计算", keywords="方向一：量子计算")
            filled = self.teacher(conn, "缺关键词", detail="（一）教育经济学")
            retained = self.teacher(conn, "保留旧词", detail="旨在推进交叉研究", keywords="既有可靠词条")
            normalized = self.teacher(conn, "规范格式", keywords="AI、 ai，Machine Learning, machine   learning")
            stable = self.teacher(conn, "无改动", detail="量子计算", keywords="量子计算")
        original = self.rows()

        preview = self.command("--dry-run")
        self.assertEqual(preview.returncode, 0, preview.stderr)
        expected = {"total": 6, "updated": 3, "filled": 1, "rewritten": 1, "normalized": 1,
                    "locked_skipped": 1, "empty_kept": 1, "unchanged": 1}
        preview = json.loads(preview.stdout)
        self.assertEqual({key: preview[key] for key in expected}, expected)
        self.assertEqual(self.rows(), original)
        self.assertIsNone(preview["backup"])
        self.assertFalse((self.path.parent / "backups").exists())
        self.assertIn({"id": retained, "record_code": original[retained]["record_code"], "reason": "empty_kept",
                       "old": "既有可靠词条", "new": "既有可靠词条"}, preview["samples"])

        run = self.command()
        self.assertEqual(run.returncode, 0, run.stderr)
        result = json.loads(run.stdout)
        self.assertEqual({key: result[key] for key in expected}, expected)
        self.assertEqual(result["samples"], preview["samples"])
        backup = Path(result["backup"])
        self.assertTrue(backup.is_file())
        with closing(sqlite3.connect(backup.as_uri() + "?mode=ro", uri=True)) as conn:
            self.assertEqual(conn.execute("pragma quick_check").fetchall(), [("ok",)])
            for record_id, data in conn.execute('select id, "values" from kb_faculty'):
                self.assertEqual(json.loads(data), original[record_id]["values"])

        current = self.rows()
        for record_id, keywords in {cleaned: "量子计算", filled: "教育经济学",
                                    normalized: "AI,Machine Learning"}.items():
            previous = original[record_id]
            self.assertNotEqual(current[record_id]["updated_at"], previous["updated_at"])
            self.assertEqual(current[record_id], previous | {
                "updated_at": current[record_id]["updated_at"],
                "values": previous["values"] | {"研究方向关键词": keywords},
            })
        for record_id in (locked, retained, stable):
            self.assertEqual(current[record_id], original[record_id])

        repeated = backfill_faculty_keywords(self.db)
        self.assertEqual(repeated["updated"], 0)
        self.assertIsNone(repeated["backup"])
        self.assertEqual(self.rows(), current)

    def test_generated_detail_only_normalizes_existing_keywords(self):
        with self.db.write() as conn:
            normalized = self.teacher(conn, "模板含旧词", detail="本地关联专利涉及核磁共振等主题。",
                                      keywords="核磁共振、波谱学，核磁共振")
            stable = self.teacher(conn, "模板已规范", detail="本地关联专利涉及抗肿瘤化合物等主题。",
                                  keywords="抗肿瘤化合物")
            empty = self.teacher(conn, "模板无旧词", detail="本地关联论文和专利涉及生态修复、环境毒理学等主题。")
        original = self.rows()

        report = backfill_faculty_keywords(self.db)
        self.assertEqual((report["updated"], report["normalized"], report["rewritten"], report["filled"]), (1, 1, 0, 0))
        current = self.rows()
        self.assertEqual(current[stable], original[stable])
        self.assertEqual(current[empty], original[empty])
        self.assertEqual(current[normalized], original[normalized] | {
            "updated_at": current[normalized]["updated_at"],
            "values": original[normalized]["values"] | {"研究方向关键词": "核磁共振,波谱学"},
        })
        self.assertEqual(backfill_faculty_keywords(self.db)["updated"], 0)

    def test_optional_linked_fill_and_explicit_database_requirement(self):
        with self.db.write() as conn:
            teacher = self.teacher(conn, "关联教师")
            _, paper = upsert_entry(conn, None, Entry("papers", "work", {
                "论文标题": "潮汐泥沙输运", "技术领域关键词": "泥沙输运",
            }, ""), return_id=True)
            conn.execute(paper_faculty.insert().values(
                paper_id=paper, faculty_id=teacher, author_name="关联教师", source_id="", author_ref="",
                evidence="author_id",
            ))
        rejected = self.command(explicit=False)
        self.assertEqual(rejected.returncode, 2)
        self.assertIn("--db", rejected.stderr)
        self.assertEqual(backfill_faculty_keywords(self.db)["updated"], 0)
        optional = backfill_faculty_keywords(self.db, from_linked_works=True)
        self.assertEqual((optional["filled"], optional["linked_filled"]), (1, 1))
        self.assertEqual(self.rows()[teacher]["values"]["研究方向关键词"], "泥沙输运")
        self.assertIsNone(self.rows()[teacher]["values"]["研究方向详述"])
        self.assertEqual(backfill_faculty_keywords(self.db, from_linked_works=True)["updated"], 0)

    def test_backup_failure_aborts_write(self):
        with self.db.write() as conn:
            self.teacher(conn, "测试", detail="量子计算")
        before = self.rows()
        with patch.object(self.db, "backup_existing", side_effect=OSError("backup failed")):
            with self.assertRaisesRegex(OSError, "backup failed"):
                backfill_faculty_keywords(self.db)
        self.assertEqual(self.rows(), before)
