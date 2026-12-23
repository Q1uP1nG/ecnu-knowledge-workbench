import gzip
import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from fastapi.testclient import TestClient
from sqlalchemy import delete, select, update

from app.db import Database, digest, now, paper_faculty, paper_org, patent_faculty, records, snapshots, sources
from app.cnki_evidence import APPOINTMENT, UNIT, identity_matcher, unit_evidence
from app.enrich import teacher_works
from app.faculty_identity import confirm_identity
from app.main import create_app
from app.faculty_merge import merge_faculty
from app.paper_authors import UNIQUE_SCHOOL_NAME, author_name_updates, name_key
from app.paper_cnki import CNKI, CNKI_KEY, cnki_links
from app.paper_faculty import OPENALEX, link_faculty_papers, related_records
from app.patent_faculty import paper_evidence
from app.collectors.openalex import match_affiliation_units, paper_unit_names
from app.collectors.transfer import patent_affiliation
from app.store import Entry, Unit, list_records, norm, platform_scholars, sync_units, units, upsert_entry


class PaperFacultyLinks(unittest.TestCase):
    def test_cnki_alias_and_person_scoped_evidence(self):
        self.assertEqual(unit_evidence("甲乙", "", "中国语言文学系", ["中文系"]), UNIT)
        self.assertEqual(unit_evidence("甲乙", "", "物理学院", ["物理与电子科学学院"]), UNIT)
        url = "https://faculty.ecnu.edu.cn/_s19/qwp/main.psp"
        self.assertEqual(unit_evidence("齐卫平", url, "政治与国际关系学院", ["马克思主义学院"]), APPOINTMENT)
        self.assertIsNone(unit_evidence("齐卫平", url + "2", "政治与国际关系学院", ["马克思主义学院"]))
        self.assertIsNone(unit_evidence("其他", url, "政治与国际关系学院", ["马克思主义学院"]))
        title = "区域经济发展与教育投入研究"
        match = identity_matcher(dict.fromkeys([1, 2], ("", title + "测试学报", "")), {})
        self.assertEqual(match("甲乙", {1, 2}, {1}, title, "测试学报", [], {}), (None, None))
        self.assertEqual(match("甲乙", {1}, {1}, title, "另一学报", [], {}), (None, None))

    def test_cnki_identity_evidence_and_multiline_export(self):
        db, unit = self.school_fixture()
        title = "基于光学理论的教学课程分析与实践"
        with db.write() as conn:
            conn.execute(sources.insert().values(id=CNKI, label="知网", cron=""))
            def teacher(key, name, dept, works=""):
                return upsert_entry(conn, None, Entry("faculty", key,
                    {"姓名": name, "代表性成果": works}, "", org_id=unit[dept]), return_id=True)[1]
            person = teacher("one", "王一", "测试物理学院", title + "[J]. 测试学报，2025")
            teacher("two", "王一", "测试生物学院")
            other = teacher("three", "赵三", "测试物理学院")
            blocks = []
            def paper(t, names, affiliation):
                blocks.append(f"SrcDatabase-库:期刊\nTitle-题名:{t}\nAuthor-作者:{names}\nOrgan-单位:{affiliation}\n")
                return upsert_entry(conn, CNKI, Entry("papers", CNKI_KEY + digest(name_key(t)),
                    {"论文标题": t, "作者": names, "发表期刊/会议": "测试学报"}, ""), return_id=True)[1]
            profile = paper(title, "刘四\n;王一", "华东师范大学;其他大学")
            sole = paper("独著论文", "赵三", "华东师范大学测试物理学院光学系")
            paper("同名论文", "王一", "华东师范大学测试物理学院光学系")
            paper("混合单位", "赵三", "其他大学;华东师范大学测试物理学院光学系")
            paper("多作者", "赵三;刘四", "华东师范大学测试物理学院光学系")
            data = "".join(blocks)
            conn.execute(snapshots.insert().values(source_id=CNKI, url="urn:test", request_key="test",
                content_hash=digest(data), content_type="text/plain", http_status=200, fetched_at=now(),
                last_seen_at=now(), content_gzip=gzip.compress(data.encode())))
        self.assertEqual(link_faculty_papers(db)["added"], 2)
        self.assertEqual(link_faculty_papers(db)["added"], 0)
        with db.engine.connect() as conn:
            self.assertEqual({(r.paper_id, r.faculty_id): r.evidence for r in conn.execute(select(paper_faculty))},
                             {(profile, person): "cnki_profile", (sole, other): "cnki_alias"})
            self.assertFalse(conn.execute(select(paper_org)).first())
            self.assertFalse(cnki_links(conn, {}, {}, None, set(), {(profile, person), (sole, other)}))

    def school_fixture(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        db = Database(Path(temp.name) / "trial.sqlite3")
        self.addCleanup(db.engine.dispose)
        db.initialize()
        sync_units(db, [Unit("school", "测试校", "学校"),
                        Unit("optics", "测试物理学院", "学院", "school"),
                        Unit("bio", "测试生物学院", "学院", "school")])
        return db, {row["name"]: row["id"] for row in units(db)}

    def test_unique_school_name_augments_each_author_without_using_the_link_as_proof(self):
        db, unit = self.school_fixture()
        optics, bio = unit["测试物理学院"], unit["测试生物学院"]
        sync_units(db, [Unit("platform", "测试研究平台", "研究机构", "school")])
        platform = next(row["id"] for row in units(db) if row["unit_key"] == "platform")
        school = "华东师范大学"
        optics_credit = f"{school}测试物理学院"
        bio_credit = f"{school}测试生物学院"

        def teacher(conn, key, name, unit_id):
            return upsert_entry(conn, "ecnu_faculty", Entry("faculty", key, {"姓名": name}, "",
                                org_id=unit_id), return_id=True)[1]

        def author(name, affiliation, institute="I66867065"):
            return {"raw_author_name": name, "affiliations": [
                {"raw_affiliation_string": affiliation, "institution_ids": [institute]}]}

        def paper(conn, work_id, credited, org_ids=(), *, revised=False):
            url = f"https://openalex.org/{work_id}"
            fields = {"论文标题": work_id if not revised else f"Updated title {work_id}", "作者": credited,
                      "第一作者": credited.partition(";")[0], "通讯作者/联系人": credited.partition(";")[0]}
            return upsert_entry(conn, OPENALEX, Entry("papers", f"openalex:{work_id}", fields, url,
                                org_ids=org_ids), return_id=True)[1]

        with db.write() as conn:
            li = teacher(conn, "li", "李明", optics)
            wang = teacher(conn, "wang", "王小明", optics)
            wang_other = teacher(conn, "wang2", "王小明", bio)
            zhou = teacher(conn, "zhou", "周杰", bio)
            teacher(conn, "zhang1", "张宇", optics)
            teacher(conn, "zhang2", "张宇", bio)
            mixed = paper(conn, "W101", "Jie Zhou; Xiaoming Wang", (platform,))
            weak = paper(conn, "W102", "Ming Li")
            excluded = paper(conn, "W103", "Ming Li; Yu Zhang; Xiaoming Wang")
            works = [
                dict(id="W101", authorships=[author("Jie Zhou", bio_credit), author("Xiaoming Wang", school)]),
                dict(id="W102", authorships=[author("Ming Li", school)]),
                dict(id="W103", authorships=[author("Ming Li", bio_credit), author("Yu Zhang", school),
                                            author("Xiaoming Wang", "其他大学", "I1")]),
            ]
            timestamp = now()
            snapshot = conn.execute(snapshots.insert().values(
                source_id=OPENALEX, url="https://api.openalex.org/works", request_key="authors",
                content_hash="original", content_type="application/json", http_status=200,
                fetched_at=timestamp, last_seen_at=timestamp,
                content_gzip=gzip.compress(json.dumps({"results": works}).encode())
            )).inserted_primary_key[0]
        confirm_identity(db, [wang, wang_other])
        with patch("app.paper_faculty.cnki_links", wraps=cnki_links) as cnki:
            result = link_faculty_papers(db)
            self.assertEqual(set(cnki.call_args.args[1]), {(mixed, zhou)})
        self.assertEqual(result["by_evidence"], {"name_unit": 1, UNIQUE_SCHOOL_NAME: 2})
        self.assertEqual([(item["id"], item["evidence"])
                          for item in related_records(db, "faculty", wang_other, 10, 0)["items"]],
                         [(mixed, UNIQUE_SCHOOL_NAME)])
        self.assertEqual({item["id"] for item in related_records(db, "papers", mixed, 10, 0)["items"]}, {zhou, wang})
        self.assertEqual(related_records(db, "papers", excluded, 10, 0)["total"], 0)
        self.assertEqual({row["id"] for row in list_records(db, "faculty", profile_state="bare_with_outputs")["items"]},
                         {zhou})
        with db.engine.connect() as conn:
            self.assertEqual(conn.scalars(platform_scholars([platform])).all(), [zhou])
            self.assertEqual(set(teacher_works(conn, [li, wang, wang_other, zhou])), {zhou})
            writings, coworkers = paper_evidence(conn)
            self.assertEqual(set(writings), {zhou})
            self.assertFalse(coworkers)
            self.assertFalse(conn.execute(select(paper_org).where(paper_org.c.paper_id == weak)).first())
        with db.write() as conn:
            self.assertEqual(paper(conn, "W102", "Ming Li", revised=True), weak)
        with db.engine.connect() as conn:
            values = conn.scalar(select(records["papers"].c["values"]).where(records["papers"].c.id == weak))
            self.assertEqual([values[field] for field in ("作者", "第一作者", "通讯作者/联系人")], ["Ming Li"] * 3)
        dry = link_faculty_papers(db, dry_run=True)
        self.assertEqual((dry["added"], dry["removed"], dry["updated"], dry["author_names"]["updated"]), (0, 0, 0, 0))
        with db.write() as conn:
            works[1]["authorships"] = [author("Ming Li", optics_credit)]
            conn.execute(update(snapshots).where(snapshots.c.id == snapshot).values(
                content_gzip=gzip.compress(json.dumps({"results": works}).encode())))
        upgraded = link_faculty_papers(db)
        self.assertEqual((upgraded["added"], upgraded["removed"], upgraded["updated"]), (0, 0, 1))
        self.assertEqual(related_records(db, "papers", weak, 10, 0)["items"][0]["evidence"], "name_unit")

    def test_merge_preserves_verified_doi_from_previous_profile(self):
        db, _ = self.school_fixture()
        sync_units(db, [Unit("humanities", "人文社会科学学院", "学院", "school"), Unit("history", "历史学系", "系", "school")])
        ids = {row["unit_key"]: row["id"] for row in units(db)}
        previous = "https://faculty.ecnu.edu.cn/previous"
        doi = "10.1234/prior-profile"
        works = {"results": [{"id": "W123", "doi": doi, "authorships": [{"raw_author_name": "王甲",
                   "author": {"id": "A123"}, "raw_affiliation_strings": ["East China Normal University"]}]}]}
        with db.write() as conn:
            old = upsert_entry(conn, "ecnu_faculty", Entry("faculty", previous, {"姓名": "王甲", "代表性成果": doi},
                previous, org_id=ids["humanities"]), return_id=True)[1]
            keep = upsert_entry(conn, "ecnu_faculty", Entry("faculty", "current", {"姓名": "王甲", "代表性成果": "院系主页成果"},
                "", org_id=ids["history"]), return_id=True)[1]
            paper = upsert_entry(conn, OPENALEX, Entry("papers", "openalex:W123", {"论文标题": "同人合并论文"}, ""), return_id=True)[1]
            stamp = now()
            for source, url, payload, media in (("ecnu_faculty", previous, f'<a href="https://doi.org/{doi}">论文</a>', "text/html"),
                    (OPENALEX, "urn:merged-profile:work", json.dumps(works), "application/json")):
                conn.execute(snapshots.insert().values(source_id=source, url=url, request_key=url,
                    content_hash=digest(payload), content_type=media, http_status=200,
                    fetched_at=stamp, last_seen_at=stamp, content_gzip=gzip.compress(payload.encode())))
        self.assertEqual(link_faculty_papers(db)["added"], 1)
        merge_faculty(db, [(keep, old)], prefer_first=True)
        self.assertEqual(link_faculty_papers(db, dry_run=True)["removed"], 0)
        with db.engine.connect() as conn:
            self.assertEqual(conn.execute(select(paper_faculty.c.paper_id, paper_faculty.c.faculty_id)).one(), (paper, keep))

    def test_internal_education_signatures_link_without_absorbing_independent_units(self):
        db, _ = self.school_fixture()
        names = ("教育学部", "教师教育学院", "体育与健康学院", "上海智能教育研究院")
        sync_units(db, [Unit(f"test:{name}", name, "学院", "school") for name in names])
        ids = {row["name"]: row["id"] for row in units(db)}
        education = ids["教育学部"]
        aliases = paper_unit_names(db)
        for text in ("华东师范大学上海终身教育研究院", "Institute of Higher Education, East China Normal University"):
            self.assertEqual(match_affiliation_units(text, aliases), {education})
            self.assertEqual(patent_affiliation(db, text, ""), education)
        for text in ("College of Teacher Education", "College of Physical Education and Health",
                     "Physical Education", "Shanghai Institute of Intelligent Education", "Department of Education Policy"):
            self.assertNotIn(education, match_affiliation_units(f"{text}, East China Normal University", aliases))
            self.assertNotEqual(patent_affiliation(db, text, ""), education)
        with db.write() as conn:
            conn.execute(sources.insert().values(id=CNKI, label="知网", cron=""))
            _, teacher = upsert_entry(conn, "ecnu_faculty", Entry("faculty", "teacher", {"姓名": "王一"}, "",
                                                                 org_id=education), return_id=True)
            title = "A historical study of classroom teaching methods"
            _, matched = upsert_entry(conn, "ecnu_faculty", Entry("faculty", "teacher-lin",
                {"姓名": "李林", "代表性成果": title}, "", org_id=education), return_id=True)
            upsert_entry(conn, "ecnu_faculty", Entry("faculty", "teacher-lin2", {"姓名": "李琳"}, "", org_id=education))
            _, cnki = upsert_entry(conn, CNKI, Entry("papers", CNKI_KEY + digest(norm("知网别名")),
                                    {"论文标题": "知网别名", "作者": "王一"}, ""), return_id=True)
            originals = "SrcDatabase-来源库: 期刊\nTitle-题名: 知网别名\nAuthor-作者: 王一\nOrgan-单位: 华东师范大学上海终身教育研究院"
            works, expected_orgs = [], {cnki: education}
            for i, (unit, text) in enumerate(zip(names, ("Institute of Higher Education",
                    "College of Teacher Education", "College of Physical Education and Health",
                    "Shanghai Institute of Intelligent Education")), 1):
                key = f"W{i}"
                _, pid = upsert_entry(conn, OPENALEX, Entry("papers", f"openalex:{key}", {"论文标题": key}, "",
                    org_ids=() if i == 1 else (ids[unit],)), return_id=True)
                expected_orgs[pid] = ids[unit]
                works.append({"id": key, "authorships": [{"raw_author_name": "王一",
                    "raw_affiliation_strings": [text + ", East China Normal University"]}]})
            _, ambiguous = upsert_entry(conn, OPENALEX, Entry("papers", "openalex:W5", {"论文标题": title}, ""), return_id=True)
            expected_orgs[ambiguous] = education
            works.append({"id": "W5", "authorships": [{"raw_author_name": "Lin Li", "raw_affiliation_strings":
                          ["Department of Education, East China Normal University"]}]})
            stamp = now()
            for source, data, media in ((CNKI, originals, "text/plain"),
                    (OPENALEX, json.dumps({"results": works}), "application/json")):
                conn.execute(snapshots.insert().values(source_id=source, url=f"urn:{source}", request_key=source,
                    content_hash=digest(data), content_type=media, http_status=200, fetched_at=stamp,
                    last_seen_at=stamp, content_gzip=gzip.compress(data.encode())))
        result = link_faculty_papers(db)
        self.assertEqual(result["affiliations"]["education_source_added"], 3)
        with db.engine.connect() as conn:
            self.assertEqual(dict(conn.execute(select(paper_org.c.paper_id, paper_org.c.unit_id)).all()), expected_orgs)
            self.assertEqual(set(conn.execute(select(paper_faculty.c.paper_id, paper_faculty.c.faculty_id)).all()),
                             {(cnki, teacher), (cnki + 1, teacher), (ambiguous, matched)})
        preview = link_faculty_papers(db, dry_run=True)
        self.assertEqual([preview[key] for key in ("added", "removed", "updated")], [0, 0, 0])
        self.assertEqual(preview["affiliations"]["education_source_added"], 0)

    def test_cnki_uses_unique_local_names_and_independent_coauthors(self):
        db, unit = self.school_fixture()
        optics, biology = unit["测试物理学院"], unit["测试生物学院"]
        with db.write() as conn:
            conn.execute(sources.insert().values(id=CNKI, label="知网", cron=""))

            def add(kind, key, values, *, dept=None, departments=(), source=None):
                return upsert_entry(conn, source, Entry(kind, key, values, "", org_id=dept,
                                                        org_ids=departments), return_id=True)[1]

            teacher, other, peer_a, peer_b, outsider, *_ = [
                add("faculty", f"f{index}", {"姓名": name}, dept=department)
                for index, (name, department) in enumerate((("王一", optics), ("王一", biology), ("陈二", optics),
                    ("孙三", optics), ("赵五", biology), ("李四", optics), ("李四", optics)))
            ]
            scoped = add("papers", "direct", {"论文标题": "有院系", "作者": "王一；陈二,赵五、李四"},
                         departments=(optics,), source=CNKI)
            unsupported = add("papers", "unscoped", {"论文标题": "无佐证", "作者": "赵五;陌生人"}, source=CNKI)
            grouped_title = "有合作佐证"
            inferred = add("papers", CNKI_KEY + digest(norm(grouped_title)),
                           {"论文标题": grouped_title, "作者": "错误拼写"}, source=CNKI)
            original = ("SrcDatabase-来源库: 期刊\nTitle-题名: 有合作佐证\n"
                        "Author-作者: 王一;陈二;孙三;赵五\nOrgan-单位: 华东师范大学\n")
            stamp = now()
            conn.execute(snapshots.insert().values(source_id=CNKI, url="urn:cnki:test", request_key="local:test",
                content_hash=digest(original), content_type="text/plain", http_status=0, fetched_at=stamp,
                last_seen_at=stamp, content_gzip=gzip.compress(original.encode())))
            for index, academic in enumerate((peer_a, peer_b)):
                patent_id = add("patents", f"p{index}", {"专利名称": f"已有发明{index}"}, dept=optics)
                for faculty_id in (teacher, academic):
                    conn.execute(patent_faculty.insert().values(patent_id=patent_id, faculty_id=faculty_id,
                        inventor_name="已有", source_id="test", evidence="patent_unit"))

        preview = link_faculty_papers(db, dry_run=True)
        self.assertEqual((preview["cnki"]["links"], preview["affiliations"]["filled"]), (3, 1))
        with db.engine.connect() as conn:
            self.assertEqual(conn.execute(select(paper_faculty)).all(), [])
        link_faculty_papers(db)
        after = link_faculty_papers(db, dry_run=True)
        self.assertEqual((after["added"], after["removed"], after["updated"], after["affiliations"]["filled"]), (0, 0, 0, 0))
        with db.engine.connect() as conn:
            self.assertEqual({(row.paper_id, row.faculty_id): row.evidence for row in conn.execute(select(paper_faculty))},
                             {(scoped, teacher): "cnki_unit", (scoped, peer_a): "cnki_unit",
                              (inferred, teacher): "cnki_coauthors"})
            self.assertEqual(conn.execute(select(paper_org.c.unit_id).where(paper_org.c.paper_id == inferred)).scalar_one(),
                             optics)
            self.assertFalse(conn.execute(select(paper_faculty).where(
                (paper_faculty.c.paper_id == unsupported) | paper_faculty.c.faculty_id.in_((other, outsider)))).all())

    def test_author_display_preserves_order_foreign_names_and_doubtful_matches(self):
        linked = [(1, "Yang Chen", "陈阳"), (2, "Hai-Bo Yang", "杨海波"), (3, "Fang Zhiwei", "方致伟"),
                  (4, "John Author", "John Author"), (5, "Z. Wang", "王卓"), (6, "Z. Wang", "王哲")]
        before = {"作者": "Chen, YANG; Hai‐Bo Yang、方致伟 Fang Zhiwei, John Author;Z. Wang;Alice Doe",
                  "第一作者": "Chen, Yang", "通讯作者/联系人": "HAI-BO YANG、Alice Doe"}
        revisions, skipped = author_name_updates(before, (), linked)
        self.assertEqual(revisions, {"作者": "陈阳; 杨海波、方致伟, John Author;Z. Wang;Alice Doe",
                                     "第一作者": "陈阳", "通讯作者/联系人": "杨海波、Alice Doe"})
        self.assertEqual(skipped["ambiguous_items"], 1)
        self.assertEqual(author_name_updates(before | revisions, (), linked)[0], {})
        repeated = {"作者": "Yang Chen, Yang Chen;Alice Doe", "第一作者": "Yang Chen"}
        revisions, skipped = author_name_updates(repeated, (), linked)
        self.assertEqual((revisions, skipped["ambiguous_items"]), ({}, 3))
        revisions, skipped = author_name_updates(before, ("第一作者",), linked)
        self.assertNotIn("第一作者", revisions)
        self.assertEqual(skipped["locked_items"], 1)

    def test_author_display_survives_paper_upsert_without_creating_locks(self):
        db, unit = self.school_fixture()
        optics = unit["测试物理学院"]
        table = records["papers"]
        values = {"论文标题": "Optical Design", "作者": "Yue Li,Jane Doe", "第一作者": "Yue Li",
                  "通讯作者/联系人": "Yue Li"}
        entry = Entry("papers", "openalex:W15", values, "https://openalex.org/W15")
        with db.write() as conn:
            _, teacher = upsert_entry(conn, "ecnu_faculty", Entry("faculty", "teacher", {"姓名": "李玥"},
                                                               "", org_id=optics), return_id=True)
            _, paper = upsert_entry(conn, OPENALEX, entry, return_id=True)
            author = {"raw_author_name": "Yue Li", "author": {"id": "A15"},
                      "affiliations": [{"raw_affiliation_string": "华东师范大学测试物理学院"}]}
            data = json.dumps({"results": [{"id": "W15", "authorships": [author]}]})
            stamp = now()
            conn.execute(snapshots.insert().values(source_id=OPENALEX, url="https://api.openalex.org/works",
                request_key=digest("works"), content_hash=digest(data), content_type="application/json",
                http_status=200, fetched_at=stamp, last_seen_at=stamp, content_gzip=gzip.compress(data.encode())))
            conn.execute(update(table).where(table.c.id == paper).values(
                locked_fields=["通讯作者/联系人"], is_manual_locked=True, review_status="approved"))
        self.assertEqual(link_faculty_papers(db, dry_run=True)["author_names"]["updated"], 1)
        with db.engine.connect() as conn:
            self.assertEqual(conn.scalar(select(table.c["values"]).where(table.c.id == paper))["作者"], "Yue Li,Jane Doe")
        self.assertEqual(link_faculty_papers(db)["author_names"]["updated"], 1)
        with db.write() as conn:
            self.assertEqual(upsert_entry(conn, OPENALEX, entry), "skipped")
            refreshed = Entry("papers", entry.key, values | {"发表年份": 2026}, entry.url)
            self.assertEqual(upsert_entry(conn, OPENALEX, refreshed), "updated")
            row = conn.execute(select(table).where(table.c.id == paper)).mappings().one()
            self.assertEqual(row["values"]["作者"], "李玥,Jane Doe")
            self.assertEqual(row["values"]["第一作者"], "李玥")
            self.assertEqual(row["values"]["通讯作者/联系人"], "Yue Li")
            self.assertEqual((row["locked_fields"], row["is_manual_locked"], row["review_status"]),
                             (["通讯作者/联系人"], True, "approved"))
            self.assertEqual(conn.scalar(select(paper_faculty.c.faculty_id)), teacher)
        self.assertEqual(link_faculty_papers(db, dry_run=True)["author_names"]["updated"], 0)

    def test_links_use_author_affiliation_and_preserve_existing_records(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "workbench.sqlite3"
        db = Database(path)
        self.addCleanup(db.engine.dispose)
        db.initialize()
        sync_units(db, [Unit("school", "测试校", "学校"), Unit("optics", "测试物理学院", "学院", "school"),
                        Unit("bio", "测试生物学院", "学院", "school")])
        unit = {row["name"]: row["id"] for row in units(db)}
        faculty_path = "https://faculty.ecnu.edu.cn/liyue"
        faculty_table = records["faculty"]

        def cache(conn, source, url, body, media):
            stamp = now()
            conn.execute(snapshots.insert().values(source_id=source, url=url, request_url=url,
                         request_key=digest(url), content_hash=digest(body), content_type=media, http_status=200,
                         fetched_at=stamp, last_seen_at=stamp, content_gzip=gzip.compress(body.encode())))

        def authorship(name, institute, *, author_id="A20", orcid=None):
            return {"raw_author_name": name, "author": {"id": "https://openalex.org/" + author_id},
                    "raw_orcid": orcid, "institutions": [{"id": "https://openalex.org/I66867065"}],
                    "affiliations": [{"raw_affiliation_string": institute,
                                      "institution_ids": ["https://openalex.org/I66867065"]}]}

        test_orcid = "0000-0003-0004-123X"
        authors = [
            [authorship("Yue Li", "east china normal university", orcid="https://orcid.org/" + test_orcid)],
            [authorship("Yue Li", "east china normal university")],
            [authorship("Yue Li", "测试生物学院，华东师范大学", author_id="A21")],
            [authorship("Yue Li", "east china normal university", author_id="A21"), {
                "raw_author_name": "Other Author", "affiliations": [
                    {"raw_affiliation_string": "测试物理学院，华东师范大学", "institution_ids": ["I66867065"]}],
            }],
            [authorship("Yue Li", "测试生物学院，华东师范大学", author_id="A22")],
            [authorship("Yue Li", "测试物理学院，华东师范大学", author_id="A20")],
        ]
        with db.write() as conn:
            faculty_ids = []
            for n, dept in enumerate(("测试物理学院", "测试生物学院", "测试生物学院")):
                _, faculty_id = upsert_entry(conn, "ecnu_faculty", Entry("faculty", f"teacher:{n}",
                    {"姓名": "李玥" if n != 2 else "李悦", "所属学院/系": dept},
                    faculty_path if n == 0 else "", org_id=unit[dept]), return_id=True)
                faculty_ids.append(faculty_id)
            target, _, _ = faculty_ids
            cache(conn, "ecnu_faculty", faculty_path, f'<a href="https://orcid.org/{test_orcid}">ORCID</a>', "text/html")
            work_ids = []
            works = []
            for n, authorships in enumerate(authors, 1):
                doi = f"https://doi.org/10.1000/{n}"
                _, oid = upsert_entry(conn, OPENALEX, Entry("papers", f"openalex:W{n}",
                    {"论文标题": f"Cached paper {n}", "发表年份": 2025, "DOI/链接": doi},
                    f"https://openalex.org/W{n}"), return_id=True)
                work_ids.append(oid)
                works.append({"id": f"https://openalex.org/W{n}", "doi": doi, "authorships": authorships})
            cache(conn, OPENALEX, "https://api.openalex.org/works", json.dumps({"results": works}), "application/json")
            lens_doi = "https://doi.org/10.1000/lens"
            lens = "ecnu_lens_scholar"
            _, lens_id = upsert_entry(conn, lens, Entry("papers", "doi:10.1000/lens",
                {"论文标题": "Lens paper", "发表年份": 2025, "DOI/链接": lens_doi}, lens_doi), return_id=True)
            cache(conn, lens, "https://api.lens.org/scholarly/search", json.dumps({"data": [{
                "external_ids": [{"type": "doi", "value": "10.1000/lens"}],
                "authors": [{"first_name": "Yue", "last_name": "Li", "affiliations": [{
                    "name_original": "测试物理学院，华东师范大学",
                    "ids": [{"type": "ror", "value": "02n96ep67"}],
                }]}],
            }]}), "application/json")
        preview = link_faculty_papers(db, dry_run=True)
        self.assertEqual((preview["links"], preview["faculty"]), (4, 1))
        with db.engine.connect() as conn:
            self.assertFalse(conn.execute(select(paper_faculty)).first())
            before = conn.execute(select(faculty_table)).all()
        self.assertEqual(link_faculty_papers(db)["added"], 4)
        self.assertEqual(link_faculty_papers(db)["updated"], 0)
        with db.engine.connect() as conn:
            self.assertEqual(before, conn.execute(select(faculty_table)).all())
            self.assertEqual(dict(conn.execute(select(paper_faculty.c.paper_id, paper_faculty.c.evidence)).all()), {
                work_ids[0]: "orcid", work_ids[1]: "author_id", work_ids[5]: "author_id", lens_id: "name_unit",
            })
        with TestClient(create_app(path)) as client:
            teacher = client.get(f"/api/records/faculty/{target}/related?limit=1&offset=1").json()
            self.assertEqual((teacher["kind"], teacher["total"], len(teacher["items"])), ("papers", 4, 1))
            paper = client.get(f"/api/records/papers/{lens_id}/related").json()
            self.assertEqual((paper["kind"], paper["total"], paper["items"][0]["id"]), ("faculty", 1, target))
            self.assertEqual(client.get("/api/records/faculty/999/related").status_code, 404)
        with db.write() as conn:
            conn.execute(delete(faculty_table).where(faculty_table.c.id == target))
            self.assertFalse(conn.execute(select(paper_faculty)).first())
