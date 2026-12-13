import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from bs4 import BeautifulSoup
from sqlalchemy import select, update

from app.attachments import Original, register_original
from app.collectors.faculty import FacultyCollector
from app.db import Database, faculty_keyword_states, records
from app.faculty_sections import classify_sections
from app.store import Entry, upsert_entry
from scripts.repair_faculty_sections import apply_plan, preview


class FacultySections(unittest.TestCase):
    def test_faculty_multilingual_resume_and_reference_preservation(self):
        results = ("【教育经历】\n2019年入学\n二、发表论文\n《教育经历不等于教育经验》，2024年\n"
                   "社会兼职\n某学会理事\nResearch field:\nEcology\nAchievements:\n1）A paper, 2022")
        value = classify_sections("植物生态", results)
        self.assertEqual(value.results, "二、发表论文\n《教育经历不等于教育经验》，2024年\nAchievements:\n1）A paper, 2022")
        self.assertEqual(value.research, "植物生态")

    def test_faculty_filters_recruitment_and_resumes(self):
        value = classify_sections("教育背景及工作经历：\n2010 学士\n研究方向：\n物理\n【招生信息】\n招生简章", "")
        self.assertEqual(value.research, "物理")
        value = classify_sections("欢迎同学报考！\n研究方向包括：\n动物生态\n学生去向：\n甲同学", "")
        self.assertEqual(value.research, "动物生态")
        self.assertFalse(value.results)

    def test_faculty_preserves_facts_in_mixed_paragraph(self):
        value = classify_sections("人工智能", "张某，男，教授。发表论文两篇。\n学生去向：\n同学甲\n[1] A, 2024, doi: 10.1000/foo")
        self.assertEqual(value.results, "发表论文两篇。\n[1] A, 2024, doi: 10.1000/foo")
        again = classify_sections(value.research, value.results)
        self.assertEqual((value.research, value.results), (again.research, again.results))

    def test_faculty_no_recruitment_requirements_as_papers(self):
        value = classify_sections("生态学\n应聘条件\n4. 在国际期刊发表过论文；", "《招生信息》, 2018")
        self.assertEqual(value.research, "生态学")
        self.assertEqual(value.results, "《招生信息》, 2018")

    def test_faculty_nested_heading_in_panel(self):
        body = BeautifulSoup("<div><h3>研究方向</h3></div><div><h1>主要研究方向为水环境修复 。</h1>"
                             "<p>代表性成果：</p></div><h3>学术成果</h3><p>论文甲，2023</p>", "lxml")
        collector = SimpleNamespace(selectors={"research_head": "h3"})
        self.assertEqual(FacultyCollector.section_values(collector, body), ("水环境修复", "论文甲，2023"))

    def test_faculty_bilingual_header_is_not_content(self):
        body = BeautifulSoup("""
            <section><header><div><h2>研究方向</h2><p>Research Fields</p></div></header>
            <p>Computer Vision</p></section>
            <section><header><div><h2>学术成果</h2><p>Academic Achievement</p></div></header>
            <p>论文甲，2024</p></section>""", "lxml")
        collector = SimpleNamespace(selectors={"research_head": "h2"})
        self.assertEqual(FacultyCollector.section_values(collector, body), ("Computer Vision", "论文甲，2024"))

    def test_faculty_bibliography_recovers_after_news_only_inside_same_panel(self):
        body = BeautifulSoup("""
            <h3>学术成果</h3><div><p>News:</p><p>招收博士生</p>
            <p>[1] 《甲研究》，2025</p><p>[2] 《乙研究》，2024</p>
            <p>团队合影</p><p>不应保留</p></div><h3>其他</h3><p>其他信息</p>""", "lxml")
        collector = SimpleNamespace(selectors={"research_head": "h3"})
        self.assertEqual(FacultyCollector.section_values(collector, body)[1],
                         "[1] 《甲研究》，2025\n[2] 《乙研究》，2024")


class FacultySectionRepair(unittest.TestCase):
    def setUp(self):
        self.db = Database(Path(self.enterContext(tempfile.TemporaryDirectory())) / "fixture.sqlite3")
        self.addCleanup(self.db.engine.dispose)
        self.db.initialize()
        self.table = records["faculty"]

    def add_teacher(self, name):
        url = "https://faculty.ecnu.edu.cn/" + name
        fields = {"姓名": name, "研究方向详述": "水处理\n【招生信息】", "代表性成果": "论文甲，2023"}
        with self.db.write() as conn:
            _, key = upsert_entry(conn, "ecnu_faculty", Entry("faculty", url, fields, url), return_id=True)
        html = f"<html><h1>{name}</h1><p>水处理</p><p>【招生信息】</p><p>论文甲，2023</p></html>"
        register_original(self.db, "faculty", key, Original("page_html", url, "page.html", html.encode()),
                          SimpleNamespace(active=lambda conn: None))
        return key

    def test_faculty_repair_guard_and_idempotence(self):
        key = self.add_teacher("王一")
        locked = self.add_teacher("李二")
        with self.db.write() as conn:
            conn.execute(update(self.table).where(self.table.c.id == locked).values(locked_fields=["研究方向详述"]))
        plan, report = preview(self.db)
        self.assertEqual(report["changed"], 1)
        self.assertIn(locked, report["skipped"])
        self.assertTrue(Path(apply_plan(self.db, plan)).exists())
        self.assertFalse(preview(self.db)[0])
        with self.db.engine.connect() as conn:
            self.assertEqual(conn.scalar(select(faculty_keyword_states.c.faculty_id)), key)

    def test_faculty_repair_rolls_back_on_late_change(self):
        first = self.add_teacher("王一")
        second = self.add_teacher("李二")
        plan, _ = preview(self.db)
        with self.db.write() as conn:
            conn.execute(update(self.table).where(self.table.c.id == second).values(review_status="approved"))
        with self.assertRaises(ValueError):
            apply_plan(self.db, plan)
        with self.db.engine.connect() as conn:
            values = conn.scalar(select(self.table.c["values"]).where(self.table.c.id == first))
            self.assertIn("招生信息", values["研究方向详述"])

    def test_faculty_repair_detects_replaced_html(self):
        self.add_teacher("王一")
        plan, _ = preview(self.db)
        next(p for p in self.db.attachment_root.rglob("*") if p.is_file()).write_bytes(b"changed")
        with self.assertRaises(ValueError):
            apply_plan(self.db, plan)
        self.assertFalse(preview(self.db)[0])
