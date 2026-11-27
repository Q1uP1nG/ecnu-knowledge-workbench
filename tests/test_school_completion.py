import unittest
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from fastapi.testclient import TestClient
from openpyxl import load_workbook
from sqlalchemy import select, update

from app.collectors.faculty import FacultyCollector
from app.db import Database, attachments, paper_faculty, paper_org, patent_faculty, records, tombstones
from app.demo import seed
from app.main import create_app
from app.paper_faculty import link_faculty_papers
from app.patent_faculty import link_faculty_patents
from app.runner import RunManager
from app.schema import RESEARCH, SPECS
from app.store import Entry, Unit, sync_units, units, upsert_entry


class SchoolCompletion(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "workbench.sqlite3"
        self.db = Database(self.path)
        self.addCleanup(self.db.engine.dispose)
        self.db.initialize()
        sync_units(self.db, [Unit("x", "材料学院", "学院"), Unit("y", "物理学院", "学院"),
                            Unit("z", "图书馆", "直属单位")])
        self.units = {u["unit_key"]: u["id"] for u in units(self.db)}

    def teacher(self, conn, key, name, unit, **fields):
        return upsert_entry(conn, "ecnu_faculty", Entry(
            "faculty", key, {"姓名": name, "所属学院/系": "材料学院", **fields},
            f"https://faculty.ecnu.edu.cn/{key}", org_id=self.units[unit]), return_id=True)[1]

    def test_verified_supplement_only_fills_unlocked_blanks_without_duplicate(self):
        faculty = records["faculty"]
        with self.db.write() as conn:
            id1 = self.teacher(conn, "primary", "王 一", "x", 职称="教授")
            conn.execute(update(faculty).where(faculty.c.id == id1).values(
                locked_fields=["联系邮箱", "@org_unit_id"], review_status="approved", is_manual_locked=True))
            secondary = Entry("faculty", "secondary", {"姓名": "王一", "职称": "讲师", "研究方向详述": "材料科学",
                "联系邮箱": "teacher@ecnu.edu.cn"}, "https://math.ecnu.edu.cn/profile",
                org_id=self.units["x"], faculty_supplement=True)
            self.assertEqual(upsert_entry(conn, "ecnu_faculty", secondary, return_id=True), ("updated", id1))
            row = conn.execute(select(faculty)).mappings().one()
            self.assertEqual((row["unique_key"], row["source_url"], row["review_status"]),
                             ("primary", "https://faculty.ecnu.edu.cn/primary", "approved"))
            self.assertEqual(row["values"]["职称"], "教授")
            self.assertEqual(row["values"]["研究方向详述"], "材料科学")
            self.assertFalse(row["values"].get("联系邮箱"))
            self.teacher(conn, "another", "王一", "x")
            self.assertEqual(upsert_entry(conn, "ecnu_faculty", secondary, return_id=True), ("skipped", None))
            missing = Entry("faculty", "campus-failed", {"姓名": "周二", "职称": "副教授"},
                            "https://faculty.ecnu.edu.cn/missing", org_id=self.units["x"],
                            aliases=("blocked-secondary",), faculty_supplement=True)
            self.assertEqual(upsert_entry(conn, "ecnu_faculty", missing), "skipped")
            missing.allow_new_faculty = True
            conn.execute(tombstones.insert().values(kind="faculty", key="blocked-secondary"))
            self.assertEqual(upsert_entry(conn, "ecnu_faculty", missing), "skipped")
            missing.aliases = ("verified-secondary",)
            self.assertEqual(upsert_entry(conn, "ecnu_faculty", missing), "inserted")
            self.assertEqual(upsert_entry(conn, "ecnu_faculty", missing), "skipped")

    def test_single_excel_export_and_dry_run_roundtrip(self):
        seed(self.db)
        full_text = "材料科学" * 10000
        with self.db.write() as conn:
            self.teacher(conn, "long", "王一", "x", 代表性成果=full_text)
        with TestClient(create_app(self.path)) as client:
            for kind, spec in SPECS.items():
                with self.subTest(kind=kind):
                    response = client.get("/api/export/xlsx", params={"kind": kind})
                    self.assertEqual(response.status_code, 200)
                    book = load_workbook(BytesIO(response.content), read_only=True)
                    self.addCleanup(book.close)
                    self.assertEqual(book.sheetnames, [spec.sheet])
                    if spec.sheet == RESEARCH:
                        self.assertEqual(book.active["A1"].value, spec.label)
                    preview = client.post("/api/import/xlsx", files={"file": ("export.xlsx", response.content)}).json()
                    self.assertEqual(preview["errors"], [], preview)
                    self.assertEqual(preview["tables"][kind]["will_insert"], 0)
                    self.assertEqual(preview["tables"][kind]["will_update"], 0)
            response = client.get("/api/export/xlsx", params={"kind": "research"})
            with BytesIO(response.content) as stream:
                book = load_workbook(stream)
                self.assertEqual(book.sheetnames, [RESEARCH])
                for row in book.active:
                    for cell in row:
                        if "超长内容已截断" in str(cell.value):
                            cell.value = "篡改" + cell.value
                output = BytesIO()
                book.save(output)
                book.close()
            rejected = client.post("/api/import/xlsx", files={"file": ("edited.xlsx", output.getvalue())}).json()
            self.assertTrue(any("截断文本" in e["message"] for e in rejected["errors"]))

    def test_department_supplement_archives_independent_profile_and_keeps_campus_url(self):
        table = records["faculty"]
        with self.db.write() as conn:
            teacher = self.teacher(conn, "primary", "王一", "x")
        site = "https://math.ecnu.edu.cn/directory"
        detail = "https://math.ecnu.edu.cn/person"
        self.db.config["sources"]["ecnu_faculty"]["supplement_sources"] = {
            "材料学院": {"url": site, "links": ".profile[href]"},
        }
        raw = ('<meta charset="utf-8"><h1>王一</h1><main><a href="mailto:teacher@ecnu.edu.cn">邮件</a>'
               '<h2>研究方向</h2><p>材料科学</p></main>').encode()
        listing = [(site, [{"cnUrl": detail, "title": "王一"}, {"cnUrl": site + "/other", "title": "别人"}])]
        with (patch.object(FacultyCollector, "department_pages", return_value=iter(listing)),
              patch.object(FacultyCollector, "fetch_campus_page", return_value=(raw, detail)) as fetch):
            result = RunManager(self.db).execute("ecnu_faculty", overrides={"supplement_only": True})
        fetch.assert_called_once_with(detail)
        self.assertEqual((result["inserted"], result["updated"], result["failed"]), (0, 1, 0))
        with self.db.engine.connect() as conn:
            row = conn.execute(select(table)).mappings().one()
            self.assertEqual(row["source_url"], "https://faculty.ecnu.edu.cn/primary")
            self.assertEqual(row["values"]["研究方向详述"], "材料科学")
            original = conn.execute(select(attachments).where(attachments.c.record_id == teacher)).mappings().one()
            self.assertEqual((original["source_url"], original["fetch_status"]), (detail, "downloaded"))

    def test_inventor_disambiguation_and_locked_affiliation_backfills(self):
        patent = records["patents"]
        paper = records["papers"]
        with self.db.write() as conn:
            wang = self.teacher(conn, "wang-x", "王一", "x")
            wang_alt = self.teacher(conn, "wang-y", "王一", "y")
            li = self.teacher(conn, "li-x", "李二", "x", 研究方向详述="铁电材料")
            zhou = self.teacher(conn, "zhou-x", "周三", "x", 研究方向详述="铁电存储")
            librarian = self.teacher(conn, "zhao-z", "赵四", "z")

            def add(kind, key, values, affiliation=None):
                return upsert_entry(conn, None, Entry(kind, key, values, "", org_id=affiliation), return_id=True)[1]

            historical = add("patents", "p0", {"专利名称": "发明旧", "发明人": "李二、王一"}, self.units["x"])
            inferred = add("patents", "p1", {"专利名称": "铁电器件发明甲", "发明人": "李二、周三、王一、赵四"})
            ambiguous = add("patents", "p2", {"专利名称": "发明乙", "发明人": "王一"})
            scoped = add("patents", "p3", {"专利名称": "发明丙", "发明人": "王一"}, self.units["y"])
            locked = add("patents", "p4", {"专利名称": "发明丁", "发明人": "李二"})
            conn.execute(update(patent).where(patent.c.id == locked).values(locked_fields=["@org_unit_id"]))

            paper_id = add("papers", "l1", {"论文标题": "论文甲"})
            locked_paper = add("papers", "l2", {"论文标题": "论文乙"})
            conn.execute(update(paper).where(paper.c.id == locked_paper).values(locked_fields=["@org_unit_id"]))
        preview = link_faculty_patents(self.db, dry_run=True)
        self.assertEqual(preview["affiliations"]["filled"], 1)
        result = link_faculty_patents(self.db)
        self.assertEqual(result["affiliations"], {"before": 2, "after": 3, "filled": 1, "total": 5})
        self.assertEqual(result["by_evidence"]["co_inventors"], 1)
        desired = {(p, f): {"paper_id": p, "faculty_id": f, "author_name": "作者", "source_id": "",
                             "author_ref": "", "evidence": "email"}
                   for p, f in [(paper_id, li), (paper_id, librarian), (locked_paper, zhou)]}
        with patch("app.paper_faculty.build_links", return_value=desired):
            self.assertEqual(link_faculty_papers(self.db, dry_run=True)["affiliations"]["filled"], 1)
            self.assertEqual(link_faculty_papers(self.db)["affiliations"]["after"], 1)
            self.assertEqual(link_faculty_papers(self.db)["affiliations"]["filled"], 0)
        with self.db.engine.connect() as conn:
            self.assertEqual(dict(conn.execute(select(patent.c.id, patent.c.org_unit_id)).all()), {
                historical: self.units["x"], inferred: self.units["x"], ambiguous: None,
                scoped: self.units["y"], locked: None})
            self.assertEqual(list(conn.execute(select(paper_org.c.paper_id, paper_org.c.unit_id))),
                             [(paper_id, self.units["x"])])
        with TestClient(create_app(self.path)) as client:
            self.assertEqual(client.get(f"/api/records/patents/{ambiguous}/related").json()["total"], 0)
            self.assertEqual(client.get(f"/api/records/patents/{scoped}/related").json()["items"][0]["id"], wang_alt)
            r = client.get(f"/api/records/faculty/{wang}/related?target=patents").json()
            self.assertEqual((r["kind"], r["items"][0]["id"]), ("patents", inferred))

    def test_patent_student_namesake_cannot_create_link_or_affiliation_tie(self):
        patent = records["patents"]
        with self.db.write() as conn:
            mentor = self.teacher(conn, "mentor", "李某", "x", 研究方向详述="基因编辑")
            namesake = self.teacher(conn, "namesake", "陈某", "y", 研究方向详述="城市气候")
            self.teacher(conn, "office", "周某", "z", 研究方向详述="图书检索")
            values = {"专利名称": "一种碱基编辑装置", "发明人": "陈某、李某、周某", "技术领域关键词": "C12N15/113"}
            unknown = upsert_entry(conn, None, Entry("patents", "unknown", values, ""), return_id=True)[1]
            known = upsert_entry(conn, None, Entry("patents", "known", values | {"专利名称": "基因编辑系统"}, "",
                                 org_id=self.units["x"]), return_id=True)[1]
            for id in (unknown, known):
                conn.execute(patent_faculty.insert().values(patent_id=id, faculty_id=namesake,
                    inventor_name="陈某", source_id="", evidence="school_name"))
        preview = link_faculty_patents(self.db, dry_run=True)
        self.assertEqual((preview["removed"], preview["affiliations"]["filled"]), (2, 1))
        result = link_faculty_patents(self.db)
        self.assertEqual(result["links"], 2)
        with self.db.engine.connect() as conn:
            self.assertEqual(conn.scalar(select(patent.c.org_unit_id).where(patent.c.id == unknown)), self.units["x"])
            self.assertEqual(set(conn.execute(select(patent_faculty.c.patent_id, patent_faculty.c.faculty_id))),
                             {(unknown, mentor), (known, mentor)})

    def test_real_cross_department_patent_keeps_two_coworkers_and_no_dominant_unit(self):
        with self.db.write() as conn:
            optical = self.teacher(conn, "first", "吴华", "x", 研究方向关键词="太赫兹波导")
            device = self.teacher(conn, "second", "蒋华", "y", 研究方向关键词="半导体工艺")
            work = upsert_entry(conn, None, Entry("papers", "coauthor", {"论文标题": "Optical design"}, ""),
                                return_id=True)[1]
            for teacher in (optical, device):
                conn.execute(paper_faculty.insert().values(paper_id=work, faculty_id=teacher, author_name="",
                    source_id="", author_ref="", evidence="orcid"))
            patent = upsert_entry(conn, None, Entry("patents", "cross", {
                "专利名称": "太赫兹波导", "发明人": "吴华、蒋华", "技术领域关键词": "G02B6/00"}, ""),
                return_id=True)[1]
        result = link_faculty_patents(self.db)
        self.assertEqual(result["affiliations"]["filled"], 0)
        with self.db.engine.connect() as conn:
            self.assertEqual(set(conn.execute(select(patent_faculty.c.patent_id, patent_faculty.c.faculty_id,
                                                    patent_faculty.c.evidence))),
                             {(patent, optical, "topic_match"), (patent, device, "coauthor")})

    def test_legacy_name_only_affiliation_cannot_seed_ipc_evidence(self):
        patents = records["patents"]
        with self.db.write() as conn:
            self.teacher(conn, "literature", "王立", "x", 研究方向关键词="西方文学理论")
            for key, title, unit in (("legacy", "显示接口装置", self.units["x"]),
                                     ("new", "计算机接口转换设备", None)):
                patent = upsert_entry(conn, None, Entry("patents", key, {
                    "专利名称": title, "发明人": "王立", "技术领域关键词": "G06F13/38"}, "", org_id=unit),
                    return_id=True)[1]
        result = link_faculty_patents(self.db)
        self.assertEqual((result["links"], result["affiliations"]["filled"]), (1, 0))
        with self.db.engine.connect() as conn:
            self.assertIsNone(conn.scalar(select(patents.c.org_unit_id).where(patents.c.id == patent)))

    def test_department_supplement_follows_pagination_and_configured_campus_redirect(self):
        with self.db.write() as conn:
            teacher = self.teacher(conn, "page-two", "赵老师", "x")
        listing = "https://math.ecnu.edu.cn/list.htm"
        second = "https://math.ecnu.edu.cn/list2.htm"
        profile = "https://math.ecnu.edu.cn/profile"
        final = "https://faculty.math.ecnu.edu.cn/profile"
        raw = '<meta charset="utf-8"><h1>赵老师</h1><main><h2>研究方向</h2><p>数学分析</p></main>'.encode()
        fake = {listing: '<meta charset="utf-8"><a class="next" href="list2.htm">下一页</a>'.encode(),
                second: ('<meta charset="utf-8"><a class="next" href="list.htm">第一页</a>'
                         '<a class="teacher" href="/profile">赵老师</a>').encode()}
        self.db.config["sources"]["ecnu_faculty"]["supplement_sources"] = {
            "材料学院": {"url": listing, "links": ".teacher", "next_page": 'a.next:-soup-contains("下一页")',
                         "profile_hosts": ["faculty.math.ecnu.edu.cn"]},
        }
        with (patch.object(FacultyCollector, "fetch", side_effect=lambda url: fake[url]) as listing_fetch,
              patch.object(FacultyCollector, "fetch_campus_page", return_value=(raw, final)) as detail_fetch):
            result = RunManager(self.db).execute("ecnu_faculty", overrides={"supplement_only": True})
        self.assertEqual([called.args[0] for called in listing_fetch.call_args_list], [listing, second])
        detail_fetch.assert_called_once_with(profile)
        self.assertEqual((result["updated"], result["failed"]), (1, 0))
        with self.db.engine.connect() as conn:
            self.assertEqual(conn.scalar(select(attachments.c.source_url).where(attachments.c.record_id == teacher)), final)
