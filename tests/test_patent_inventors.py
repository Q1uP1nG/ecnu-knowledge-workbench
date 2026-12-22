import unittest
from types import SimpleNamespace

from app.importer import merge_rows
from app.patent_inventors import analyze_inventors, clean_inventors
from app.patent_text import protect_text


class PatentInventorTests(unittest.TestCase):
    raw = ("Yuchi Cheng、程宇驰、Haoyang Li、李昊阳、Wei Tian、田巍、Yan Yan、严岩、"
           "Sanjun Zhang、张三军、Jianhua Xu、徐建华")
    expected = "程宇驰、李昊阳、田巍、严岩、张三军、徐建华"

    def test_replay(self):
        self.assertEqual(analyze_inventors(self.raw), (self.expected, False))
        self.assertEqual(clean_inventors(self.expected), self.expected)
        incoming = {"发明人": self.expected}
        protect_text({"发明人": self.raw}, incoming)
        self.assertEqual(incoming, {"发明人": self.expected})

    def test_formats(self):
        for raw in ("Guoyue Shi、施国跃、Xinguang Zhou、周信光",
                    "施国跃；SHI, Guo-Yue；周信光；Zhou Xin Guang",
                    "施国跃、周信光、Guoyue Shi、Xinguang Zhou"):
            self.assertEqual(clean_inventors(raw), "施国跃、周信光")
        self.assertEqual(clean_inventors(self.raw + "、Alex Smith"), self.expected + "、Alex Smith")

    def test_foreign_and_ambiguous(self):
        for text in ("张永华、斯蒂芬·A·坎贝尔", "S·斯特雷夫、L·加雷尔、吴鹏", "吴鹏、Alex Smith",
                     "张三、S Zhang、李四、S Li", "Yuchi Cheng、Wei Tian"):
            self.assertEqual(analyze_inventors(text), (text, False))
        for text in ("Wei Tian、田巍", "Li Ming、李明、李铭、Tian Wei、田巍"):
            self.assertEqual(analyze_inventors(text), (text, True))

    def test_import_before_conflict_detection(self):
        rows = [SimpleNamespace(kind="patents", row=i, values={"发明人": value}, details={}, replace_details=set())
                for i, value in enumerate((self.raw, self.expected))]
        self.assertEqual(merge_rows(rows, {}, [], [])["发明人"], self.expected)
