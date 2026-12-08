import gzip
import unittest
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory

from openpyxl import load_workbook
from sqlalchemy import insert, select, update

from app.collectors.openalex import paper_values
from app.collectors.transfer import clean_transfer_amounts
from app.db import Database, digest, now, paper_org, records, snapshots, sources
from app.export import column_names, excel_file
from app.importer import import_xlsx
from app.paper_authors import name_key
from app.paper_cnki import CNKI, CNKI_KEY
from app.school_data_backfill import backfill_school_data
from app.schema import SPECS
from app.store import Entry, Unit, sync_units, units, upsert_entry


class SchoolDataBackfill(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.db = Database(Path(folder.name) / "school.sqlite3")
        self.addCleanup(self.db.engine.dispose)
        self.db.initialize()

    @staticmethod
    def add(conn, kind, key, values, source=None, unit=None):
        return upsert_entry(conn, source, Entry(kind, key, values, "", org_id=unit), return_id=True)[1]

    def test_openalex_keeps_mathematical_text_and_splits_marked_authors(self):
        markup = "<p>Meiqi Peng<sup>1</sup>, Yutong Li<sup>2</sup></p>"
        parsed = paper_values({
            "title": "An &amp;amp; <i>H<sub>2</sub>O</i> test",
            "abstract_inverted_index": {"<AbstractText>First": [0], "&amp;": [1], "second</AbstractText>": [2],
                                        "<jats:p>Third.</jats:p>": [3],
                                        "<CopyrightInformation>copyright</CopyrightInformation>": [4]},
            "authorships": [{"author": {"display_name": markup}, "is_corresponding": True},
                            {"author": {"display_name": "Zhang, Wei"}}],
        })
        self.assertEqual(parsed["论文标题"], "An & H_2O test")
        self.assertEqual(parsed["技术摘要"], "First & second Third.")
        self.assertEqual(parsed["第一作者"], "Meiqi Peng")
        self.assertEqual(parsed["作者"], "Meiqi Peng,Yutong Li,Zhang, Wei")
        self.assertEqual(parsed["通讯作者/联系人"], "Meiqi Peng,Yutong Li")
        parsed = paper_values({"title": "x < 3 & y", "authorships": [{"author": {"display_name": markup}}]})
        self.assertEqual(parsed["论文标题"], "x < 3 & y")
        self.assertIsNone(parsed["通讯作者/联系人"])

    def test_transfer_spacing_is_limited_to_amounts(self):
        self.assertEqual(clean_transfer_amounts("拟作价 7 0万元，AI Lab 和 2026 年，另有 5 0 万元"),
                         "拟作价 70万元，AI Lab 和 2026 年，另有 50 万元")
        self.assertEqual(clean_transfer_amounts("ISBN 1 2 3 4，AI Lab"), "ISBN 1 2 3 4，AI Lab")

    def test_backfill_uses_raw_cnki_order_preserves_locks_and_writes_backup_once(self):
        key = CNKI_KEY + digest(name_key("有原件"))
        markup = "<p>Meiqi Peng<sup>1</sup>, Yutong Li<sup>2</sup></p>"
        with self.db.write() as conn:
            conn.execute(insert(sources).values(id=CNKI, label="知网导出", cron=""))
            source = self.add(conn, "papers", key, {"论文标题": "有原件", "作者": "乙老师;甲老师"}, CNKI)
            fallback = self.add(conn, "papers", "cnki-fallback", {"论文标题": "无原件", "作者": "张一;王二"}, CNKI)
            table = records["papers"]
            self.assertEqual(conn.scalar(select(table.c["values"]).where(table.c.id == fallback))["第一作者"], "张一")
            for record_id in (source, fallback):
                values = conn.scalar(select(table.c["values"]).where(table.c.id == record_id))
                del values["第一作者"]
                conn.execute(update(table).where(table.c.id == record_id).values(values=values))
            source_text = "SrcDatabase-来源库: 期刊\nTitle-题名: 有原件\nAuthor-作者: 甲老师;乙老师\n"
            stamp = now()
            conn.execute(insert(snapshots).values(source_id=CNKI, url="file:fixture", request_key="fixture",
                content_hash=digest(source_text), content_type="text/plain", http_status=200, fetched_at=stamp,
                last_seen_at=stamp, content_gzip=gzip.compress(source_text.encode())))
            paper = self.add(conn, "papers", "markup", {"论文标题": "旧数据"})
            conn.execute(update(table).where(table.c.id == paper).values(locked_fields=["技术摘要"],
                values={"论文标题": "<i>旧数据</i>", "技术摘要": "<p>人工保留</p>",
                        "作者": markup, "第一作者": markup, "通讯作者/联系人": markup}))
            project = self.add(conn, "projects", "project", {"项目名称": "成果转化", "备注": "拟作价7 0万元"},
                               "ecnu_kjc_transfer")
            teacher = self.add(conn, "faculty", "teacher", {"姓名": "测试甲", "研究方向关键词": "测试甲,理学博士,教授,博士生导师"})
            preserved = self.add(conn, "faculty", "research", {"姓名": "海洋", "研究方向关键词": "海洋生态学"})

        preview = backfill_school_data(self.db, dry_run=True)
        self.assertEqual(preview["updated_by_kind"], {"papers": 3, "projects": 1, "faculty": 1})
        self.assertEqual(preview["cnki_first_author_sources"], {"snapshot": 1, "author_field": 1})
        self.assertEqual(preview["locked_skipped"]["papers"], {"技术摘要": 1})
        result = backfill_school_data(self.db)
        self.assertEqual(result["updated"], 5)
        self.assertTrue(Path(result["backup"]).is_file())
        self.assertEqual(result["faculty_cases"][0]["after"], None)
        backup = Database(result["backup"])
        self.addCleanup(backup.engine.dispose)

        def values(db, kind, record_id):
            table = records[kind]
            with db.engine.connect() as conn:
                return conn.scalar(select(table.c["values"]).where(table.c.id == record_id))

        self.assertNotIn("第一作者", values(backup, "papers", source))
        self.assertEqual(values(self.db, "papers", source)["第一作者"], "甲老师")
        self.assertEqual(values(self.db, "papers", source)["作者"], "乙老师;甲老师")
        self.assertEqual(values(self.db, "papers", fallback)["第一作者"], "张一")
        self.assertEqual(values(self.db, "papers", paper), {"论文标题": "旧数据", "技术摘要": "<p>人工保留</p>",
            "作者": "Meiqi Peng,Yutong Li", "第一作者": "Meiqi Peng", "通讯作者/联系人": "Meiqi Peng,Yutong Li"})
        self.assertEqual(values(self.db, "projects", project)["备注"], "拟作价70万元")
        self.assertIsNone(values(self.db, "faculty", teacher)["研究方向关键词"])
        self.assertEqual(values(self.db, "faculty", preserved)["研究方向关键词"], "海洋生态学")
        again = backfill_school_data(self.db)
        self.assertEqual((again["updated"], again["backup"]), (0, None))

    def test_school_excel_standard_columns_and_legacy_auxiliary_round_trip(self):
        sync_units(self.db, [Unit("b", "乙学院", "学院"), Unit("a", "甲学院", "学院")])
        unit = {row["name"]: row["id"] for row in units(self.db)}
        with self.db.write() as conn:
            self.add(conn, "faculty", "teacher", {"姓名": "核对教师"}, unit=unit["甲学院"])
            paper = self.add(conn, "papers", "paper", {"论文标题": "核对论文"}, unit=unit["甲学院"])
            patent = self.add(conn, "patents", "patent", {"专利名称": "核对专利", "专利号": "202410000001.2"}, unit=unit["甲学院"])
            self.add(conn, "projects", "project", {"项目名称": "核对项目"}, unit=unit["乙学院"])
            conn.execute(update(records["papers"]).where(records["papers"].c.id == paper).values(review_status="approved"))
            conn.execute(update(records["patents"]).where(records["patents"].c.id == patent).values(review_status="ignored"))
            conn.execute(insert(paper_org).values(paper_id=paper, unit_id=unit["乙学院"]))
        content = excel_file(self.db, None, kind="research")
        legacy = BytesIO()
        book = load_workbook(BytesIO(content))
        try:
            self.assertEqual(book.sheetnames, ["师资信息", "专利清单", "论文数据", "学院项目"])
            for kind, sheet in zip(("faculty", "patents", "papers", "projects"), book):
                expected = SPECS[kind].fields + (("关联院系",) if kind == "faculty" else ())
                self.assertEqual(tuple(cell.value for cell in sheet[1]), expected)
                self.assertEqual(column_names(kind), expected)
                if kind == "faculty":
                    self.assertEqual(sheet.cell(2, len(expected)).value, "甲学院")
                columns = [] if kind == "faculty" else ["关联院系"]
                if kind in ("patents", "papers"):
                    columns.append("关联教师")
                columns.append("审核状态")
                for index, label in enumerate(columns, len(expected) + 1):
                    sheet.cell(1, index, label)
                    sheet.cell(2, index, "不存在的院系、甲学院" if label == "关联院系" else "待审核")
                    sheet.cell(3, index, "仅辅助列也不应触发导入")
            book.save(legacy)
        finally:
            book.close()
        for payload in (content, legacy.getvalue()):
            result = import_xlsx(self.db, BytesIO(payload))
            self.assertEqual(result["errors"], [])
            self.assertEqual(result["ignored_columns"], {})
            self.assertEqual(sum(t["will_update"] + t["will_insert"] for t in result["tables"].values()), 0)
            self.assertEqual(sum(t["will_skip"] for t in result["tables"].values()), 4)
