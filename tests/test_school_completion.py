import json
import unittest
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from time import monotonic, sleep
from types import SimpleNamespace
from unittest.mock import patch

import httpx
from bs4 import BeautifulSoup
from fastapi.testclient import TestClient
from openpyxl import load_workbook
from sqlalchemy import insert, select, update

from app.collectors.base import FetchError
from app.collectors.faculty import FacultyCollector
from app.db import Database, attachments, now, paper_faculty, paper_org, patent_faculty, records, runs, tombstones
from app.demo import seed
from app.enrich import LOCAL_NOTE, PAPER_FIELD, enrich_records, useful_tags
from app.export import MAX_DATA_ROW_HEIGHT, excel_file
from app.faculty_merge import merge_faculty
from app.importer import import_xlsx
from app.main import create_app
from app.paper_faculty import link_faculty_papers
from app.patent_faculty import link_faculty_patents
from app.runner import RunManager
from app.schema import POLICY, RESEARCH, SPECS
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

    def collect_profiles(self, unit, pages):
        source = "ecnu_faculty"

        def emit(entry):
            with self.db.write() as conn:
                return upsert_entry(conn, source, entry, return_id=True)

        context = SimpleNamespace(db=self.db, config=self.db.config["sources"][source], options={},
                                  source_id=source, emit=emit, failure=lambda message, url: self.fail(message))
        collector = FacultyCollector(context)
        names = [{"title": name, "cnUrl": url} for url, (name, _) in pages.items()]
        with patch.object(collector, "fetch", side_effect=lambda url: pages[url][1].encode()):
            collector.profiles(unit, names)

    def test_faculty_uses_unique_current_child_affiliation_and_keeps_locks(self):
        sync_units(self.db, [Unit("economics", "经济与管理学部", "学部"),
                            Unit("statistics", "统计学院", "学院", "economics"),
                            Unit("public", "公共管理学院", "学院", "economics")])
        by_key = {u["unit_key"]: u for u in units(self.db)}
        parent, stats = by_key["economics"]["id"], by_key["statistics"]["id"]
        url = "https://faculty.ecnu.edu.cn/stats-test"
        with self.db.write() as conn:
            _, locked = upsert_entry(conn, "ecnu_faculty", Entry("faculty", url + "-locked",
                {"姓名": "林甲", "所属学院/系": "经济与管理学部"}, url + "-locked", org_id=parent), return_id=True)
            conn.execute(update(records["faculty"]).where(records["faculty"].c.id == locked).values(
                locked_fields=["@org_unit_id"], is_manual_locked=True, review_status="approved"))
        pages = {
            url: ("吴甲", "<h1>吴甲</h1><main><h3>工作经历</h3><div>2024年至今，华东师范大学统计学院任教</div></main>"),
            url + "-locked": ("林甲", "<h1>林甲</h1><li>部门：统计学院</li>"),
            url + "-ambiguous": ("赵甲", "<h1>赵甲</h1><p>部门：统计学院、公共管理学院</p>"),
            url + "-past": ("李甲", "<h1>李甲</h1><h3>工作经历</h3><div>2001—2003年，华东师范大学统计学院任教</div>"),
        }
        self.collect_profiles(by_key["economics"], pages)
        self.collect_profiles(by_key["economics"], {url: ("吴甲", "<h1>吴甲</h1><p>部门：经济与管理学部</p>")})
        with self.db.engine.connect() as conn:
            rows = {row["values"]["姓名"]: row for row in conn.execute(select(records["faculty"])).mappings()}
        self.assertEqual({name: row["org_unit_id"] for name, row in rows.items()},
                         {"吴甲": stats, "林甲": parent, "赵甲": parent, "李甲": parent})
        self.assertEqual((rows["林甲"]["values"]["所属学院/系"], rows["林甲"]["review_status"]), ("经济与管理学部", "approved"))

    def test_shared_directory_merge_and_recrawl_keep_department_profile(self):
        sync_units(self.db, [Unit("humanities", "人文社会科学学院", "学院"), Unit("history", "历史学系", "系")])
        by_key = {u["unit_key"]: u for u in units(self.db)}
        parent, dept = by_key["humanities"]["id"], by_key["history"]["id"]
        source = "ecnu_faculty"
        old, new, recent = (f"https://faculty.ecnu.edu.cn/{key}" for key in ("old", "dept", "alternate"))
        faculty = records["faculty"]
        with self.db.write() as conn:
            _, drop = upsert_entry(conn, source, Entry("faculty", old, {"姓名": "王甲", "研究方向详述": "地区史"},
                old, org_id=parent), return_id=True)
            _, keep = upsert_entry(conn, source, Entry("faculty", new, {"姓名": "王甲", "所属学院/系": "历史学系"},
                new, org_id=dept), return_id=True)
            upsert_entry(conn, source, Entry("faculty", new + "/two", {"姓名": "张甲"}, new + "/two", org_id=dept))
        self.assertEqual(merge_faculty(self.db, [(keep, drop)], prefer_first=True)["records_removed"], 1)
        self.collect_profiles(by_key["humanities"], {
            old: ("王甲", "<h1>王甲</h1><p>部门：历史学系</p>"),
            recent: ("王甲", "<h1>王甲</h1><p>部门：历史学系</p><h3>研究方向</h3><p>历史教育</p>"),
            recent + "/two": ("张甲", "<h1>张甲</h1>"),
        })
        with self.db.engine.connect() as conn:
            rows = conn.execute(select(faculty).order_by(faculty.c.id)).mappings().all()
            self.assertEqual([(row["values"]["姓名"], row["org_unit_id"]) for row in rows], [("王甲", dept), ("张甲", dept)])
            self.assertEqual((rows[0]["id"], rows[0]["values"]["研究方向详述"]), (keep, "地区史"))
            self.assertEqual(conn.scalar(select(tombstones.c.record_key).where(tombstones.c.key == old)), new)

    def test_platform_scholars_use_paper_and_patent_links_without_affecting_export(self):
        sync_units(self.db, [Unit("platform", "研究所", "研究机构"), Unit("center", "校级平台", "直属单位"),
                            Unit("center-child", "平台下级系", "系", "center")])
        ids = {u["unit_key"]: u["id"] for u in units(self.db)}
        with self.db.write() as conn:
            a = self.teacher(conn, "author", "论文作者", "x")
            b = self.teacher(conn, "inventor", "专利发明人", "x")
            with_child = upsert_entry(conn, "ecnu_faculty", Entry("faculty", "home", {"姓名": "有直属记录"}, "",
                org_id=ids["center-child"]), return_id=True)[1]
            _, paper = upsert_entry(conn, "ecnu_openalex_papers", Entry("papers", "platform-paper", {"论文标题": "平台论文"}, "",
                org_ids=(ids["platform"], ids["center"])), return_id=True)
            _, patent = upsert_entry(conn, "ecnu_lens_patents", Entry("patents", "platform-patent", {"专利名称": "平台专利"}, "",
                org_id=ids["platform"]), return_id=True)
            conn.execute(paper_faculty.insert().values(paper_id=paper, faculty_id=a, author_name="论文作者",
                source_id="ecnu_openalex_papers", author_ref="", evidence="name_unit"))
            for teacher in (a,b):
                conn.execute(patent_faculty.insert().values(patent_id=patent, faculty_id=teacher,
                    inventor_name="关联发明人", source_id="ecnu_lens_patents", evidence="patent_unit"))
        app = create_app(self.path)
        app.state.db = self.db
        with TestClient(app, raise_server_exceptions=True) as client:
            def teachers(**params):
                response = client.get("/api/records/faculty", params=params)
                response.raise_for_status()
                result = response.json()
                return result.get("platform_scholars"), {row["id"] for row in result["items"]}

            self.assertEqual(teachers(unit_id=ids["platform"]), (True, {a,b}))
            self.assertEqual(teachers(unit_id=ids["center"]), (None, {with_child}))
            self.assertEqual(teachers(), (None, {a,b,with_child}))
            self.assertEqual(client.get(f"/api/records/faculty/{a}").json()["org_unit_id"], self.units["x"])
            platforms = {row["id"] for row in client.get("/api/units").json() if row["research_platform"]}
            self.assertEqual(platforms, {ids["platform"], ids["center"]})
        workbook = excel_file(self.db, None, kind="faculty")
        preview = import_xlsx(self.db, BytesIO(workbook), dry_run=True)
        self.assertEqual(preview["tables"]["faculty"], {"will_insert": 0, "will_update": 0, "will_skip": 3})

    def test_education_roster_preserves_notes_and_skips_dead_links(self):
        sync_units(self.db, [Unit("education", "教育学部", "学部")])
        department = next(row["id"] for row in units(self.db) if row["name"] == "教育学部")
        faculty = records["faculty"]
        site = self.db.config["sources"]["ecnu_faculty"]["supplement_sources"]["教育学部"]
        roster_url = site["active_roster"]["url"]
        endpoint = site["active_roster"]["api"]["url"]
        with self.db.write() as conn:
            for i, (name, note) in enumerate((("王一", "原备注"), ("赵二", "人工锁定")), 1):
                url = f"https://ed.ecnu.edu.cn/{i}.htm"
                _, person = upsert_entry(conn, "ecnu_faculty", Entry("faculty", url,
                    {"姓名": name, "备注": note, "职称": "教授"}, url, org_id=department), return_id=True)
                if i == 2:
                    conn.execute(update(faculty).where(faculty.c.id == person).values(locked_fields=["备注"]))
        names = ("王一", "赵二", "陈三", "刘四", "李五")

        def fetch(collector, url, **kwargs):
            if url == roster_url:
                return b'<div class="data_con"></div><img src="/_visitcount?columnId=45880">'
            if url == endpoint:
                request = kwargs["data"]
                self.assertEqual((request["siteId"], request["columnId"]), (688, "45880"))
                self.assertEqual(json.loads(request["conditions"])[0]["value"], 0)
                return json.dumps({"total": len(names), "data": [
                    {"title": name, "url": f"/{index}.htm", "f1": "高等教育学", "f3": "副教授"}
                    for index, name in enumerate(names, 1)]}).encode()
            if url in (site["url"], *site["urls"]):
                return b"<div></div>"
            index = int(url.rsplit("/", 1)[-1].split(".")[0])
            if index == 4:
                raise FetchError("HTTP 410", 410)
            if index == 5:
                collector.response_location = "https://off-campus.example.org/"
                raise FetchError("HTTP 302", 302)
            return (f'<meta charset="utf-8"><header><h1>{names[index - 1]}</h1></header><main></main>').encode()

        with patch.object(FacultyCollector, "fetch", fetch):
            result = RunManager(self.db).execute("ecnu_faculty", "full", overrides={"supplement_only": True})
        self.assertEqual([result[key] for key in ("inserted", "skipped", "failed")], [1, 3, 0])
        with self.db.engine.connect() as conn:
            rows = {r["values"]["姓名"]: r for r in conn.execute(select(faculty)).mappings()}
        self.assertEqual(set(rows), set(names[:3]))
        self.assertEqual({row["org_unit_id"] for row in rows.values()}, {department})
        self.assertEqual(rows["王一"]["values"]["备注"], "原备注\n学部学科：高等教育学")
        self.assertEqual(rows["王一"]["values"]["职称"], "教授")
        self.assertEqual(rows["赵二"]["values"]["备注"], "人工锁定")

    def test_department_supplement_ignores_navigation_rank_and_email(self):
        context = SimpleNamespace(db=self.db, config=self.db.config["sources"]["ecnu_faculty"], options={})
        collector = FacultyCollector(context)
        site = {"profile": ".profile", "title": ".rank"}
        for role, expected in (("华东师范大学教授", "教授"), ("副教授", "副教授"), ("", None)):
            with self.subTest(role=role):
                html = f"""<meta charset=utf-8><header><a class="rank">研究员</a></header>
                <div role="navigation"><a href="mailto:office@example.test">研究员</a></div>
                <div class="profile"><h1>张老师</h1><p class="rank">{role}</p>
                <aside><li>职称：研究员</li><a href="mailto:office@example.test">办公室</a></aside>
                <h2>研究方向</h2><p>区域政治</p><footer>研究员</footer></div>"""
                values = collector.supplement_values({"name": "材料学院"}, {"title": "张老师"}, html.encode(), site)
                self.assertEqual(values["职称"], expected)
                self.assertIsNone(values["联系邮箱"])
                self.assertEqual(values["研究方向详述"], "区域政治")
                fallback = collector.supplement_values({"name": "材料学院"}, {"title": "张老师"}, html.encode(), {})
                self.assertEqual(fallback["职称"], expected)

    def test_faculty_profile_reads_history_section_labels_and_obfuscated_email(self):
        context = SimpleNamespace(db=self.db, config=self.db.config["sources"]["ecnu_faculty"], options={})
        collector = FacultyCollector(context)
        page = BeautifulSoup("""
            <div class="wp_articlecontent">
              <li>职称：副教授</li><li>邮箱：wang#history.example.edu.cn</li>
              <h4>专业方向</h4><ul><li><p>历史文献学/史学理论</p></li><li>中国近现代史学史</li></ul>
              <h4>开设课程</h4><p>历史文献学专题</p>
              <h4>主要成果</h4><p>1、《地方档案研究》</p><p>2、《近现代史学史》</p>
            </div>""", "lxml")
        values = collector.profile_values(page, {"title": "王老师"}, "历史学系", department=True)
        self.assertEqual(values["研究方向详述"], "历史文献学/史学理论\n中国近现代史学史")
        self.assertEqual(values["研究方向关键词"], "历史文献学,史学理论,中国近现代史学史")
        self.assertEqual(values["代表性成果"], "1、《地方档案研究》\n2、《近现代史学史》")
        self.assertEqual(values["联系邮箱"], "wang@history.example.edu.cn")
        unlabeled = BeautifulSoup("<main><p>项目编号 wang#history.example.edu.cn</p></main>", "lxml")
        self.assertIsNone(collector.profile_values(unlabeled, {"title": "王老师"}, "历史学系")["联系邮箱"])

    def test_faculty_profile_reads_formatted_paragraphs_and_respects_section_boundaries(self):
        context = SimpleNamespace(db=self.db, config=self.db.config["sources"]["ecnu_faculty"], options={})
        collector = FacultyCollector(context)
        page = BeautifulSoup("""
            <div class="wp_articlecontent">
              <p><span><strong>研究领域：</strong></span></p>
              <p>行政法、政府信息公开制度</p><p><b>开设课程</b></p><p>比较行政法专题</p>
              <p><strong>学术成果</strong></p><p>一、专著</p>
              <p>《行政法专题研究》，某大学出版社，2024年。</p>
              <p><b>论文</b></p><p>《政府信息公开》，《法学研究》2025年第2期。</p>
              <p><b>科研项目</b></p><p>2026 年主持某项目</p>
            </div>""", "lxml")
        values = collector.profile_values(page, {"title": "王老师"}, "法学院", department=True)
        self.assertEqual(values["研究方向详述"], "行政法、政府信息公开制度")
        self.assertIn("行政法专题研究", values["代表性成果"])
        self.assertIn("政府信息公开》", values["代表性成果"])
        self.assertNotIn("主持某项目", values["代表性成果"])

    def test_faculty_profile_collects_distinct_publication_sections(self):
        context = SimpleNamespace(db=self.db, config=self.db.config["sources"]["ecnu_faculty"], options={})
        collector = FacultyCollector(context)
        page = BeautifulSoup("""
            <main><div><h4>著作</h4><ul><li>《历史文献整理》，2024年。</li></ul></div>
            <div><h4>学术论文</h4><ul><li>《地方史资料研究》，2025年。</li></ul></div>
            <p><strong>研究方向</strong></p></main>""", "lxml")
        values = collector.profile_values(page, {"title": "王老师"}, "历史学系", department=True)
        self.assertIsNone(values["研究方向详述"])
        self.assertEqual(values["代表性成果"], "《历史文献整理》，2024年。\n《地方史资料研究》，2025年。")

    def test_campus_profile_recovers_keywords_and_publications_from_biography(self):
        context = SimpleNamespace(db=self.db, config=self.db.config["sources"]["ecnu_faculty"], options={})
        collector = FacultyCollector(context)
        page = BeautifulSoup("""
            <div class="mainbox wp_articlecontent">
              <div class="tt"><h3 class="tit">个人简介</h3></div>
              <div class="con"><p>曾获教学奖，目前主要从事声乐教学。</p>
                <p><b>主要学术论文如下：</b></p>
                <p>1. 歌剧教学研究，《音乐艺术》，2025年。</p></div>
              <div class="tt"><h3 class="tit">研究方向</h3></div>
              <div class="con"><p>主要研究方向：晚清民国词学与女性文学研究。</p></div>
              <div class="tt"><h3 class="tit">学术成果</h3></div><div class="con"><p></p></div>
            </div>""", "lxml")
        values = collector.profile_values(page, {"title": "李老师"}, "音乐学院")
        self.assertEqual(values["研究方向关键词"], "晚清民国词学与女性文学研究")
        self.assertEqual(values["代表性成果"], "1. 歌剧教学研究，《音乐艺术》，2025年。")

    def test_department_publications_survive_heading_tags_and_stop_at_projects(self):
        context = SimpleNamespace(db=self.db, config=self.db.config["sources"]["ecnu_faculty"], options={})
        collector = FacultyCollector(context)
        page = BeautifulSoup("""
            <div class="wp_articlecontent">
              <p>研究领域</p><p>比较政治</p>
              <p>荣誉与获奖</p><p>2023年教学奖</p>
              <p>著作及部分参考</p><p>专著：《区域治理》，大学出版社，2020年。</p>
              <p>近年来的主要学术研究成果:</p><p>《公共政策研究》，2022年。</p>
              <h3>《国际组织研究》，2024年。</h3><p>《当代比较政治》，2025年。</p>
              <p>主持并参加的各类科研项目：</p><p>1. 主持某科研项目《公共政策》。</p>
            </div>""", "lxml")
        values = collector.profile_values(page, {"title": "赵老师"}, "政治学系", department=True)
        self.assertEqual(values["研究方向详述"], "比较政治")
        results = values["代表性成果"]
        self.assertEqual(results.count("区域治理"), 1)
        self.assertIn("国际组织研究", results)
        self.assertIn("当代比较政治", results)
        self.assertNotIn("主要学术研究成果", results)
        self.assertNotIn("主持某科研项目", results)

    def academic_fixture(self):
        with self.db.write() as conn:
            linked = self.teacher(conn, "linked", "周老师", "x", 备注="历史备注")
            empty = self.teacher(conn, "empty", "刘老师", "x")
            support = self.teacher(conn, "support", "朱老师", "z")
            full = self.teacher(conn, "full", "赵老师", "x", 职称="教授")
            paper = upsert_entry(conn, None, Entry("papers", "p-current", {"论文标题": "Sediment transport",
                "发表年份": 2023, "技术领域关键词": "Science,sediment transport", "技术摘要": "Measures tidal flux."}, ""),
                return_id=True)[1]
            patent = upsert_entry(conn, None, Entry("patents", "p-old", {"专利名称": "图像分割方法",
                "授权年份": 2020, "技术领域关键词": "G06F17/00"}, ""), return_id=True)[1]
            conn.execute(paper_faculty.insert().values(paper_id=paper, faculty_id=linked, author_name="",
                source_id="", author_ref="", evidence="author_id"))
            conn.execute(patent_faculty.insert().values(patent_id=patent, faculty_id=linked,
                inventor_name="", source_id="", evidence="patent_unit"))
        return linked, empty, support, full, paper

    def test_offline_enrichment_preview_fills_only_unlocked_blanks(self):
        linked, empty, _, full, _ = self.academic_fixture()
        faculty = records["faculty"]
        with self.db.write() as conn:
            conn.execute(update(faculty).where(faculty.c.id == linked).values(
                locked_fields=["研究方向关键词", "联系邮箱"], is_manual_locked=True, review_status="approved"))
        with TestClient(create_app(self.path)) as client:
            form = {"bare_only": True, "ids": [linked, empty, full]}
            preview = client.post("/api/enrich/faculty", json=form)
            self.assertEqual(preview.status_code, 200, preview.text)
            result = preview.json()
            self.assertEqual(result["updated"], 1)
            values = result["items"][0]["values"]
            self.assertEqual(values["备注"], "历史备注\n" + LOCAL_NOTE)
            self.assertIn("泥沙输运", values["研究方向详述"])
            self.assertNotIn("Science", values["研究方向详述"])
            self.assertNotIn("研究方向关键词", values)
            self.assertLess(values["代表性成果"].index("2023"), values["代表性成果"].index("2020"))
            self.assertIsNone(client.get(f"/api/records/faculty/{linked}").json()["values"].get("代表性成果"))
            self.assertEqual(client.post("/api/enrich/faculty", json=form | {"dry_run": False}).json()["updated"], 1)
            final = client.get(f"/api/records/faculty/{linked}").json()
            self.assertEqual((final["review_status"], final["locked_fields"], final["is_manual_locked"]),
                             ("approved", ["研究方向关键词", "联系邮箱"], True))
            self.assertEqual(final["values"]["代表性成果"], values["代表性成果"])
            self.assertFalse(final["values"].get("职称"))
            self.assertFalse(final["values"].get("联系邮箱"))
            self.assertEqual(client.post("/api/enrich/faculty", json=form | {"dry_run": False}).json()["updated"], 0)

    def test_llm_paper_enrichment_validates_whitelist_and_configuration(self):
        linked, _, _, _, paper = self.academic_fixture()
        with patch.dict("os.environ", {"LLM_API_KEY": ""}):
            with self.assertRaisesRegex(ValueError, "未配置模型"):
                enrich_records(self.db, kind="papers", mode="llm", ids=[paper])
        config = {"LLM_API_BASE": "https://llm.example.test/v1", "LLM_API_KEY": "test-key", "LLM_MODEL": "test"}

        def fake(reply):
            def response(request):
                self.assertEqual(request.url.path, "/v1/chat/completions")
                payload = json.loads(request.content)
                self.assertEqual(payload["response_format"], {"type": "json_object"})
                evidence = json.loads(payload["messages"][1]["content"])
                self.assertNotIn("联系邮箱", str(evidence))
                return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(reply)}}]})
            return httpx.Client(transport=httpx.MockTransport(response))

        with patch.dict("os.environ", config), patch("app.enrich.httpx.Client", return_value=fake({"职称": "教授"})):
            with self.assertRaisesRegex(ValueError, "非白名单"):
                enrich_records(self.db, kind="papers", mode="llm", ids=[paper], dry_run=False)
        with patch.dict("os.environ", config), patch("app.enrich.httpx.Client",
                return_value=fake({"解决的核心问题": "量化潮汐泥沙输运。"})):
            result = enrich_records(self.db, kind="papers", mode="llm", ids=[paper], dry_run=False)
        self.assertEqual(result["fields"], {"解决的核心问题": 1})
        with patch.dict("os.environ", config), patch("app.enrich.httpx.Client",
                return_value=fake({"研究方向详述": "关联成果涉及潮汐泥沙输运与图像分割。"})):
            profile = enrich_records(self.db, kind="faculty", mode="llm", ids=[linked])
        self.assertEqual(profile["items"][0]["values"]["研究方向详述"], "关联成果涉及潮汐泥沙输运与图像分割。")

    def add_paper(self, title, *, abstract="可供模型核对的技术摘要", question=None, review="pending", locked=False):
        with self.db.write() as conn:
            _, record_id = upsert_entry(conn, None, Entry("papers", title, {
                "论文标题": title, "技术摘要": abstract, PAPER_FIELD: question,
            }, ""), return_id=True)
            conn.execute(update(records["papers"]).where(records["papers"].c.id == record_id).values(
                review_status=review, locked_fields=[PAPER_FIELD] if locked else [], is_manual_locked=locked))
        return record_id

    def wait_paper_task(self, client, predicate):
        end = monotonic() + 4
        while monotonic() < end:
            response = client.get("/api/enrich/papers/jobs/current")
            self.assertEqual(response.status_code, 200, response.text)
            job = response.json()
            if job is not None and predicate(job):
                return job
            sleep(0.01)
        self.fail(f"整理进度未达预期：{job}")

    def test_paper_overwrite_covers_manual_value_but_keeps_metadata_and_skips_no_abstract(self):
        existing = self.add_paper("已有核心问题", question="人工结果？", review="approved", locked=True)
        blank = self.add_paper("空白核心问题")
        locked_blank = self.add_paper("空白且锁定", locked=True)
        no_abstract = self.add_paper("没有摘要", abstract=None, question="保留旧结果？")
        with patch("app.enrich.LLMEnricher") as model, TestClient(create_app(self.path)) as client:
            model.return_value.enrich.return_value = {PAPER_FIELD: "新结果？"}
            form = {"ids": [existing, blank, locked_blank, no_abstract], "mode": "llm", "dry_run": False}
            result = client.post("/api/enrich/papers", json=form).json()
            self.assertEqual([item["id"] for item in result["items"]], [blank])
            self.assertEqual(model.return_value.enrich.call_count, 1)
            self.assertEqual(client.get(f"/api/records/papers/{existing}").json()["values"][PAPER_FIELD], "人工结果？")
            result = client.post("/api/enrich/papers", json=form | {"overwrite": True}).json()
            self.assertEqual([item["id"] for item in result["items"]], [existing, blank, locked_blank])
            self.assertEqual(model.return_value.enrich.call_count, 4)
            row = client.get(f"/api/records/papers/{existing}").json()
            self.assertEqual((row["values"][PAPER_FIELD], row["locked_fields"], row["review_status"], row["is_manual_locked"]),
                             ("新结果？", [PAPER_FIELD], "approved", True))
            self.assertEqual(client.get(f"/api/records/papers/{no_abstract}").json()["values"][PAPER_FIELD], "保留旧结果？")

    def test_paper_background_job_updates_selection_and_all_matching_through_multiple_batches(self):
        chosen = self.add_paper("单独勾选", question="旧结果？", locked=True)
        good = self.add_paper("专题% 第一篇", review="approved")
        no_abstract = self.add_paper("专题% 没有摘要", abstract=None, review="approved")
        self.add_paper("专题% 模型失败", review="approved")
        self.add_paper("专题% 模型留空", review="approved")
        later = self.add_paper("专题% 最后一篇", review="approved")
        excluded = [self.add_paper("专题% 待审核"), self.add_paper("专题其他 已审核", review="approved")]
        later_started, release = Event(), Event()

        def draft(kind, evidence):
            title = evidence["论文标题"]
            if title.endswith("模型失败"):
                raise ValueError("模拟模型失败")
            if title.endswith("模型留空"):
                return {}
            if title.endswith("最后一篇"):
                later_started.set()
                if not release.wait(5):
                    raise AssertionError("测试未释放模型")
            return {PAPER_FIELD: title + "？"}

        with (patch("app.enrich.LLMEnricher") as model, patch("app.paper_enrichment.BATCH_SIZE", 2),
              TestClient(create_app(self.path)) as client):
            model.return_value.enrich.side_effect = draft
            self.assertIsNone(client.get("/api/enrich/papers/jobs/current").json())
            self.assertEqual(client.post("/api/enrich/papers/jobs", json={"ids": [chosen]}).status_code, 202)
            result = self.wait_paper_task(client, lambda job: job["status"] == "succeeded")
            self.assertEqual((result["total"], result["processed"], result["updated"]), (1, 1, 1))
            response = client.post("/api/enrich/papers/jobs", json={"filtered": True, "review": "approved", "q": " 专题% "})
            self.assertEqual(response.status_code, 202, response.text)
            try:
                self.assertTrue(later_started.wait(3))
                progress = client.get("/api/enrich/papers/jobs/current").json()
                self.assertEqual((progress["total"], progress["processed"], progress["updated"], progress["skipped"],
                                  progress["failed"]), (5, 4, 1, 2, 1))
            finally:
                release.set()
            result = self.wait_paper_task(client, lambda job: job["status"] == "partial")
            self.assertEqual((result["processed"], result["updated"], result["skipped"], result["failed"]), (5, 2, 2, 1))
            self.assertEqual([sample["id"] for sample in result["samples"]], [good, later])
            self.assertEqual(result["samples"][0]["core_problem"], "专题% 第一篇？")
            expected = {chosen: "单独勾选？", good: "专题% 第一篇？", later: "专题% 最后一篇？"}
            for record_id, question in expected.items():
                self.assertEqual(client.get(f"/api/records/papers/{record_id}").json()["values"][PAPER_FIELD], question)
            for record_id in (no_abstract, *excluded):
                self.assertFalse(client.get(f"/api/records/papers/{record_id}").json()["values"].get(PAPER_FIELD))
            self.assertEqual(model.return_value.enrich.call_count, 5)

    def test_paper_background_job_stops_after_current_request_and_rejects_parallel_start(self):
        first, second = self.add_paper("第一篇"), self.add_paper("第二篇")
        model_started, release = Event(), Event()

        def draft(kind, evidence):
            model_started.set()
            if not release.wait(5):
                raise AssertionError("测试未释放模型")
            return {PAPER_FIELD: "结果？"}

        app = create_app(self.path)
        with patch("app.enrich.LLMEnricher") as model, TestClient(app) as client:
            model.return_value.enrich.side_effect = draft
            response = client.post("/api/enrich/papers/jobs", json={"ids": [first, second]})
            self.assertEqual(response.status_code, 202, response.text)
            job_id = response.json()["id"]
            try:
                self.assertTrue(model_started.wait(3))
                fresh_client = TestClient(app)
                self.add_paper("模型请求期间并行录入")
                progress = fresh_client.get("/api/enrich/papers/jobs/current").json()
                self.assertEqual((progress["id"], progress["status"], progress["processed"]), (job_id, "running", 0))
                duplicate = fresh_client.post("/api/enrich/papers/jobs", json={"ids": [second]})
                self.assertEqual(duplicate.status_code, 409)
                self.assertIn("已有", duplicate.json()["detail"])
                stopped = fresh_client.post(f"/api/enrich/papers/jobs/{job_id}/stop")
                self.assertEqual((stopped.status_code, stopped.json()["status"]), (202, "cancelling"))
                self.assertEqual(client.post("/api/enrich/papers/jobs", json={"ids": [second]}).status_code, 409)
            finally:
                release.set()
            result = self.wait_paper_task(client, lambda job: job["status"] == "cancelled")
            self.assertEqual((result["total"], result["processed"], result["updated"]), (2, 1, 1))
            self.assertEqual([sample["id"] for sample in result["samples"]], [first])
            self.assertEqual(model.return_value.enrich.call_count, 1)
            self.assertEqual(client.get(f"/api/records/papers/{first}").json()["values"][PAPER_FIELD], "结果？")
            self.assertFalse(client.get(f"/api/records/papers/{second}").json()["values"].get(PAPER_FIELD))

    def test_paper_background_job_reports_missing_model_and_validates_scope(self):
        record_id = self.add_paper("模型配置测试")
        with (patch("app.enrich.LLMEnricher", side_effect=ValueError("未配置模型。请设置 LLM_API_KEY")) as model,
              TestClient(create_app(self.path)) as client):
            for scope in ({}, {"ids": []}, {"filtered": True, "ids": [record_id]}, {"ids": [-1]}):
                self.assertEqual(client.post("/api/enrich/papers/jobs", json=scope).status_code, 422)
            model.assert_not_called()
            response = client.post("/api/enrich/papers/jobs", json={"ids": [record_id]})
            self.assertEqual(response.status_code, 422)
            self.assertIn("LLM_API_KEY", response.json()["detail"])
            self.assertIsNone(client.get("/api/enrich/papers/jobs/current").json())

    def test_core_problem_scope_is_shared_by_list_review_export_and_model_job(self):
        pending = [self.add_paper(f"检验范围 待提取{i}") for i in range(5)]
        filled = self.add_paper("检验范围 已填", question="旧结果？")
        no_abstract = self.add_paper("检验范围 缺摘要", abstract=None)
        filters = {"q": "检验范围", "review": "pending", "core_problem_state": "pending"}
        with patch("app.enrich.LLMEnricher") as model, TestClient(create_app(self.path)) as client:
            model.return_value.enrich.return_value = {PAPER_FIELD: "新问题？"}
            self.assertCountEqual([row["id"] for row in client.get("/api/records/papers", params=filters).json()["items"]],
                                  pending)
            for state, record_id in (("filled", filled), ("no_abstract", no_abstract)):
                result = client.get("/api/records/papers", params=filters | {"core_problem_state": state}).json()
                self.assertEqual([row["id"] for row in result["items"]], [record_id])
            response = client.get("/api/export/xlsx", params=filters | {"kind": "papers"})
            self.assertEqual(response.status_code, 200)
            workbook = load_workbook(BytesIO(response.content), read_only=True)
            try:
                rows = list(workbook.active.values)
                title_column = rows[1].index("论文标题")
                self.assertCountEqual([row[title_column] for row in rows[2:]], [
                    f"检验范围 待提取{i}" for i in range(5)])
            finally:
                workbook.close()
            self.assertEqual(client.post("/api/records/papers/batch-review", json=filters | {
                "filtered": True, "target": "approved",
            }).json(), {"updated": 5})
            response = client.post("/api/enrich/papers/jobs", json=filters | {"review": "approved", "filtered": True})
            self.assertEqual(response.status_code, 202, response.text)
            job = self.wait_paper_task(client, lambda task: task["status"] == "succeeded")
            self.assertEqual((job["updated"], job["skipped"], job["failed"]), (5, 0, 0))
            self.assertEqual([sample["id"] for sample in job["samples"]], pending[:3])
            self.assertEqual(model.return_value.enrich.call_count, 5)
            for record_id in (filled, no_abstract):
                self.assertEqual(client.get(f"/api/records/papers/{record_id}").json()["review_status"], "pending")

    def test_review_cursor_can_retrieve_next_record_before_current_record_exits_filter(self):
        older, middle, newest = [self.add_paper(name) for name in ("审核甲", "审核乙", "审核丙")]
        with TestClient(create_app(self.path)) as client:
            url = "/api/records/papers"
            filters = {"q": "审核", "review": "pending", "limit": 1, "after_id": newest}
            self.assertEqual(client.get(url, params=filters).json()["items"][0]["id"], middle)
            self.assertEqual(client.patch(f"{url}/{newest}", json={"review_status": "approved"}).status_code, 200)
            self.assertEqual(client.get(url, params=filters | {"after_id": middle}).json()["items"][0]["id"], older)

    def test_schedule_summary_keeps_low_frequency_source_history_and_advanced_options(self):
        lens = "ecnu_lens_scholar"
        openalex = "ecnu_openalex_papers"
        stamp = now()
        batch = dict(mode="incremental", trigger="cli", started_at=stamp, heartbeat_at=stamp, finished_at=stamp)
        with self.db.write() as conn:
            conn.execute(insert(runs), [
                dict(batch, source_id=lens, status="succeeded"),
                *(dict(batch, source_id=openalex, status="partial") for _ in range(31)),
                dict(batch, source_id=openalex, status="failed"),
            ])
        with TestClient(create_app(self.path)) as client:
            source = f"/api/sources/{openalex}"
            response = client.patch(source, json={"enabled": False, "cron": "10 4 * * *", "options": {"max_papers": 123}})
            self.assertEqual(response.status_code, 200, response.text)
            response = client.patch(source, json={"enabled": True, "cron": "19 5 * * 2"})
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.json()["options"]["max_papers"], 123)
            self.assertIsNotNone(response.json()["next_run"])
            self.assertNotIn(lens, {row["source_id"] for row in client.get("/api/runs").json()})
            entries = {entry["id"]: entry for entry in client.get("/api/sources").json()}
            self.assertEqual(entries[lens]["latest_run"]["status"], "succeeded")
            summary = client.get("/api/dashboard").json()
            self.assertEqual(summary["schedule_enabled"], 1)
            self.assertEqual(summary["source_labels"][lens], entries[lens]["label"])
            self.assertEqual(summary["recent_failed"], [entries[openalex]["latest_run"]["id"]])

    def test_deepseek_paper_enrichment_asks_for_the_problem_without_the_solution(self):
        _, _, _, _, paper = self.academic_fixture()
        config = {"LLM_API_BASE": "https://api.deepseek.com", "LLM_API_KEY": "test-key",
                  "LLM_MODEL": "deepseek-flash"}
        question = "如何量化潮汐条件下的泥沙输运？"

        def respond(request, effort, max_tokens):
            self.assertEqual(request.url.path, "/chat/completions")
            payload = json.loads(request.content)
            self.assertEqual(payload["thinking"], {"type": "enabled"})
            self.assertEqual(payload["reasoning_effort"], effort)
            self.assertEqual(payload["max_tokens"], max_tokens)
            self.assertNotIn("temperature", payload)
            prompt = payload["messages"][0]["content"]
            self.assertIn("提出 X 来解决 Y", prompt)
            self.assertIn("保留被评价对象、主要对照和评价目的", prompt)
            self.assertIn("不把疾病诊断、筛查或治疗前景写进问题", prompt)
            self.assertIn("证据梳理或历史回顾", prompt)
            self.assertIn("证据不足时返回空对象", prompt)
            return httpx.Response(200, json={"choices": [{
                "message": {"content": json.dumps({"解决的核心问题": question})}}]})

        for setting, effort, max_tokens in (("", "low", 1800), ("high", "high", 4096)):
            with self.subTest(effort=effort):
                transport = httpx.MockTransport(lambda request: respond(request, effort, max_tokens))
                client = httpx.Client(transport=transport)
                with patch.dict("os.environ", config | {"LLM_PAPER_REASONING_EFFORT": setting}), patch(
                        "app.enrich.httpx.Client", return_value=client):
                    preview = enrich_records(self.db, kind="papers", mode="llm", ids=[paper], dry_run=True)
                self.assertEqual(preview["items"][0]["values"], {"解决的核心问题": question})
        with patch.dict("os.environ", config | {"LLM_PAPER_REASONING_EFFORT": "unknown"}):
            with self.assertRaisesRegex(ValueError, "只支持 low 或 high"):
                enrich_records(self.db, kind="papers", mode="llm", ids=[paper], dry_run=True)
        with self.db.engine.connect() as conn:
            self.assertFalse(conn.scalar(select(records["papers"].c["values"])
                                        .where(records["papers"].c.id == paper)).get("解决的核心问题"))

    def test_enrichment_restores_compound_openalex_labels_and_discards_fragments(self):
        for keywords, expected in (
            ("Gender, Achievement, and Academia, and Language, or Teaching", {"性别与学术成就"}),
            ("Biochemistry,Genetics,and Molecular Biology, in, Marine Ecology",
             {"生物化学与遗传及分子生物学", "Marine Ecology"}),
            ("Research, Science, and Academia, ocean biogeochemistry", {"海洋生物地球化学"}),
        ):
            with self.subTest(keywords=keywords):
                self.assertEqual(set(useful_tags([{"title": "", "keywords": keywords}])), expected)

    def test_excel_wrap_height_is_capped_without_losing_text_or_round_trip(self):
        summary = "政策申报支持条件和材料。" * 90
        outcomes = "\n".join(f"代表性成果第 {i} 条" for i in range(120))
        with self.db.write() as conn:
            self.teacher(conn, "excel-long", "张老师", "x", 代表性成果=outcomes,
                         研究方向详述="理论分析", 研究方向关键词="材料")
            upsert_entry(conn, None, Entry("policies", "long-summary", {"政策名称": "长期支持",
                "政策摘要": summary}, ""))
            upsert_entry(conn, None, Entry("policies", "short-summary", {"政策名称": "短摘要"}, ""))
        for kind in ("all", "faculty"):
            with self.subTest(kind=kind):
                data, truncations = excel_file(self.db, None, kind=kind, with_count=True)
                self.assertEqual(truncations, 0)
                workbook = load_workbook(BytesIO(data))
                try:
                    research = workbook[RESEARCH]
                    self.assertEqual(research["G3"].value, outcomes)
                    self.assertTrue(research["G3"].alignment.wrap_text)
                    self.assertEqual(research["G3"].alignment.vertical, "top")
                    self.assertEqual(research.row_dimensions[3].height, MAX_DATA_ROW_HEIGHT)
                    self.assertEqual([research.row_dimensions[i].height for i in (1, 2)], [26, 24])
                    for col in "EFG":
                        self.assertGreaterEqual(research.column_dimensions[col].width, 40)
                    if kind == "all":
                        policy = workbook[POLICY]
                        self.assertEqual(policy["E2"].value, summary)
                        self.assertEqual(policy.row_dimensions[2].height, MAX_DATA_ROW_HEIGHT)
                        self.assertLess(policy.row_dimensions[3].height, policy.row_dimensions[2].height)
                        self.assertGreaterEqual(policy.column_dimensions["E"].width, 40)
                finally:
                    workbook.close()
                result = import_xlsx(self.db, BytesIO(data), dry_run=True)
                self.assertEqual(result["errors"], [])
                self.assertTrue(all(row["will_insert"] == row["will_update"] == 0
                                    for row in result["tables"].values()))

    def test_scoped_patent_refresh_preserves_other_links_and_affiliations(self):
        patents = records["patents"]
        with self.db.write() as conn:
            teacher = self.teacher(conn, "patent-untrusted", "王老师", "x", 研究方向关键词="古代文学")
            first, second = [
                upsert_entry(conn, None, Entry("patents", key, {"专利名称": title, "发明人": "王老师"}, ""),
                             return_id=True)[1]
                for key, title in (("target", "新型材料"), ("unrelated", "一种图像识别方法"))
            ]
            for id in (first, second):
                conn.execute(patent_faculty.insert().values(patent_id=id, faculty_id=teacher,
                    inventor_name="王老师", source_id="", evidence="patent_unit"))
            code = conn.scalar(select(patents.c.record_code).where(patents.c.id == first))
        preview = link_faculty_patents(self.db, patent_codes=[code], dry_run=True)
        self.assertEqual((preview["removed"], preview["affiliations"]["total"]), (1, 1))
        result = link_faculty_patents(self.db, patent_codes=[code])
        self.assertEqual(result["removed"], 1)
        with self.db.engine.connect() as conn:
            self.assertEqual(conn.scalars(select(patent_faculty.c.patent_id)).all(), [second])

    def test_faculty_profile_filters_agree_between_list_excel_and_filtered_review(self):
        linked, empty, support, full, _ = self.academic_fixture()
        with TestClient(create_app(self.path)) as client:
            for state, expected in (("all", {linked, empty, full}), ("complete", {full}), ("bare", {linked, empty}),
                                    ("bare_with_outputs", {linked}), ("bare_no_outputs", {empty})):
                args = {"unit_scope": "academic", "profile_state": state}
                payload = client.get("/api/records/faculty", params=args).json()
                self.assertEqual({row["id"] for row in payload["items"]}, expected)
            response = client.get("/api/export/xlsx", params=args | {"kind": "faculty", "q": "刘老师"})
            workbook = load_workbook(BytesIO(response.content), read_only=True)
            try:
                rows = list(workbook[RESEARCH].values)
                self.assertEqual([row[rows[1].index("姓名")] for row in rows[2:]], ["刘老师"])
            finally:
                workbook.close()
            self.assertEqual(client.get("/api/records/faculty", params={"profile_state": "bare_no_outputs"})
                             .json()["total"], 2)
            result = client.post("/api/records/faculty/batch-review", json=args | {"target": "approved", "filtered": True})
            self.assertEqual(result.json(), {"updated": 1})
            self.assertEqual(client.get(f"/api/records/faculty/{support}").json()["review_status"], "pending")
            self.assertEqual(client.get("/api/export/xlsx?kind=papers&unit_scope=academic").status_code, 422)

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

    def test_list_excel_export_uses_applied_search_and_review_across_categories(self):
        with TestClient(create_app(self.path)) as client:
            for kind, spec in SPECS.items():
                with self.subTest(kind=kind):
                    for title, status in (("匹配结果甲", "approved"), ("匹配结果乙", "approved"),
                                          ("匹配但待审核", "pending"), ("其他结果", "approved")):
                        created = client.post(f"/api/records/{kind}", json={
                            "values": {spec.title: title}, "review_status": status,
                        })
                        self.assertEqual(created.status_code, 201, created.text)
                    filters = {"q": "匹配", "review": "approved"}
                    result = client.get(f"/api/records/{kind}", params=filters | {"limit": 1}).json()
                    self.assertEqual((result["total"], len(result["items"])), (2, 1))

                    response = client.get("/api/export/xlsx", params=filters | {"kind": kind})
                    self.assertEqual(response.status_code, 200, response.text[:100])
                    workbook = load_workbook(BytesIO(response.content), read_only=True)
                    try:
                        self.assertEqual(workbook.sheetnames, [spec.sheet])
                        rows = list(workbook[spec.sheet].values)
                        header_index = 1 if spec.sheet == RESEARCH else 0
                        name_column = rows[header_index].index(spec.title)
                        self.assertCountEqual([row[name_column] for row in rows[header_index + 1:]],
                                              ["匹配结果甲", "匹配结果乙"])
                    finally:
                        workbook.close()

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
        self.assertEqual(result["affiliations"], {"before": 2, "after": 3, "filled": 1, "removed": 0, "total": 5})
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

    def test_inferred_affiliations_are_replaceable_and_do_not_confirm_themselves(self):
        patents, faculty = records["patents"], records["faculty"]
        with self.db.write() as conn:
            first = self.teacher(conn, "first", "王一", "x", 研究方向详述="铁电材料")
            second = self.teacher(conn, "second", "赵二", "y")
            patent = upsert_entry(conn, None, Entry("patents", "derived", {
                "专利名称": "铁电器件", "发明人": "王一"}, ""), return_id=True)[1]
            paper = upsert_entry(conn, None, Entry("papers", "derived", {"论文标题": "推断归属"}, ""),
                                 return_id=True)[1]
        for teacher, unit in ((first, self.units["x"]), (second, self.units["y"])):
            desired = {(paper, teacher): dict(paper_id=paper, faculty_id=teacher,
                author_name="署名", author_ref="", evidence="email", source_id="")}
            with patch("app.paper_faculty.build_links", return_value=desired):
                link_faculty_papers(self.db)
            with self.db.engine.connect() as conn:
                self.assertEqual(conn.execute(select(paper_org.c.unit_id, paper_org.c.basis)).one(),
                                 (unit, "inferred"))
        with patch("app.paper_faculty.build_links", return_value={}):
            self.assertEqual(link_faculty_papers(self.db)["affiliations"]["inferred_removed"], 1)
        self.assertEqual(link_faculty_patents(self.db)["by_evidence"], {"topic_match": 1})
        with self.db.write() as conn:
            conn.execute(update(faculty).where(faculty.c.id == first).values(values={"姓名": "王一", "研究方向详述": "历史学"}))
        result = link_faculty_patents(self.db)
        self.assertEqual((result["links"], result["affiliations"]["removed"]), (0, 1))
        with self.db.engine.connect() as conn:
            self.assertIsNone(conn.scalar(select(patents.c.org_unit_id).where(patents.c.id == patent)))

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
