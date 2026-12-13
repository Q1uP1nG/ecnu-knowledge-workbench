import csv
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

import httpx

from scripts import faculty_qwen_pilot as q


class FacultyQwenPilot(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.out = root / "pilot"
        db, review = root / "input.db", root / "groups.csv"
        conn = sqlite3.connect(db)
        self.addCleanup(conn.close)
        conn.execute("CREATE TABLE kb_faculty(id, source_url, [values], source_id, is_manual_locked, "
                     "review_status, locked_fields)")
        with review.open("w", encoding="utf8", newline="") as f:
            writer = csv.writer(f)
            writer.writerow(["师资编号", "初筛结果"])
            for i in range(100):
                if i < 75:
                    writer.writerow([i, "优先核查" if i < 50 else "疑似误报"])
                values = {"姓名": "测试老师", "研究方向详述": f"测试老师研究方向第{i}项。欢迎联系 user@demo.cn 报考！"}
                conn.execute("INSERT INTO kb_faculty VALUES(?,?,?,'ecnu_faculty',0,'pending','[]')",
                             (i, "https://faculty.ecnu.edu.cn/test", q.encode(values)))
        conn.commit()
        before = db.read_bytes()
        self.summary = q.prepare(db, review, self.out)
        self.assertEqual(before, db.read_bytes())
        self.rows = [json.loads(s) for s in (self.out / "requests.jsonl").read_text(encoding="utf8").splitlines()]
        self.path = self.out / "responses.jsonl"

    def response(self, row, labels="RW"):
        return q.encode({"custom_id": row["custom_id"], "response": {"status_code": 200, "body": {
            "usage": {"prompt_tokens": 100, "completion_tokens": 10},
            "choices": [{"finish_reason": "stop", "message": {"content": q.encode({"labels": labels})}}]}}})

    def test_batch_protocol_and_redaction(self):
        def handler(r):
            path = r.url.path
            prefix = "/compatible-mode/v1/"
            if path == prefix + "files":
                for term in ("测试老师", "demo.cn", "优先核查", "source_url", "custom_secret"):
                    self.assertNotIn(term.encode(), r.content)
                return httpx.Response(200, json={"id": "file-1"})
            if path == prefix + "batches":
                self.assertEqual(json.loads(r.content)["endpoint"], q.ROUTE)
                return httpx.Response(200, json={"id": "job-1"})
            if path == prefix + "batches/job-1":
                return httpx.Response(200, json={"id": "job-1", "input_file_id": "file-1",
                                                 "status": "completed", "output_file_id": "res"})
            self.assertEqual(path, prefix + "files/res/content")
            return httpx.Response(200, text="\n".join(self.response(row) for row in reversed(self.rows)))

        with httpx.Client(transport=httpx.MockTransport(handler), base_url=q.BASE) as client:
            with self.assertRaises(ValueError):
                q.remote(self.out, "submit", client, "bad")
            q.remote(self.out, "submit", client, self.summary["sha256"])
            with self.assertRaises(FileExistsError):
                q.remote(self.out, "submit", client, self.summary["sha256"])
            stats = q.remote(self.out, "fetch", client)["metrics"]
            self.assertEqual(stats["success"], 100)
            self.assertEqual(stats["usage_cny"], 0.0014)
            self.assertIsNone(stats["accuracy"])

    def test_partial_coverage_and_malformed_labels(self):
        self.path.write_text("\n".join(self.response(r, s) for r, s in zip(self.rows, ["RW", "R", "RX"])))
        stats = q.score(self.out, self.path)
        self.assertEqual(stats["success"], 1)
        self.assertEqual(len(stats["errors"]), 99)
        self.path.write_text("\n".join([self.response(self.rows[0])] * 2))
        with self.assertRaises(ValueError):
            q.score(self.out, self.path)

    def test_wrong_label_and_duplicate_input_tampering(self):
        gold = self.out / "gold.csv"
        gold.write_text(gold.read_text(encoding="utf-8-sig").replace(",0,,", ",0,A,"), encoding="utf8")
        self.path.write_text("\n".join(self.response(r) for r in self.rows))
        stats = q.score(self.out, self.path)
        self.assertEqual(stats["works_at_risk"], 100)
        self.assertEqual(stats["accuracy"], 0)
        (self.out / "requests.jsonl").write_bytes(b"changed")
        with self.assertRaises(ValueError):
            q.remote(self.out, "submit", None, self.summary["sha256"])
