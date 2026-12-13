import gzip
import hashlib
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import httpx

from app.db import Database
from app.main import RecordForm
from app.paper_faculty import change_relation
from app.store import save_record
from scripts.collect_faculty_publications import Discovery, Work, collect, crossref_work, matches, publisher_works, split_citations


TITLE = "Computer aided filament winding on a conical surface"
DOI = "10.1234/winding"
CITATION = f"Haisheng Li, {TITLE}, Engineering Journal, 2022"


class FacultyPublications(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(TemporaryDirectory())
        self.path = Path(folder) / "workbench.sqlite3"
        self.db = Database(self.path)
        self.addCleanup(self.db.engine.dispose)
        self.db.initialize()

    def create(self, kind, values):
        return save_record(self.db, kind, None, RecordForm(values=values))

    def run_preview(self, faculty_id, handler, urls=()):
        with httpx.Client(transport=httpx.MockTransport(handler)) as client:
            return collect(self.path, [faculty_id], urls, Discovery(client), author_aliases={faculty_id: ["Haisheng Li"]})

    def test_dblp_dump_filters_prefix_and_normalizes_author_suffix(self):
        dump = self.path.with_name("dblp.xml.gz")
        xml = ('<dblp><article key="journals/test/1"><author>Haisheng Li 0001</author>'
               f'<title>{TITLE}.</title><year>2022</year><journal>Engineering Journal</journal>'
               f'<ee>https://doi.org/{DOI}</ee></article></dblp>')
        dump.write_bytes(gzip.compress(xml.encode()))
        faculty = self.create("faculty", {"姓名": "李海晟", "代表性成果": CITATION})
        with httpx.Client(transport=httpx.MockTransport(lambda req: self.fail(str(req)))) as client:
            result = collect(self.path, [faculty["id"]], [], Discovery(client, dblp=dump),
                             author_aliases={faculty["id"]: ["Haisheng Li"]})
        self.assertEqual(result["count"], {"ready": 1})
        self.assertEqual(result["profiles"][0]["results"][0]["candidates"][0]["doi"], "doi:" + DOI)

    def test_tsyzm_uses_issue_and_rejects_foreign_url(self):
        html = ('<meta charset="utf-8"><div class="article-l"><div class="j-title-1">'
                '<a href="https://www.tsyzm.cn/CN/Y2020/V1/I3/8">城市治理与社会发展</a></div>'
                '<div class="j-author">王小明</div></div>')
        with httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(
                200, text=html + html.replace("www.tsyzm.cn", "example.org")))) as client:
            source = Discovery(client)
            for issue in ("2020年第3期", "2020（3）"):
                works = list(source.journal("《探索与争鸣》" + issue, set()))
                self.assertEqual([w.authors for w in works], [("王小明",)])
            self.assertEqual(source.requests["tsyzm"], 1)

    def test_chinese_reference_queue_and_geography_issue(self):
        from scripts.faculty_cn_preview import parse_citation
        raw = "申悦、柴彦威. 基于GPS数据的城市居民通勤弹性研究[J]. 地理学报，2012，67（06）：733-744."
        self.assertEqual(parse_citation(raw)[1:6], ("地理学报", "2012", "6", "733-744", ["申悦", "柴彦威"]))
        self.assertIsNone(parse_citation(raw.replace("（06）", "")))
        self.assertIsNone(parse_citation("《城市治理与社会发展》，《光明日报》2020年第3期"))
        self.assertEqual(parse_citation("《城市治理与社会发展》，《探索与争鸣》2020年第3期")[5], [])
        with patch.object(Discovery, "publisher", return_value=[]) as publisher:
            discovery = Discovery(None)
            list(discovery.journal(raw, set()))
            list(discovery.journal(raw.replace("67（", "70（"), set()))
            publisher.assert_called_once_with("https://www.geog.com.cn/CN/Y2012/V67/I6/733")

    def test_numbered_citations_join_wrapped_lines(self):
        self.assertEqual(split_citations("代表性成果\n1 、 第一篇论文，\n刊名 2021\n[2] 第二篇，2022\n3.第三篇"),
                         [(1, "第一篇论文， 刊名 2021"), (2, "第二篇，2022"), (3, "第三篇")])

    def test_conference_abbreviation_can_supply_the_year(self):
        work = Work(TITLE, ("Haisheng Li",), 2009, "CISP", "https://example.org/paper", None, "publisher")
        self.assertTrue(matches(f"Haisheng Li, {TITLE}, CISP’09, 801–805", work, {"lihaisheng"}))
        self.assertFalse(matches(f"Haisheng Li, {TITLE}, CISP’08, 801–805", work, {"lihaisheng"}))

    def test_local_match_and_manual_exclusion_make_no_requests(self):
        faculty = self.create("faculty", {"姓名": "李海晟", "代表性成果": f"{CITATION}. DOI: {DOI}."})
        paper = self.create("papers", {"论文标题": TITLE, "作者": "Li Haisheng", "发表年份": 2022,
                                      "DOI/链接": f"https://doi.org/{DOI}"})

        def unexpected_request(request):
            self.fail(f"Local matching should not request {request.url.host}")

        result = self.run_preview(faculty["id"], unexpected_request)
        self.assertEqual((result["count"], result["requests"]), ({"existing": 1}, {}))
        self.assertEqual(result["profiles"][0]["results"][0]["candidates"][0]["local_id"], paper["id"])
        change_relation(self.db, "faculty", faculty["id"], "papers", paper["id"], include=False,
                        source_created_at=faculty["created_at"], target_created_at=paper["created_at"])
        result = self.run_preview(faculty["id"], unexpected_request)
        self.assertEqual(result["count"], {"excluded": 1})

    def test_explicit_doi_conflict_stays_in_review(self):
        faculty = self.create("faculty", {"姓名": "李海晟", "代表性成果": f"{CITATION}. DOI: {DOI}."})
        self.create("papers", {"论文标题": TITLE, "作者": "Haisheng Li", "发表年份": 2022,
                               "DOI/链接": "https://doi.org/10.1234/different"})

        def unexpected_request(request):
            self.fail(f"Local conflict should not request {request.url.host}")

        result = self.run_preview(faculty["id"], unexpected_request)
        self.assertEqual(result["count"], {"review": 1})

    def test_existing_relationship_survives_online_and_print_year_difference(self):
        faculty = self.create("faculty", {"姓名": "李海晟", "代表性成果": CITATION})
        paper = self.create("papers", {"论文标题": TITLE, "作者": "Haisheng Li", "发表年份": 2023})
        change_relation(self.db, "faculty", faculty["id"], "papers", paper["id"], include=True,
                        source_created_at=faculty["created_at"], target_created_at=paper["created_at"])

        def unexpected_request(request):
            self.fail(f"Already linked paper should not request {request.url.host}")

        self.assertEqual(self.run_preview(faculty["id"], unexpected_request)["count"], {"linked": 1})

    def test_crossref_accepts_online_year_and_preview_preserves_database(self):
        faculty = self.create("faculty", {"姓名": "李海晟", "代表性成果": CITATION})
        before = hashlib.sha256(self.path.read_bytes()).hexdigest()

        def crossref(request):
            self.assertEqual((request.url.host, request.url.params["query.bibliographic"]),
                             ("api.crossref.org", TITLE))
            return httpx.Response(200, json={"message": {"items": [{
                "title": [TITLE], "type": "journal-article", "DOI": DOI, "author": [{"given": "Haisheng", "family": "Li"}],
                "issued": {"date-parts": [[2023, 1]]}, "published-online": {"date-parts": [[2022, 10]]},
                "container-title": ["Engineering Journal"],
            }]}})

        result = self.run_preview(faculty["id"], crossref)
        self.assertEqual((result["count"], result["requests"]), ({"ready": 1}, {"crossref": 1}))
        work = result["profiles"][0]["results"][0]["candidates"][0]
        self.assertEqual((work["year"], work["alternate_years"]), (2023, (2022,)))
        self.assertEqual(hashlib.sha256(self.path.read_bytes()).hexdigest(), before)

    def test_near_title_is_candidate_for_review(self):
        faculty = self.create("faculty", {"姓名": "李海晟", "代表性成果": CITATION})

        def lookup(request):
            if request.url.host == "api.crossref.org":
                return httpx.Response(200, json={"message": {"items": [{
                    "title": [TITLE.replace("aided", "aidded")], "type": "journal-article", "DOI": DOI,
                    "author": [{"given": "Haisheng", "family": "Li"}], "issued": {"date-parts": [[2022]]},
                }]}})
            return httpx.Response(200, json={"results": []})

        result = self.run_preview(faculty["id"], lookup)
        self.assertEqual((result["count"], result["requests"]), ({"review": 1}, {"crossref": 1, "openalex": 1}))
        self.assertEqual(result["profiles"][0]["results"][0]["candidates"][0]["doi"], f"doi:{DOI}")

    def test_optional_pubmed_fallback_checks_author(self):
        faculty = self.create("faculty", {"姓名": "李海晟", "代表性成果": CITATION})
        def lookup(request):
            if request.url.host == "api.crossref.org":
                return httpx.Response(200, json={"message": {"items": []}})
            if request.url.host == "api.openalex.org":
                return httpx.Response(200, json={"results": []})
            self.assertEqual(request.url.host, "www.ebi.ac.uk")
            self.assertEqual(request.url.params["query"], f'SRC:MED AND TITLE:"{TITLE}"')
            record = {"title": TITLE, "source": "MED", "pmid": "123", "pubYear": "2022",
                      "authorList": {"author": [{"firstName": first, "lastName": "Li"}]},
                      "journalInfo": {"journal": {"title": "Engineering Journal"}}}
            return httpx.Response(200, json={"resultList": {"result": [record]}})

        with httpx.Client(transport=httpx.MockTransport(lookup)) as client:
            for first, expected in [("Haisheng", "ready"), ("Wei", "review")]:
                result = collect(self.path, [faculty["id"]], [], Discovery(client, europe_pmc=True),
                                 author_aliases={faculty["id"]: ["Haisheng Li"]})
                self.assertEqual(result["count"], {expected: 1})

    def test_openalex_search_uses_paper_title_instead_of_longer_conference_name(self):
        title = "Realistic page-turning of electronic books"
        faculty = self.create("faculty", {"姓名": "李海晟", "代表性成果":
            f"Chaoran Fan, Li Haisheng, {title}, The 5th international conference on graphic and image processing, 2013"})

        def lookup(request):
            if request.url.host == "api.crossref.org":
                return httpx.Response(200, json={"message": {"items": []}})
            self.assertEqual(request.url.params["search"], title)
            return httpx.Response(200, json={"results": []})

        self.assertEqual(self.run_preview(faculty["id"], lookup)["count"], {"not_found": 1})

    def test_proceedings_publication_year_can_differ_from_matched_event(self):
        work = crossref_work({
            "title": [TITLE], "type": "proceedings-article", "DOI": DOI,
            "author": [{"given": "Haisheng", "family": "Li"}], "issued": {"date-parts": [[2014, 1]]},
            "event": {"name": "Fifth International Conference on Graphic and Image Processing"},
            "container-title": ["Proceedings", "Fifth International Conference on Graphic and Image Processing (ICGIP 2013)"],
        })
        self.assertEqual((work.year, work.event_years, work.alternate_years), (2014, (2013,), ()))
        self.assertTrue(matches(f"Haisheng Li, {TITLE}, The 5th International Conference on Graphic and Image Processing, 2013",
                                work, {"lihaisheng"}))
        self.assertFalse(matches(f"Haisheng Li, {TITLE}, Other International Conference, 2013", work, {"lihaisheng"}))

    def test_one_character_title_difference_requires_corroborating_evidence(self):
        work = Work("Image Completion Based on Weighting Patch Match", ("Liping Liu", "Haisheng Li"), 2009,
                    "ICIG", "https://example.org/paper", f"doi:{DOI}", "crossref",
                    event_name="International Conference on Image and Graphics", pages="824-829")
        reference = ("Liping Liu, Haisheng Li, Image Completion Based on Weighting Path Match, "
                     "Fifth International Conference on Image and Graphics, 2009, 824–829")
        self.assertTrue(matches(reference, work, {"lihaisheng"}))
        for altered in (reference.replace("824–829", "830–834"),
                        reference.replace("Liping Liu", "Someone Else"),
                        reference.replace("Image and Graphics", "Optical Engineering")):
            with self.subTest(reference=altered):
                self.assertFalse(matches(altered, work, {"lihaisheng"}))
                self.assertTrue(matches(altered, work, {"lihaisheng"}, approximate=True))

    def test_software_journal_finds_bilingual_record_through_issue_and_author(self):
        faculty = self.create("faculty", {"姓名": "李海晟", "代表性成果":
            "Li Haisheng, Liang Youdong, Computer Aided Filament Winding for Elbows, Journal of Software Vol.13 No.4 2002/4"})

        def lookup(request):
            if request.url.host == "api.crossref.org":
                return httpx.Response(200, json={"message": {"items": []}})
            self.assertEqual(request.url.host, "www.jos.org.cn")
            if request.url.path == "/jos/article/issue/2002_13_4":
                return httpx.Response(200, html="""
                    <li class="article_line"><div class="article_title">
                    <a href="jos/article/abstract/20020406">用于弯管的计算机辅助纤维缠绕</a></div>李海晟，梁友栋</li>
                    <li class="article_line"><div class="article_title">
                    <a href="https://unrelated.example/jos/article/abstract/20020406">同页外站链接</a></div>李海晟</li>
                    """)
            self.assertEqual(request.url.path, "/jos/article/abstract/20020406")
            return httpx.Response(200, html="""
                <meta name="citation_title" content="Computer Aided Filament Winding for Elbows">
                <meta name="citation_authors" content="LI Hai-sheng and LIANG You-dong">
                <meta name="citation_journal_title" content="软件学报">
                <p id="cp-cont">李海晟, 梁友栋. 软件学报, 2002, 13(4):518-525.</p>
                """)

        with patch("scripts.collect_faculty_publications.checked_addresses"):
            result = self.run_preview(faculty["id"], lookup)
        self.assertEqual((result["count"], result["requests"]),
                         ({"ready": 1}, {"crossref": 1, "journal_index": 1, "publisher": 1}))

    def test_computer_applications_resolves_archive_issue_and_no_doi_record(self):
        faculty = self.create("faculty", {"姓名": "李海晟", "代表性成果":
            "范东云，李海晟，宣纸上的墨水扩散模拟，计算机应用，2013/11"})

        def lookup(request):
            if request.url.host == "api.crossref.org":
                return httpx.Response(200, json={"message": {"items": []}})
            self.assertEqual(request.url.host, "www.joca.cn")
            if request.url.path == "/CN/article/showOldVolumn.do":
                return httpx.Response(200, html="""
                    <table><tr><th>2013 Vol.33</th>
                    <td><a href="../volumn/volumn_1320.shtml">No.11</a></td></tr></table>
                    """)
            if request.url.path == "/CN/volumn/volumn_1320.shtml":
                return httpx.Response(200, html='<a href="/CN/Y2013/V33/I11/3220">宣纸上的墨水扩散模拟</a>')
            self.assertEqual(request.url.path, "/CN/Y2013/V33/I11/3220")
            return httpx.Response(200, html="""
                <meta name="citation_title" content="宣纸上的墨水扩散模拟">
                <meta name="citation_authors" content="范东云 李海晟">
                <meta name="citation_journal_title" content="计算机应用">
                <meta name="citation_publication_date" content="2013-11-01">
                """)

        with patch("scripts.collect_faculty_publications.checked_addresses"):
            result = self.run_preview(faculty["id"], lookup)
        self.assertEqual((result["count"], result["requests"]),
                         ({"ready": 1}, {"crossref": 1, "journal_index": 2, "publisher": 1}))
        self.assertIsNone(result["profiles"][0]["results"][0]["candidates"][0]["doi"])

    def test_bilingual_publisher_record_can_have_no_doi(self):
        results = publisher_works("""
            <meta name="citation_title" content="宣纸上的墨水扩散模拟">
            <meta name="citation_title" content="Simulation of ink diffusion on Xuan paper">
            <meta name="citation_authors" content="范东云 李海晟">
            <meta name="citation_authors" content="Dongyun Fan and Haisheng Li">
            <meta name="citation_journal_title" content="计算机应用">
            <p id="cp-cont">范东云, 李海晟. 宣纸上的墨水扩散模拟. 计算机应用, 2013, 33(11):3220-3223.</p>
            """, "https://example.org/paper")
        self.assertEqual((results[0].authors, results[0].year, results[0].doi), (("范东云", "李海晟"), 2013, None))
        self.assertEqual(results[1].authors, ("Dongyun Fan", "Haisheng Li"))


if __name__ == "__main__":
    unittest.main()
