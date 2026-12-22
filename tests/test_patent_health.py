import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch
from scripts.patent_incopat import compare

from scripts.patent_health import (INVALID, OK, TRANSFER, acquire, assess, classify,
                                   parse, read_records, report)


class PatentHealthTests(unittest.TestCase):
    def test_incopat_us_numbers_and_exact_school_owner(self):
        pub = "US12342095B2"
        records = [("P1", {"公开/公告号": pub, "申请号": "US15/346,743"})]

        def check(owner, app="US15346743"):
            row = next(compare(records, [("file", (pub, app, "", owner, "有效", "授权", "", ""))]))
            return row[3], row[8]

        school = "East China Normal University"
        self.assertEqual(check(school), ("双号一致", "单独持有"))
        self.assertEqual(check("Other Co., Ltd.; " + school), ("双号一致", "共同持有"))
        self.assertEqual(check("Chongqing Institute Of " + school)[1], "未列华东师大")
        self.assertEqual(check(school, "US15346744")[0], "申请号待核")

    number = "CN116675222B"
    app = "CN202310699603.4"

    def setUp(self):
        self.doc = dict(number=self.number, status="Active", application=self.app,
                        owners=["Other", "East China Normal University"])

    def status(self, **changes):
        return classify(self.doc | changes, self.number, self.app)

    def test_owner_and_events(self):
        self.assertEqual(self.status(), OK)
        self.assertEqual(self.status(owners=["Other"]), TRANSFER)
        self.assertEqual(self.status(owners=[], original=["East China Normal University"]), "缺少当前权利人")
        self.assertEqual(self.status(status="Expired - Fee Related"), INVALID)
        self.assertNotEqual(self.status(events=["2025-02-01 CF01 Termination"]), OK)
        self.assertNotEqual(self.status(application="CN202310699603.5"), OK)
        self.assertNotEqual(self.status(number="CN116675222A"), OK)

    def test_publication_is_not_a_missing_identifier(self):
        for n in ("CN121528452A", "EP4792833A1", "JP2026536995A"):
            self.assertEqual(assess(Path("."), {"公开/公告号": n}, 7, {}, [])["核验结果"],
                             "申请已公开，待查授权")

    def test_parse(self):
        raw = b'<dd itemprop="publicationNumber">CN116675222B</dd><dd itemprop="status">Active</dd>'
        self.assertEqual(parse(raw, self.number)["status"], "Active")
        with self.assertRaises(ValueError):
            parse(raw, "CN123456789B")

    def test_readonly_report(self):
        with tempfile.TemporaryDirectory() as folder:
            db = Path(folder) / "t.db"
            with closing(sqlite3.connect(db)) as conn:
                conn.execute('create table kb_patents(id integer,record_code text,"values" text)')
                conn.execute("create table raw_snapshots(source_id,url,content_gzip,last_seen_at,http_status)")
                conn.execute("insert into kb_patents values(1,'P1','{}')")
                conn.commit()
            before = db.read_bytes()
            rows = read_records(db)
            self.assertEqual(report(db, rows, 7)["results"]["无可用编号"], 1)
            self.assertEqual(before, db.read_bytes())

    def test_history_cannot_confirm_current_owner(self):
        with tempfile.TemporaryDirectory() as folder:
            row = assess(Path(folder), {"公开/公告号": self.number, "申请号": self.app}, 7,
                         {self.number: ("ACTIVE", "202310699603", "2026-11-26")}, [])
            self.assertEqual(row["核验结果"], "仅历史快照，待复核")

    def test_rate_limit_stops_future_requests(self):
        with tempfile.TemporaryDirectory() as folder, patch("httpx.Client.get") as get:
            get.return_value.status_code = 429
            acquire(Path(folder), Path(folder), [self.number, "CN111111111B"], 7)
            self.assertEqual(get.call_count, 1)
            record = Path(folder) / (self.number + ".json")
            self.assertIn("限制", json.loads(record.read_text("utf8"))["error"])
