import hashlib
import json
import sqlite3
from collections import Counter
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from sqlalchemy import select, update

from app.db import Database, records, tombstones
from app.enrich import FACULTY_KEYWORDS
from app.faculty_keyword_import import MODEL, SETTINGS, apply_faculty_keyword_results
from app.store import Entry, upsert_entry


class FacultyKeywordImportTest(TestCase):
    def setUp(self):
        folder = Path(self.enterContext(TemporaryDirectory()))
        self.db = Database(folder / "workbench.sqlite3")
        self.addCleanup(self.db.engine.dispose)
        self.db.initialize()
        self.directory = folder / "artifacts"
        self.directory.mkdir()

    def profile(self, key, detail, *, old="既有词", host="faculty.ecnu.edu.cn"):
        table = records["faculty"]
        with self.db.write() as conn:
            _, record_id = upsert_entry(conn, None, Entry("faculty", key, {
                "姓名": key, FACULTY_KEYWORDS: old, "研究方向详述": detail,
                "职称": "教授", "代表性成果": "旧代表成果",
            }, f"https://{host}/{key}"), return_id=True)
            row = conn.execute(select(table).where(table.c.id == record_id)).mappings().one()
        return {"id": record_id, "code": row["record_code"], "updated_at": row["updated_at"],
                "source": detail, "old_keywords": old, "truncated": False}

    @staticmethod
    def result(source, *terms, error=None):
        base = {"id": source["id"], "code": source["code"], "group": "nothink", "model": MODEL,
                "finish_reason": "length" if error else "stop",
                "accepted": [{"term": term, "evidence": source["source"]} for term in terms]}
        return base | ({"error": error} if error else {})

    def files(self, inputs, results):
        manifest = {"model": MODEL, "settings": SETTINGS, "rows": len(inputs), "completed": len(results),
                    "counts": {"eligible": len(inputs)}, "statuses": dict(Counter(
                        row.get("error") or ("usable" if row["accepted"] else "empty") for row in results))}
        for filename, key, rows in (("inputs.jsonl", "input_sha256", inputs),
                                    ("results.jsonl", "results_sha256", results)):
            raw = "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows).encode("utf-8")
            (self.directory / filename).write_bytes(raw)
            manifest[key] = hashlib.sha256(raw).hexdigest()
        (self.directory / "summary.json").write_text(json.dumps(manifest), encoding="utf-8")

    def faculty(self):
        table = records["faculty"]
        with self.db.engine.connect() as conn:
            return {row["id"]: dict(row) for row in conn.execute(select(table)).mappings()}

    def test_preview_apply_backup_idempotence_and_delimiter_round_trip(self):
        topics = ("Agent (Optimization, RL, MARL, LLM-based) and Applications",
                  "城市污水、雨水排水管网系统优化", "人工智能")
        source = self.profile("写入", "\n".join(topics))
        self.files([source], [self.result(source, *topics)])
        original = self.faculty()
        during_preview = apply_faculty_keyword_results(self.db, self.directory, dry_run=True)
        self.assertEqual(during_preview["updated"], 1)
        self.assertIsNone(during_preview["backup"])
        self.assertEqual(self.faculty(), original)
        self.assertFalse((self.db.path.parent / "backups").exists())

        applied = apply_faculty_keyword_results(self.db, self.directory)
        self.assertEqual(applied["updated"], 1)
        id_ = source["id"]
        old, new = original[id_], self.faculty()[id_]
        expected = ",".join(topics)
        self.assertEqual(new["values"][FACULTY_KEYWORDS], expected)
        self.assertNotEqual(new["updated_at"], old["updated_at"])
        self.assertEqual(new, old | {"updated_at": new["updated_at"],
                                     "values": old["values"] | {FACULTY_KEYWORDS: expected}})
        backup = Path(applied["backup"])
        self.assertTrue(backup.is_file())
        with closing(sqlite3.connect(backup.as_uri() + "?mode=ro", uri=True)) as conn:
            self.assertEqual(conn.execute("PRAGMA quick_check").fetchone(), ("ok",))
            values = conn.execute('SELECT "values" FROM kb_faculty WHERE id=?', (id_,)).fetchone()[0]
            self.assertEqual(json.loads(values), old["values"])
        repeated = apply_faculty_keyword_results(self.db, self.directory)
        self.assertEqual((repeated["updated"], repeated["unchanged"]), (0, 1))
        self.assertIsNone(repeated["backup"])
        self.assertEqual(self.faculty()[id_], new)
        legacy = f"{topics[0]},（{topics[1]}）,{topics[2]}"
        table = records["faculty"]
        with self.db.write() as conn:
            conn.execute(update(table).where(table.c.id == id_).values(
                values=new["values"] | {FACULTY_KEYWORDS: legacy}))
        replay = apply_faculty_keyword_results(self.db, self.directory, dry_run=True)
        self.assertEqual((replay["updated"], replay["unchanged"], replay["conflicts"]), (0, 1, 0))
        self.assertEqual(self.faculty()[id_]["values"][FACULTY_KEYWORDS], legacy)

    def test_safe_skips_and_both_snapshot_guards(self):
        source = {name: self.profile(name, "凝聚态物理") for name in
                  ("locked", "blocked", "changed_at", "changed_values", "truncated", "empty", "error",
                   "invalid", "wrong_code", "missing", "eligible")}
        source["ineligible"] = self.profile("外部来源", "凝聚态物理", host="example.invalid")
        source["truncated"]["truncated"] = True
        source["wrong_code"]["code"] = "other"
        table = records["faculty"]
        with self.db.write() as conn:
            def modify(name, **fields):
                conn.execute(update(table).where(table.c.id == source[name]["id"]).values(**fields))
            modify("locked", locked_fields=[FACULTY_KEYWORDS])
            modify("changed_at", updated_at="2099-01-01T00:00:00+00:00")
            current = conn.scalar(select(table.c["values"]).where(table.c.id == source["changed_values"]["id"]))
            modify("changed_values", values=current | {FACULTY_KEYWORDS: "并发修改"})
            conn.execute(tombstones.insert().values(kind="faculty", key="blocked"))
            conn.execute(table.delete().where(table.c.id == source["missing"]["id"]))

        results = [self.result(row, "凝聚态物理") for row in source.values()]
        for row in results:
            if row["id"] == source["empty"]["id"]:
                row["accepted"] = []
            elif row["id"] == source["error"]["id"]:
                row.update(self.result(source["error"], error="incomplete_generation"))
            elif row["id"] == source["invalid"]["id"]:
                row["accepted"][0]["evidence"] = "凝聚态物理的扩写"
        self.files(source.values(), results)
        original = self.faculty()
        applied = apply_faculty_keyword_results(self.db, self.directory)
        self.assertEqual((applied["updated"], applied["conflicts"], applied["skipped"]), (1, 4, 7))
        self.assertEqual(applied["reasons"], {"locked": 1, "blocked": 1, "snapshot_conflict": 2,
                         "truncated": 1, "empty": 1, "model_error": 1, "invalid_evidence_or_term": 1,
                         "identity_conflict": 2, "ineligible": 1})
        self.assertEqual({rid: row for rid, row in self.faculty().items() if rid != source["eligible"]["id"]},
                         {rid: row for rid, row in original.items() if rid != source["eligible"]["id"]})

    def test_invalid_artifact_or_failed_backup_leaves_database_unchanged(self):
        source = self.profile("哈希测试", "结构药理学")
        row = self.result(source, "结构药理学")
        self.files([source], [row])
        original = self.faculty()
        with (self.directory / "results.jsonl").open("ab") as stream:
            stream.write(b"\n")
        with self.assertRaisesRegex(ValueError, "SHA-256"):
            apply_faculty_keyword_results(self.db, self.directory)
        self.files([source], [row | {"code": "wrong"}])
        with self.assertRaisesRegex(ValueError, "记录编号"):
            apply_faculty_keyword_results(self.db, self.directory)
        self.files([source, source], [row, row])
        with self.assertRaisesRegex(ValueError, "重复"):
            apply_faculty_keyword_results(self.db, self.directory)
        self.files([source], [row])
        with patch.object(self.db, "backup_existing", side_effect=OSError("backup failed")):
            with self.assertRaisesRegex(OSError, "backup failed"):
                apply_faculty_keyword_results(self.db, self.directory)
        self.assertEqual(self.faculty(), original)
