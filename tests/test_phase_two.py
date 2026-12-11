import hashlib
import json
import time
import unittest
from io import BytesIO
from itertools import chain, repeat
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from unittest.mock import patch
from urllib.parse import unquote
from zipfile import ZipFile

import anyio
from fastapi.testclient import TestClient
from openpyxl import load_workbook
from starlette.requests import ClientDisconnect

from app.attachments import store_content
from app.collectors import COLLECTORS
from app.collectors.base import clean
from app.collectors.faculty import profile_key, research_keywords
from app.collectors.openalex import OpenAlexCollector
from app.db import Database, attachments
from app.importer import parse_workbook
from app.main import create_app
from app.runner import RunManager
from app.store import Entry, Unit, sync_units, units, upsert_entry

PAPERS = "ecnu_openalex_papers"
PARK = "ecnu_science_park"


class PhaseTwo(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "test.sqlite3"
        self.app = create_app(self.path)
        self.client = TestClient(self.app)
        self.client.__enter__()
        self.addCleanup(self.client.__exit__, None, None, None)
        self.db = self.app.state.db

    def api(self, method, path, **kwargs):
        return self.client.request(method, "/api/" + path, **kwargs)

    def test_web_writes_reject_cross_origin_and_zero_update_ids(self):
        body = {"values": {"项目名称": "API 核查"}}
        with self.subTest("cross origin"):
            self.assertEqual(self.api("POST", "records/projects", json=body,
                                      headers={"Origin": "https://external.invalid"}).status_code, 403)
            self.assertEqual(self.api("POST", "records/projects", json=body,
                                      headers={"Sec-Fetch-Site": "cross-site"}).status_code, 403)
        self.assertEqual(self.api("PATCH", "records/projects/0", json=body).status_code, 404)
        self.assertEqual(self.api("PATCH", "units/0", json={"name": "测试学院", "type": "学院"}).status_code, 404)
        self.assertEqual(self.api("GET", "records/projects").json()["total"], 0)
        self.assertEqual(self.api("GET", "units").json(), [])
        self.assertEqual(self.api("POST", "records/projects", json=body,
                                  headers={"Origin": "http://testserver"}).status_code, 201)

    def test_internal_lookup_error_remains_a_server_error(self):
        with patch("app.main.list_records", side_effect=KeyError("fixture")):
            client = TestClient(self.app, raise_server_exceptions=False)
            self.assertEqual(client.get("/api/records/projects").status_code, 500)
        self.assertEqual(self.api("GET", "records/unknown").status_code, 404)

    def test_full_jsonl_export_includes_multiple_libraries(self):
        cases = (("services", "标题", "服务"), ("projects", "项目名称", "项目"))
        for kind, key, title in cases:
            self.assertEqual(self.api("POST", f"records/{kind}", json={"values": {key: title}}).status_code, 201)
        response = self.api("GET", "export/jsonl/all")
        self.assertEqual(response.status_code, 200)
        rows = [json.loads(line)["字段"] for line in response.text.splitlines()]
        self.assertEqual([next(value for value in (row.get("标题"), row.get("项目名称")) if value)
                          for row in rows], ["服务", "项目"])

    def test_policy_application_status_changes_daily_across_reads_and_exports(self):
        policies = {
            "批次": {"申报开始时间": "2026-12-10", "申报截止时间": "2026-12-12", "政策有效性": "有效"},
            "仅截止日": {"申报截止时间": "2026-12-12"},
            "全年": {"申报截止时间": "长期"},
            "缺失": {},
            "日期冲突": {"申报开始时间": "2026-12-13", "申报截止时间": "2026-12-12"},
        }
        for title, dates in policies.items():
            response = self.api("POST", "records/policies", json={"values": {"政策名称": title, **dates}})
            self.assertEqual(response.status_code, 201, response.text)
            if title == "批次":
                record = response.json()

        for date, current, legacy in (("2026-12-09", "未开始", "未截止"), ("2026-12-10", "申报中", "未截止"),
                                      ("2026-12-12", "申报中", "未截止"), ("2026-12-13", "已截止", "已截止")):
            with self.subTest(date=date), patch("app.store.local_date", return_value=date):
                expected = {"批次": current, "仅截止日": legacy, "全年": "长期受理", "缺失": "待确认", "日期冲突": "待确认"}
                rows = self.api("GET", "records/policies").json()["items"]
                self.assertEqual({row["values"]["政策名称"]: row["values"]["申报状态"] for row in rows}, expected)
                detail = self.api("GET", f"records/policies/{record['id']}").json()
                self.assertEqual(detail["values"]["申报状态"], current)
                self.assertEqual(detail["values"]["政策有效性"], "有效")
                self.assertEqual(detail["updated_at"], record["updated_at"])

        with patch("app.store.local_date", return_value="2026-12-13"), patch("app.main.local_date", return_value="2026-12-13"):
            xlsx = self.api("GET", "export/xlsx?kind=policies")
            bundle = self.api("GET", "export/bundle?scope=policies")
            with ZipFile(BytesIO(bundle.content)) as archive:
                filename, = (name for name in archive.namelist() if name.endswith(".xlsx"))
                paired_xlsx = archive.read(filename)
            for payload in (xlsx.content, paired_xlsx):
                with BytesIO(payload) as stream:
                    workbook = load_workbook(stream, read_only=True)
                    try:
                        fields, *rows = workbook["扶持政策知识库"].values
                        self.assertEqual({row[0]: row[fields.index("申报状态")] for row in rows}, expected)
                    finally:
                        workbook.close()
            jsonl = self.api("GET", "export/jsonl/policies")
            self.assertEqual({row["政策名称"]: row["申报状态"] for row in map(json.loads, jsonl.text.splitlines())}, expected)

        errors = []
        rows = list(parse_workbook(xlsx.content, errors))
        self.assertEqual(errors, [])
        self.assertTrue(all("申报状态" not in row.values for row in rows))
        self.assertEqual(rows[0].values["申报开始时间"], "2026-12-10")

    def test_policy_bundle_keeps_one_application_date_across_midnight(self):
        for title in ("甲政策", "乙政策"):
            response = self.api("POST", "records/policies", json={"values": {
                "政策名称": title, "申报截止时间": "2026-12-12", "政策摘要": "说明" * 17000,
            }})
            self.assertEqual(response.status_code, 201, response.text)
        clock = chain(("2026-12-12",), repeat("2026-12-13"))
        with patch("app.store.local_date", side_effect=clock), patch("app.main.local_date", return_value="2026-12-12"):
            response = self.api("GET", "export/bundle?scope=policies")
        self.assertIn("20261212.zip", response.headers["Content-Disposition"])
        with ZipFile(BytesIO(response.content)) as archive:
            workbook_name, = (name for name in archive.namelist() if name.endswith(".xlsx"))
            workbook = load_workbook(BytesIO(archive.read(workbook_name)), read_only=True)
            try:
                fields, *rows = workbook["扶持政策知识库"].values
                self.assertEqual([row[fields.index("申报状态")] for row in rows], ["未截止", "未截止"])
            finally:
                workbook.close()
            rows = map(json.loads, archive.read("完整记录.jsonl").decode().splitlines())
            self.assertEqual([row["申报状态"] for row in rows], ["未截止", "未截止"])

    def test_attachments_bundle_and_long_field(self):
        source = self.api("POST", "records/policies", json={"values": {"政策名称": "测试政策", "政策摘要": "🀄文本" * 11000}})
        row = source.json()
        path = f"records/policies/{row['id']}"
        pdf = b"%PDF-1.4\n%%EOF\n"
        files = {"file": ("../../资料.pdf", pdf, "application/pdf")}
        upload = self.api("POST", f"{path}/attachments", files=files, data={"expected_updated_at": row["updated_at"]})
        self.assertEqual(upload.status_code, 201, upload.text)
        file, = upload.json()["attachment_list"]
        self.assertEqual(file["filename"], "资料.pdf")
        self.assertEqual(self.api("GET", f'attachments/{file["id"]}').content, pdf)
        self.assertEqual(upload.json()["record"]["values"]["政策附件"], "资料.pdf")
        self.assertEqual(self.api("POST", f"{path}/attachments", files=files,
                                  data={"expected_updated_at": row["updated_at"]}).status_code, 409)
        self.assertEqual(self.api("GET", "export/xlsx?strict=true").status_code, 422)
        rejected_bundle = self.api("POST", "export/bundle/prepare?scope=policies&strict=true")
        self.assertEqual(rejected_bundle.status_code, 422)
        xlsx = self.api("GET", "export/xlsx")
        self.assertEqual(xlsx.headers["X-Truncated-Records"], "1")
        workbook = load_workbook(BytesIO(xlsx.content))
        self.assertEqual(workbook.sheetnames, ["园区服务知识库", "扶持政策知识库", "企业信息库", "科研成果库"])
        self.assertIn("超长内容已截断", workbook["扶持政策知识库"]["E2"].value)
        rejected = self.api("GET", "export/bundle?review=approved")
        with ZipFile(BytesIO(rejected.content)) as archive:
            self.assertFalse(json.loads(archive.read("manifest.json"))["原件"])
        self.assertEqual(self.api("POST", "records/policies/batch-review",
                                 json={"target": "approved", "filtered": True, "q": "测试政策"}).json()["updated"], 1)
        bundle = self.api("GET", "export/bundle?review=approved")
        with ZipFile(BytesIO(bundle.content)) as archive:
            self.assertIsNone(archive.testzip())
            manifest = json.loads(archive.read("manifest.json"))
            item, = manifest["原件"]
            self.assertTrue(archive.read("manifest.csv").startswith(b"\xef\xbb\xbf"))
            self.assertEqual(hashlib.sha256(archive.read(item["包内"])).hexdigest(), item["sha256"])
            self.assertEqual(archive.read(item["包内"]), pdf)
            self.assertIn("🀄文本" * 11000, archive.read("完整记录.jsonl").decode())
        self.assertEqual(self.api("DELETE", path).status_code, 204)
        self.assertEqual(self.api("GET", f'attachments/{file["id"]}').status_code, 404)

    def test_policy_bundle_links_each_same_title_record_to_its_own_files(self):
        identifiers = []
        with self.db.write() as conn:
            for index in (1, 2):
                url = f"https://kjy.ecnu.edu.cn/policy/{index}.htm"
                entry = Entry("policies", url, {"政策名称": "同名政策", "政策摘要": f"第{index}版"},
                              url)
                _, identifier = upsert_entry(conn, "shanghai_policies", entry, return_id=True)
                identifiers.append(identifier)
            conn.execute(attachments.insert().values(
                kind="policies", record_id=identifiers[-1], identity="missing", role="policy_attachment",
                filename="未下载的申请表.docx", source_url="https://kjy.ecnu.edu.cn/form.docx",
                fetch_status="failed", error_message="暂时无法下载"))
        for index, identifier in enumerate(identifiers, 1):
            filename = f"申报资料 #1{'中文名称' * 20}.pdf"
            response = self.api("POST", f"records/policies/{identifier}/attachments", files={
                "file": (filename, f"%PDF-1.4\n%版{index}\n%%EOF\n".encode(), "application/pdf")})
            self.assertEqual(response.status_code, 201, response.text)
        self.api("POST", "records/companies", json={"values": {"企业名称": "其他库"}})
        bundle = self.api("GET", "export/bundle?scope=policies")
        self.assertEqual(bundle.status_code, 200, bundle.text[:300])
        with ZipFile(BytesIO(bundle.content)) as archive:
            manifest = json.loads(archive.read("manifest.json"))
            self.assertEqual(manifest["范围"], "policies")
            workbook_name, = (name for name in archive.namelist() if name.endswith(".xlsx"))
            workbook = load_workbook(BytesIO(archive.read(workbook_name)))
            self.assertEqual(workbook.sheetnames, ["扶持政策知识库", "政策原件与附件"])
            policies, index = workbook.worksheets
            self.assertEqual(policies.max_row, 3)
            for version, row in enumerate(list(policies.iter_rows(min_row=2)), 1):
                number, link = row[-2:]
                self.assertEqual(row[4].value, f"第{version}版")
                target = int(link.hyperlink.location.split("!A")[1])
                self.assertEqual(index.cell(target, 1).value, number.value)
                matches = [item for item in manifest["原件"] if item["编号"] == number.value]
                file, = [item for item in matches if item["包内"]]
                self.assertIn(f"/{number.value}/", file["包内"])
                self.assertEqual(file["文件名"], filename)
                self.assertLess(len(file["包内"].encode("utf-8")), 260)
                self.assertTrue(file["包内"].endswith(".pdf"))
                self.assertIn(f"%版{version}".encode(), archive.read(file["包内"]))
                links = [row[5].hyperlink for row in index.iter_rows(min_row=2) if row[0].value == number.value]
                self.assertEqual([unquote(link.target) for link in links if link], [file["包内"]])
            missing, = [row for row in index.iter_rows() if row[2].value == "未下载的申请表.docx"]
            self.assertEqual(missing[4].value, "未取得")
            self.assertIsNone(missing[5].hyperlink)
            self.assertEqual(missing[6].hyperlink.target, "https://kjy.ecnu.edu.cn/form.docx")

    def test_policy_bundle_shares_identical_files_within_each_record_and_keeps_sources(self):
        contents = b"%PDF-1.4\n%%EOF\n"
        other = b"%PDF-1.4\n%Other version\n%%EOF\n"
        files = [(0, "guide-a.pdf", contents), (0, "guide-b.pdf", contents),
                 (0, "guide-c.pdf", other), (1, "guide-b.pdf", contents)]
        with self.db.write() as conn:
            ids = []
            for i in (1, 2):
                url = f"https://kjy.ecnu.edu.cn/policies/{i}.htm"
                _, ident = upsert_entry(conn, "shanghai_policies", Entry("policies", url, {"政策名称": f"申报通知{i}"}, url),
                                        return_id=True)
                ids.append(ident)
            for index, name, data in files:
                url = f"https://kjy.ecnu.edu.cn/{name}"
                conn.execute(attachments.insert().values(
                    kind="policies", record_id=ids[index], identity=f"policy_attachment:{url}", role="policy_attachment",
                    filename="申报指南.pdf", source_url=url, fetch_status="downloaded",
                    **store_content(self.db, [data], "application/pdf")))

        response = self.api("GET", "export/bundle?scope=policies")
        self.assertEqual(response.status_code, 200)
        with ZipFile(BytesIO(response.content)) as bundle:
            manifest = json.loads(bundle.read("manifest.json"))
            first, second, distinct, other_record = manifest["原件"]
            self.assertNotEqual(first["来源"], second["来源"])
            self.assertEqual(first["包内"], second["包内"])
            self.assertNotEqual(first["包内"], distinct["包内"])
            self.assertNotEqual(first["包内"], other_record["包内"])
            self.assertEqual(manifest["包内归档文件数"], 3)
            self.assertEqual(len([path for path in bundle.namelist() if path.startswith("attachments/")]), 3)
            name, = (name for name in bundle.namelist() if name.endswith(".xlsx"))
            index = load_workbook(BytesIO(bundle.read(name)))["政策原件与附件"]
            self.assertEqual(unquote(index["F2"].hyperlink.target), unquote(index["F3"].hyperlink.target))
            self.assertNotEqual(index["G2"].hyperlink.target, index["G3"].hyperlink.target)

    def test_bundle_releases_zip_when_download_disconnects(self):
        endpoint = next(route.endpoint for route in self.app.routes if route.path == "/api/export/bundle")

        async def disconnect(response, spec_version):
            started = anyio.Event()

            async def receive():
                await started.wait()
                return {"type": "http.disconnect"}

            async def send(message):
                if message["type"] == "http.response.body" and message["body"]:
                    started.set()
                    if spec_version == "2.4":
                        raise BrokenPipeError("client disconnected")
                    await anyio.sleep_forever()

            scope = {"type": "http", "asgi": {"spec_version": spec_version}}
            with anyio.fail_after(3):
                if spec_version == "2.4":
                    with self.assertRaises(ClientDisconnect):
                        await response(scope, receive, send)
                else:
                    await response(scope, receive, send)
            self.assertTrue(started.is_set())

        for spec_version in ("2.0", "2.4"):
            with self.subTest(spec_version=spec_version):
                path = self.path.with_name(f"bundle-{spec_version}.zip")
                path.write_bytes(b"x" * (2 * 1024 * 1024))
                with patch("app.main.bundle_file", return_value=(path, 0)):
                    response = endpoint(scope="policies")
                try:
                    anyio.run(disconnect, response, spec_version)
                    self.assertFalse(path.exists())
                finally:
                    anyio.run(response.body_iterator.aclose)

    def test_policy_bundle_excludes_images_and_ocr_from_files_and_indexes(self):
        url = "https://kjy.ecnu.edu.cn/policy.htm"
        samples = (
            ("page_html", "原文.html", "text/html", b"<p>policy text</p>"),
            ("policy_attachment", "申请表.pdf", "application/pdf", b"%PDF-1.4\n%%EOF\n"),
            ("page_image", "正文图片.png", "image/png", b"\x89PNG\r\n\x1a\n"),
            ("policy_ocr", "OCR核对稿.html", "text/html", b"<p>ocr text</p>"),
            ("manual_upload", "手动上传图片.png", "image/png", b"\x89PNG\r\n\x1a\n"),
        )
        with self.db.write() as conn:
            _, identifier = upsert_entry(
                conn, "shanghai_policies", Entry("policies", url, {"政策名称": "含图片的政策"}, url), return_id=True)
            for index, (role, filename, mime, data) in enumerate(samples):
                stored = store_content(self.db, [data], mime, html=mime == "text/html")
                conn.execute(attachments.insert().values(kind="policies", record_id=identifier, identity=str(index),
                    role=role, filename=filename, source_url=url, fetch_status="downloaded", **stored))
        for scope in ("policies", "all"):
            with self.subTest(scope=scope):
                response = self.api("GET", f"export/bundle?scope={scope}")
                self.assertEqual(response.status_code, 200)
                with ZipFile(BytesIO(response.content)) as archive:
                    manifest = json.loads(archive.read("manifest.json"))["原件"]
                    self.assertEqual([item["种类"] for item in manifest], ["page_html", "policy_attachment"])
                    self.assertEqual([archive.read(item["包内"]) for item in manifest], [row[3] for row in samples[:2]])
                    self.assertEqual({name for name in archive.namelist() if name.startswith("attachments/")},
                                     {item["包内"] for item in manifest})
                    self.assertNotIn("核对稿", archive.read("manifest.csv").decode("utf-8-sig"))
                    name, = (name for name in archive.namelist() if name.endswith(".xlsx"))
                    index = load_workbook(BytesIO(archive.read(name)))["政策原件与附件"]
                    self.assertEqual([row[2].value for row in index.iter_rows(min_row=2)], ["原文.html", "申请表.pdf"])
        saved = self.api("GET", f"records/policies/{identifier}/attachments").json()
        self.assertEqual(len(saved), len(samples))

    def test_bundle_labels_reprint_and_keeps_missing_attachment_reason(self):
        url = "https://shpolicy.ssme.sh.gov.cn/knowledge/#/home?code=copy"
        with self.db.write() as conn:
            _, identifier = upsert_entry(conn, "shanghai_policies", Entry("policies", url,
                {"政策名称": "政策转载", "状态": "服务云转载，原文待核对", "来源": "企业服务云转载"}, url), return_id=True)
            stored = store_content(self.db, [b"<p>Reprint</p>"], "text/html", html=True)
            conn.execute(attachments.insert().values(kind="policies", record_id=identifier, identity="old-copy",
                role="page_html", filename="旧版.html", source_url=url, fetch_status="downloaded", **stored))
            conn.execute(attachments.insert().values(kind="policies", record_id=identifier, identity="copy",
                role="policy_reprint", filename="转载.html", source_url=url, fetch_status="downloaded", **stored))
            conn.execute(attachments.insert().values(kind="policies", record_id=identifier, identity="missing",
                role="policy_attachment", filename="旧附件.pdf", source_url="https://example.com/form.pdf", fetch_status="failed",
                error_message="附件链接已失效（HTTP 404）"))
        response = self.api("GET", "export/bundle?scope=policies")
        self.assertEqual(response.status_code, 200)
        with ZipFile(BytesIO(response.content)) as archive:
            copy, missing = json.loads(archive.read("manifest.json"))["原件"]
            self.assertEqual(copy["种类"], "policy_reprint")
            self.assertEqual(archive.read(copy["包内"]), b"<p>Reprint</p>")
            self.assertEqual((missing["状态"], missing["包内"], missing["原因"]), ("failed", "", "附件链接已失效（HTTP 404）"))
            name, = (name for name in archive.namelist() if name.endswith(".xlsx"))
            self.assertEqual(load_workbook(BytesIO(archive.read(name)))["政策原件与附件"]["D2"].value, "服务云转载")

    def test_bundle_keeps_legacy_reprint_until_replacement_file_exists(self):
        examples = {
            "policy_reprint": "https://shpolicy.ssme.sh.gov.cn/knowledge/#/home?code=legacy",
            "contest_reprint": "https://www.dipa.cn/tzgg/notice.htm",
        }
        legacy = b"<p>Archived reprint</p>"
        with self.db.write() as conn:
            for role, url in examples.items():
                _, identifier = upsert_entry(conn, "shanghai_policies", Entry(
                    "policies", url, {"政策名称": f"旧版政策转载 {role}"}, url), return_id=True)
                conn.execute(attachments.insert().values(kind="policies", record_id=identifier, identity="old-copy",
                    role="page_html", filename="旧版.html", source_url=url, fetch_status="downloaded",
                    **store_content(self.db, [legacy], "text/html", html=True)))
                conn.execute(attachments.insert().values(kind="policies", record_id=identifier, identity="copy",
                    role=role, filename="新版.html", source_url=url, fetch_status="link_only"))
        for status, relative_path in (("link_only", None), ("downloaded", "missing.html")):
            with self.subTest(status=status):
                with self.db.write() as conn:
                    conn.execute(attachments.update().where(attachments.c.identity == "copy").values(
                        fetch_status=status, relative_path=relative_path))
                response = self.api("GET", "export/bundle?scope=policies")
                self.assertEqual(response.status_code, 200)
                with ZipFile(BytesIO(response.content)) as archive:
                    packaged = [row for row in json.loads(archive.read("manifest.json"))["原件"] if row["包内"]]
                    self.assertEqual({row["种类"]: row["来源"] for row in packaged}, examples)
                    self.assertEqual([archive.read(row["包内"]) for row in packaged], [legacy, legacy])

    def test_prepared_zip_can_be_downloaded_once_without_generating_it_again(self):
        path = self.path.with_name("prepared.zip")
        payload = b"PK\x03\x04 test archive payload"
        path.write_bytes(payload)
        with patch("app.main.bundle_file", return_value=(path, 2)) as generate:
            response = self.api("POST", "export/bundle/prepare?scope=policies")
            self.assertEqual(response.status_code, 200)
            prepared = response.json()
            self.assertEqual(prepared["truncated"], 2)
            self.assertTrue(path.is_file())
            downloaded = self.client.get(prepared["download_url"])
            self.assertEqual(downloaded.status_code, 200)
            self.assertEqual(downloaded.content, payload)
            self.assertEqual(downloaded.headers["X-Truncated-Records"], "2")
            self.assertEqual(downloaded.headers["Cache-Control"], "no-store")
            self.assertFalse(path.exists())
            self.assertEqual(self.client.get(prepared["download_url"]).status_code, 404)
            generate.assert_called_once_with(self.db, None, False, scope="policies", as_of=unittest.mock.ANY)

    def test_paper_associations_and_deleted_source_keys(self):
        sync_units(self.db, [Unit("a", "甲院", "学院"), Unit("b", "乙院", "学院")])
        a, b = [row["id"] for row in units(self.db)]
        first = Entry("papers", "openalex:W1", {"论文标题": "论文"}, "https://openalex.org/W1", org_ids=(a,),
                      aliases=("openalex:W1", "doi:10.1000/phase-two"))
        with self.db.write() as conn:
            _, paper_id = upsert_entry(conn, PAPERS, first, return_id=True)
        path = f"records/papers/{paper_id}"
        self.assertEqual(self.api("GET", path).json()["org_unit_ids"], [a])
        self.assertEqual(self.api("PATCH", path, json={"org_unit_ids": [b]}).json()["org_unit_ids"], [b])
        self.assertEqual(self.api("GET", f"records/papers?unit_id={a}").json()["total"], 0)
        first.values["技术摘要"] = "更新"
        with self.db.write() as conn:
            self.assertEqual(upsert_entry(conn, PAPERS, first), "updated")
        self.assertEqual(self.api("GET", path).json()["org_unit_ids"], [b])
        self.assertEqual(self.api("PATCH", path, json={"org_unit_ids": []}).json()["org_unit_ids"], [])
        self.assertEqual(self.api("GET", f"records/papers?unit_id={b}").json()["total"], 0)
        self.assertEqual(self.api("DELETE", path).status_code, 204)
        with self.db.write() as conn:
            self.assertEqual(upsert_entry(conn, PAPERS, first), "skipped")

    def test_cancel_releases_source_lock(self):
        entered, resume = Event(), Event()

        class Collector:
            def __init__(self, context):
                self.ctx = context
            def __enter__(self):
                return self
            def __exit__(self, *_):
                pass
            def collect(self):
                self.ctx.checkpoint("position", {"offset": 3})
                entered.set()
                resume.wait(5)
                self.ctx.heartbeat()

        with patch.dict(COLLECTORS, {PARK: Collector}):
            run_id = self.api("POST", f"sources/{PARK}/run", json={}).json()["id"]
            try:
                self.assertTrue(entered.wait(3))
                self.assertEqual(self.api("POST", f"runs/{run_id}/cancel").status_code, 202)
                self.assertEqual(self.api("POST", f"sources/{PARK}/run", json={}).status_code, 409)
            finally:
                resume.set()
            for _ in range(100):
                run = self.api("GET", f"runs/{run_id}/logs").json()["run"]
                if run["status"] != "running":
                    break
                time.sleep(0.025)
            self.assertEqual(run["status"], "cancelled")
            self.assertEqual(run["failed"], 0)
            self.assertEqual(self.db.source(PARK)["cursor_json"], {"position": {"offset": 3}})
            self.assertEqual(RunManager(self.db).execute(PARK)["status"], "succeeded")

    def test_openalex_limit_independent_of_page_size(self):
        class Collector(OpenAlexCollector):
            def fetch(self, _url, *, params):
                if params["per_page"] != 100 or params["page"] != 1 or params["sort"] != "publication_date:desc":
                    raise AssertionError(params)
                works = [{"id": f"https://openalex.org/W{i}", "title": f"论文 {i}"} for i in range(1, 101)]
                return json.dumps({"results": works, "meta": {"count": 101}})

        with patch.dict(COLLECTORS, {PAPERS: Collector}), patch.dict("os.environ", {"OPENALEX_API_KEY": ""}):
            manager = RunManager(self.db)
            first = manager.execute(PAPERS, overrides={"max_papers": 2})
            second = manager.execute(PAPERS, overrides={"max_papers": 3})
            year = manager.execute(PAPERS, overrides={"max_papers": 1, "publication_year": 2026})
        self.assertEqual((first["inserted"], second["inserted"]), (2, 3))
        self.assertEqual(year["skipped"], 1)
        state = self.db.source(PAPERS)
        self.assertEqual(state["cursor_json"]["publication"]["inflight"]["offset"], 5)
        self.assertEqual(state["cursor_json"]["publication:2026:*:desc"]["inflight"]["offset"], 1)
        self.assertTrue(state["last_batch_at"])
        self.assertIsNone(state["last_synced_at"])

    def test_cleaning(self):
        self.assertEqual(clean("项\u200d目"), "项目")
        self.assertEqual(research_keywords("（1）农业保险；（2）健康风险管理；①AI & Society等"), "农业保险,健康风险管理,AI & Society")
        self.assertEqual(profile_key("https://faculty.ecnu.edu.cn/_s5/abc/list.psp?z=1"),
                         "https://faculty.ecnu.edu.cn/_s5/abc/main.psp")

    def test_school_bundle_provides_units_and_research_only(self):
        sync_units(self.db, [Unit("school", "学校", "学校"), Unit("department", "学院", "学院", "school")])
        department = units(self.db)[1]["id"]
        for kind, data in (("companies", {"企业名称": "园区例"}),
                           ("faculty", {"姓名": "学校教师"}),
                           ("papers", {"论文标题": "学校论文"})):
            row = self.api("POST", "records/" + kind, json={
                "values": data, "org_unit_id": department, "review_status": "approved",
            })
            self.assertEqual(row.status_code, 201, row.text)
        response = self.api("GET", "export/bundle?scope=school&review=approved")
        self.assertEqual(response.status_code, 200, response.text[:500])
        with ZipFile(BytesIO(response.content)) as archive:
            self.assertIn("院系与采集覆盖.csv", archive.namelist())
            coverage = archive.read("院系与采集覆盖.csv").decode("utf-8-sig")
            self.assertIn("学校 / 学院,学院,,,是,1,1,0,0,", coverage)
            links = archive.read("论文院系关联.csv").decode("utf-8-sig")
            self.assertIn("学校论文", links)
            self.assertIn("人工确定", links)
            manifest = json.loads(archive.read("manifest.json"))
            self.assertEqual(manifest["范围"], "school")
            self.assertNotIn("园区例", [item["标题"] for item in manifest["原件"]])
            excel = next(name for name in archive.namelist() if name.endswith(".xlsx"))
            workbook = load_workbook(BytesIO(archive.read(excel)))
            self.assertEqual(workbook["企业信息库"].max_row, 1)
            self.assertGreater(workbook["科研成果库"].max_row, 8)


if __name__ == "__main__":
    unittest.main()
