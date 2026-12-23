import csv
import json
import sqlite3
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from app.collectors.patent_discovery import extract
from scripts.patent_discovery import preview
from test_policy_documents import policy_pdf


class PatentDiscovery(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.db = self.root / "db.sqlite3"
        conn = sqlite3.connect(self.db)
        self.addCleanup(conn.close)
        with conn:
            conn.executescript("""
                CREATE TABLE kb_faculty(record_code,source_url,"values");
                CREATE TABLE kb_patents(id,record_code,number_key,unique_key,"values");
                CREATE TABLE patent_keys(key,record_id);
                CREATE TABLE patent_publications(full_number,patent_id);
                CREATE TABLE record_tombstones(kind,key);
                CREATE TABLE patent_revoked_keys(key);
                INSERT INTO kb_patents VALUES(1,'P1',NULL,'title:test','{}');
                INSERT INTO patent_keys VALUES('patent:202310699603',1);
                INSERT INTO patent_publications VALUES('CN116675222B',1);
                INSERT INTO record_tombstones VALUES('patents','patent:202011100806.X');
                INSERT INTO record_tombstones VALUES('patents','patent:222994066');
                INSERT INTO patent_revoked_keys VALUES('patent-document:CN309351334S');
            """)
            for code in ("F1", "F2"):
                conn.execute("INSERT INTO kb_faculty VALUES(?,?,?)", (code, "https://example.org/" + code,
                    json.dumps({"代表性成果": "ZL202310699603.4. 202011100806.x，CN202421699271.6。US12342095B2"})))

    def test_number_formats_and_doi(self):
        self.assertEqual([k for k, _ in extract(
            "ＺＬ２０２３１０６９９６０３．４. 202310699603.5 202310699603 CN 222994066 U "
            "US010670806B2 10.1021/jp045109y CN111111111A CN11065822B", "faculty", "")], [
            ("application", "CN202310699603.4"), ("invalid", "202310699603.5"),
            ("publication", "CN222994066U"), ("publication", "US10670806B2"), ("uncertain", "CN11065822B")])

    def test_read_only_deduplication_and_separate_namespaces(self):
        path = self.root / "brief.txt"
        path.write_text("CN116675222B CN222994066U CN309351334S\f"
                        "US12342095B2 | 样本 | 张三 | 材料学院 | 发明\nUS116675222B2\n202421699271.6", encoding="utf-8")
        before = self.db.read_bytes()
        output, stats = preview(self.db, self.root, [path, path], expected=5)
        self.assertEqual(stats["counts"], {"existing": 2, "blocked": 2, "candidate": 3, "review": 1})
        self.assertFalse(stats["warnings"])
        evidence = {r["number"]: r for r in self.read_json(output / "evidence.jsonl")}
        self.assertEqual(evidence["CN202310699603.4"]["records"], ["P1"])
        us = evidence["US12342095B2"]["evidence"]
        self.assertEqual(len(us), 3)
        self.assertEqual((us[0]["page"], us[0]["unit"]), (2, "材料学院"))
        queue = self.read_json(output / "queue.jsonl")
        self.assertEqual({r["number"] for r in queue}, {"CN202421699271.6", "US12342095B2", "US116675222B2"})
        self.assertTrue(all(set(r) == {"number", "kind", "jurisdiction"} for r in queue))
        repeat, _ = preview(self.db, self.root, [path])
        self.assertEqual((output / "queue.jsonl").read_bytes(), (repeat / "queue.jsonl").read_bytes())
        self.assertEqual(before, self.db.read_bytes())

    def test_pdf_and_partial_source_warning(self):
        path = self.root / "brief.pdf"
        path.write_bytes(policy_pdf(["CN222994066U", "US12342095B2"]))
        output, stats = preview(self.db, self.root, [path, self.root / "missing.pdf"], False, expected=3)
        self.assertEqual(stats["counts"], {"blocked": 1, "candidate": 1})
        self.assertEqual(len(stats["warnings"]), 2)
        self.assertEqual(self.read_json(output / "evidence.jsonl")[0]["evidence"][0]["page"], 1)

    def test_csv_formula_and_incomplete_rows(self):
        path = self.root / "brief.txt"
        path.write_text("=1+2 CN222994066U\nCN309351334S | 部分标题 | 张三", encoding="utf-8")
        output, _ = preview(self.db, self.root, [path], False)
        with (output / "review.csv").open(encoding="utf-8-sig") as file:
            rows = list(csv.DictReader(file))
        self.assertTrue(rows[0]["原文片段"].startswith("'="))
        self.assertFalse(rows[1]["院系线索"])

    def test_missing_db_is_not_created(self):
        missing = self.root / "never.sqlite3"
        with self.assertRaises(sqlite3.OperationalError):
            preview(missing, self.root)
        self.assertFalse(missing.exists())

    def test_conflicts_and_aliases_do_not_enter_the_queue(self):
        conn = sqlite3.connect(self.db)
        self.addCleanup(conn.close)
        with conn:
            conn.executescript("""
                INSERT INTO kb_patents VALUES(2,'P2','patent:202310699603.4','title:second','{}');
                INSERT INTO patent_keys VALUES('patent:US12345678',2);
                INSERT INTO record_tombstones VALUES('patents','patent:US010670806');
                INSERT INTO patent_publications VALUES('US012342095B2',1);
            """)
        brief = self.root / "extra.txt"
        brief.write_text("CN202310699603.4 US12345678B2 US10670806B2 US12342095B2", encoding="utf-8")
        out, summary = preview(self.db, self.root, [brief], False)
        self.assertEqual(summary["counts"], {"blocked": 1, "review": 2, "existing": 1})
        self.assertEqual((out / "queue.jsonl").read_bytes(), b"")

    def read_json(self, path):
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
