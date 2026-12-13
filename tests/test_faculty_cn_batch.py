import csv
import hashlib
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app.db import Database
from app.main import RecordForm
from app.paper_faculty import change_relation
from app.store import save_record
from scripts.faculty_cn_batch import cached, fetch, plan

TITLE = "城市治理与社会发展"
CITE = f"王小明、李云. {TITLE}[J]. 探索与争鸣，2020年第3期:8-10."
URL = "https://www.tsyzm.cn/CN/Y2020/V1/I3"
BODY = f"""<meta charset="utf-8"><div class="article-l"><div class="j-title-1">
<a href="{URL}/8">{TITLE}</a></div><div class="j-author">王小明、李云</div></div>""".encode()


def read(folder, name):
    with (folder / (name + ".csv")).open(encoding="utf-8-sig", newline="") as stream:
        return list(csv.DictReader(stream))


class Batch(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = self.root / "trial.sqlite3"
        self.cache = self.root / "cache"
        self.db = Database(self.path)
        self.addCleanup(self.db.engine.dispose)
        self.db.initialize()
        self.enterContext(patch("socket.getaddrinfo", side_effect=AssertionError("unexpected DNS")))
        self.enterContext(patch("httpx.Client.send", side_effect=AssertionError("unexpected network")))

    def faculty(self, name, text):
        return save_record(self.db, "faculty", None, RecordForm(values={"姓名": name, "代表性成果": text}))

    def test_issue_batch_and_cached_recheck(self):
        self.faculty("王小明", CITE + "\n" + CITE.replace(TITLE, "现代城市的发展与变革").replace("8-10", "11-12"))
        self.faculty("李云", CITE)
        before = hashlib.sha256(self.path.read_bytes()).digest()
        out = self.root / "first"
        self.assertEqual(plan(self.path, out, self.cache)["官网请求计划"], 1)
        self.assertEqual(read(out, "官网任务")[0]["涉及题名数"], "2")
        self.assertFalse(self.cache.exists())
        with patch("scripts.faculty_cn_batch.checked_addresses"), patch(
                "scripts.faculty_cn_batch.Discovery.fetch", return_value=BODY) as mock:
            self.assertEqual(fetch(out / "官网任务.csv", self.cache, 1), [(URL, "已缓存")])
            self.assertEqual(fetch(out / "官网任务.csv", self.cache, 1), [])
            mock.assert_called_once()
        out = self.root / "second"
        summary = plan(self.path, out, self.cache)
        self.assertEqual((summary["官网候选"], summary["知网备查"], summary["官网请求计划"]), (1, 1, 0))
        self.assertEqual(sum(x["关联判断"] == "双侧署名待确认" for x in read(out, "引文明细")), 2)
        self.assertEqual(before, hashlib.sha256(self.path.read_bytes()).digest())

    def test_exclusion_and_missing_signature(self):
        person = self.faculty("王小明", CITE)
        self.faculty("李云", f"《{TITLE}》，《探索与争鸣》2020年第3期")
        paper = save_record(self.db, "papers", None, RecordForm(values={
            "论文标题": TITLE, "作者": "王小明、李云", "发表年份": "2020", "发表期刊/会议": "探索与争鸣"}))
        change_relation(self.db, "faculty", person["id"], "papers", paper["id"], include=False,
                        source_created_at=person["created_at"], target_created_at=paper["created_at"])
        out = self.root / "plan"
        self.assertEqual(plan(self.path, out, self.cache)["官网请求计划"], 0)
        self.assertEqual({r["关联判断"] for r in read(out, "引文明细")}, {"人工排除", "待核署名"})

    def test_conflicts_and_unparsed_are_visible(self):
        self.faculty("王小明", "\n".join([CITE, CITE.replace("8-10", "18-20"), "课题：城市研究",
                                      CITE.replace("探索与争鸣", "另一份刊物")]))
        out = self.root / "plan"
        summary = plan(self.path, out, self.cache)
        self.assertEqual(summary["状态"]["页码或标识冲突"], 2)
        self.assertEqual((summary["引文"], summary["知网备查"], summary["官网请求计划"]), (4, 1, 0))
        with self.assertRaises(FileExistsError):
            plan(self.path, out, self.cache)

    def test_reject_untrusted_task_url(self):
        self.faculty("王小明", CITE)
        out = self.root / "plan"
        plan(self.path, out, self.cache)
        tasks = out / "官网任务.csv"
        tasks.write_bytes(tasks.read_bytes().replace(URL.encode(), b"https://example.org/"))
        with self.assertRaises(ValueError):
            fetch(tasks, self.cache, 1)

    def test_geography_detail(self):
        self.faculty("王小明", f"王小明.{TITLE}[J].地理学报,2012,67(06):733-744.")
        self.cache.mkdir()
        url = "https://www.geog.com.cn/CN/Y2012/V67/I6/733"
        meta = {"journal_title": "地理学报", "title": TITLE, "author": "王小明", "date": "2012-06-01"}
        cached(self.cache, url).write_text('<meta charset="utf-8">' + ''.join(
            f'<meta name="citation_{k}" content="{v}">' for k, v in meta.items()), encoding="utf-8")
        self.assertEqual(plan(self.path, self.root / "plan", self.cache)["官网候选"], 1)

    def test_wrong_volume_and_doi_only(self):
        self.faculty("王小明", f"王小明.{TITLE}[J].地理学报,2012,70(06):733-744.\n"
                     "无期号 DOI:10.1234/ABC\n另一条 DOI:10.1234/abc")
        out = self.root / "plan"
        summary = plan(self.path, out, self.cache)
        self.assertEqual(summary["状态"]["卷年冲突"], 1)
        self.assertEqual(summary["官网请求计划"], 0)
        self.assertEqual(read(out, "DOI待核")[0]["引文数"], "2")

    def test_csv_scope_and_identity(self):
        fid = self.faculty("王小明", CITE)["id"]
        source = self.root / "full.csv"
        with source.open("w", encoding="utf-8-sig", newline="") as stream:
            writer = csv.writer(stream)
            writer.writerow(["序号", "教师档案", "教师", "引文", "状态"])
            writer.writerow([1, fid, "李云", CITE, "no_candidate"])
            writer.writerow([2, fid, "王小明", CITE, "new"])
        summary = plan(self.path, self.root / "plan", self.cache, source)
        self.assertEqual(summary["状态"], {"档案姓名不一致": 1})
        self.assertEqual(summary["官网请求计划"], 0)

    def test_wrong_page_not_cached_and_next_issue_attempted(self):
        self.faculty("王小明", CITE + "\n" + CITE.replace("第3期", "第4期"))
        out = self.root / "plan"
        plan(self.path, out, self.cache)
        with patch("scripts.faculty_cn_batch.checked_addresses"), patch(
                "scripts.faculty_cn_batch.Discovery.fetch", return_value=b"<html>login</html>") as mock:
            log = fetch(out / "官网任务.csv", self.cache, 2)
        self.assertEqual(mock.call_count, 2)
        self.assertIn("未识别", log[0][1])
        self.assertEqual(list(self.cache.iterdir()), [])
