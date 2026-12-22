import unittest

from bs4 import BeautifulSoup

from app.patent_text import patent_text, protect_text, suspect_fields
from scripts.patent_lookup import bibliography_text


class PatentTextTests(unittest.TestCase):
    def test_scripts_and_comparisons(self):
        text = "NO<Sub>2</Sub>、Fe&lt;sup&gt;3+&lt;/sup&gt;，x<sup>n</sup>，1 < 2"
        self.assertEqual(patent_text(text), "NO₂、Fe³⁺，x^(n)，1 < 2")
        node = BeautifulSoup("<p>CO<sub class='x'>2</sub>与VSe<sub>2</sub></p>", "html.parser").p
        self.assertEqual(bibliography_text(node), "CO₂与VSe₂")

    def test_review_without_guessing(self):
        for title in ("种养结合", "种子处理", "种植方法", "一种传感器"):
            self.assertFalse(suspect_fields({"专利名称": title}))
        for title in ("种增强海洋碳汇方法", "本发明公开了种装置", "#imgabs0#", "陈煜�"):
            self.assertTrue(suspect_fields({"专利名称": title}))

    def test_replay_and_clean_upgrade(self):
        damaged = {"专利名称": "一种Cu探针", "技术摘要": "SEQ？ID？NO：3"}
        protect_text({"专利名称": "一种Cu+探针", "技术摘要": "SEQ ID NO：3"}, damaged)
        self.assertFalse(damaged)
        old = {"专利名称": "一种NO₂探头", "技术摘要": "处理CO2", "发明人": "朱一平、李明"}
        for inventor in ("朱平、李明", "李明、朱一平", "朱�、李明"):
            new = {"专利名称": "一种NO探头", "技术摘要": "处理CO", "发明人": inventor, "法律状态": "授权"}
            protect_text(old, new)
            self.assertEqual(new, {"法律状态": "授权"})
        new = old.copy()
        protect_text({"专利名称": "种NO探头", "发明人": "朱平、李明"}, new)
        self.assertEqual(new, old)
        new = {"技术摘要": "#imgabs1#"}
        protect_text({}, new)
        self.assertFalse(new)
