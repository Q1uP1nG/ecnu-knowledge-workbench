import json
from unittest import TestCase
from unittest.mock import patch

import httpx

from app.faculty_keyword_model import KeywordModel, public_research_source, serialize_keyword_terms


class FacultyKeywordModelTest(TestCase):
    def test_transient_response_and_timeout_each_retry_once(self):
        for first in (429, 502, httpx.ReadTimeout("timeout")):
            with self.subTest(first=first):
                calls = []

                def respond(request):
                    calls.append(request)
                    if len(calls) == 1:
                        if isinstance(first, Exception):
                            raise first
                        return httpx.Response(first)
                    content = json.dumps({"topics": [{"term": "海洋生态学", "evidence": "海洋生态学"}]})
                    return httpx.Response(200, json={"choices": [
                        {"finish_reason": "stop", "message": {"content": content}}
                    ]})

                with httpx.Client(transport=httpx.MockTransport(respond)) as client, \
                        patch("app.faculty_keyword_model.time.sleep") as sleep:
                    self.assertEqual(KeywordModel(client, "test").extract("海洋生态学"), "海洋生态学")
                    sleep.assert_called_once_with(1)
                self.assertEqual(len(calls), 2)

    def test_name_redaction_preserves_terms_and_removes_identifiers(self):
        for name, topic in (("海洋", "海洋生态学"), ("健康", "健康传播"), ("光明", "光明科学研究")):
            with self.subTest(name=name):
                values = {"姓名": name, "联系邮箱": "faculty@example.org",
                          "研究方向详述": f"我叫{name}，我是{name}。由{name}教授指导，{topic}。\n电话：13812345678\n"
                                        "邮件 faculty@example.org，网页 https://faculty.ecnu.edu.cn/a"}
                result = public_research_source(values, "https://faculty.ecnu.edu.cn/profile")
                self.assertIn(topic, result)
                for item in (f"我叫{name}", f"我是{name}", f"{name}教授", "faculty@example.org", "13812345678", "https://"):
                    self.assertNotIn(item, result)

    def test_serialization_preserves_terms_without_adding_parentheses(self):
        terms = ["水资源,水生态保护", "Coastal  Ecology", "coastal ecology", "神经影像（脑电、磁共振）"]
        self.assertEqual(serialize_keyword_terms(terms), "水资源,水生态保护,Coastal  Ecology,神经影像（脑电、磁共振）")

    def test_works_limit_and_minimum_grounded_terms(self):
        works = [{"title": f"论文{i}", "keywords": "海岸生态,生态修复"} for i in range(20)]

        def respond(request):
            data = json.loads(request.content)
            items = json.loads(data["messages"][1]["content"])["关联成果"]
            self.assertEqual(len(items), 18)
            self.assertEqual(items[-1]["标题"], "论文17")
            topics = [{"term": term, "evidence": term} for term in ("海岸生态", "生态修复", "论文19")]
            content = json.dumps({"topics": topics})
            return httpx.Response(200, json={"choices": [
                {"finish_reason": "stop", "message": {"content": content}}
            ]})

        with httpx.Client(transport=httpx.MockTransport(respond)) as client:
            self.assertIsNone(KeywordModel(client, "test").extract_works(works))
