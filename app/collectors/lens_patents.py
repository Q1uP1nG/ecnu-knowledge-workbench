import json
import os
import re
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from ..db import digest
from ..lens_credential import windows_saved_token
from ..patent_documents import GRANT_ANNOUNCEMENT, PUBLICATION, patent_date, publication_document, publication_summary
from ..patent_identity import (application_parts, cn_grant_number, complete_cn_application_number,
                               patent_key, patent_lookup_keys, patent_number_key)
from ..store import Entry
from .base import lens_cache_valid, BaseCollector, FetchError, clean
from ..patent_text import patent_text
from ..patent_inventors import clean_inventors
from .transfer import person_names

SOURCE_ID = "ecnu_lens_patents"
MISSING_TOKEN = (
    "未设置 LENS_API_TOKEN。请登录 Lens.org，在 API & Data 申请 Patent API 试用或机构访问。"
    "获批后生成 Token 并设置环境变量 LENS_API_TOKEN。"
)
GRANTED = ("GRANTED_PATENT", "AMENDED_PATENT", "LIMITED_PATENT", "DESIGN_RIGHT", "PLANT_PATENT")
STATUSES = dict.fromkeys(("ACTIVE", "PATENTED", "GRANTED"), "授权") | dict.fromkeys(
    ("EXPIRED", "DISCONTINUED", "REVOKED", "INVALID", "INACTIVE"), "无效")
KINDS = {"1": "发明专利", "2": "实用新型", "3": "外观设计"}
LENS_ID = re.compile(r"[0-9]{3}(?:-[0-9]{3}){3}-[0-9]{2}[0-9X]")
PROJECTION = ["lens_id", "jurisdiction", "kind", "doc_number", "date_published", "publication_type",
              "biblio.invention_title", "biblio.application_number", "biblio.application_reference",
              "biblio.publication_reference", "biblio.parties.inventors", "biblio.classifications_cpc",
              "biblio.classifications_ipcr", "abstract", "legal_status.grant_date",
              "legal_status.patent_status"]
OFFSET_LIMIT = 10000


def token():
    configured = os.getenv("LENS_API_TOKEN")
    value = (windows_saved_token() if configured is None else configured).strip()
    if not value:
        raise ValueError(MISSING_TOKEN)
    # Reject values that could create a malformed HTTP header. Never echo the value.
    if any(not 33 <= ord(char) <= 126 for char in value):
        raise ValueError("LENS_API_TOKEN 格式无效，请重新设置 Lens Patent API Token。")
    return value


def localized_text(items):
    if isinstance(items, str):
        return clean(items)
    translations = [(str(item.get("lang", "")).lower(), clean(item.get("text"))) for item in items or []]
    return next((text for language in ("zh", "cn", "en") for code, text in translations
                 if text and code.replace("_", "-").split("-")[0] == language),
                next((text for _, text in translations if text), ""))


def document_number(value, country):
    number = patent_number_key(value)
    if not number or country in ("", "CN") or not number[0].isdigit():
        return number
    return country + number


class LensPatentCollector(BaseCollector):
    def request(self, payload, credential):
        url = self.config["url"]
        if url != "https://api.lens.org/patent/search":
            raise ValueError("Lens Patent API 地址无效")
        try:
            raw = self.fetch(url, json_body=payload, headers={"Authorization": "Bearer " + credential},
                             follow_redirects=False, cache_response=False, require_body=True)
        except FetchError as exc:
            if exc.status in (401, 403):
                raise ValueError("Lens 拒绝访问，请核对 LENS_API_TOKEN 与 Patent API 权限。") from None
            raise
        try:
            page = json.loads(raw)
        except (ValueError, UnicodeError):
            raise ValueError("Lens 返回了无效的 JSON") from None
        if (not isinstance(page, dict) or not isinstance(page.get("data"), list)
                or type(page.get("total")) is not int or page["total"] < len(page["data"])
                or any(not isinstance(item, dict) for item in page["data"])):
            raise ValueError("Lens 返回了无法识别的专利列表")
        # Save successful result data only. Scrub any credential echoed by the server.
        def scrub(value):
            if isinstance(value, str):
                return value.replace(credential, "[已移除]")
            if isinstance(value, list):
                return [scrub(item) for item in value]
            if isinstance(value, dict):
                return {scrub(key): scrub(item) for key, item in value.items()
                        if key.lower() not in {"token", "authorization", "api_key", "access_token"}}
            return value

        page = scrub({"data": page["data"], "total": page.get("total")})
        if page["total"] <= OFFSET_LIMIT:
            self.snapshot(url, digest(payload), json.dumps(page, ensure_ascii=False).encode(), "application/json", 200)
        return page

    def query(self, start, end, order, offset, size):
        filters = [
            {"terms": {"applicant.name.exact": [name.upper() for name in self.config["applicants"]]}},
            {"bool": {"should": [
                {"terms": {"publication_type": list(GRANTED)}},
                {"bool": {"filter": [{"term": {"jurisdiction": "WO"}}, {"term": {"legal_status.granted": True}}]}},
            ]}},
            {"range": {"date_published": {"gte": start, "lte": end}}},
        ]
        if jurisdictions := self.config.get("jurisdictions"):
            filters.append({"terms": {"jurisdiction": jurisdictions}})
        return {"query": {"bool": {"filter": filters}}, "include": PROJECTION,
                "sort": [{"date_published": order}], "from": offset, "size": size}

    def emit_patent(self, patent):
        self.ctx.emit(self.patent_entry(patent))

    @staticmethod
    def patent_entry(patent):
        biblio = patent.get("biblio") or {}
        published = biblio.get("publication_reference") or {}
        applied = biblio.get("application_reference") or {}
        jurisdiction = str(patent.get("jurisdiction") or published.get("jurisdiction") or "").upper()
        application_country = str(applied.get("jurisdiction") or jurisdiction).upper()
        raw_reference = str(applied.get("doc_number") or "").strip()
        raw_application = str(biblio.get("application_number") or raw_reference).strip()
        app = document_number(raw_application, application_country)
        app_ref = document_number(raw_reference, application_country)
        application = application_parts(raw_application)
        reference = application_parts(raw_reference)
        if application and reference and application[1] == reference[1] and not application[2] and reference[2]:
            raw_application = raw_reference
        application_date = patent_date(applied.get("date"))
        completed_application = None
        if (application_country == "CN" and application
                and (not raw_reference or reference and reference[1] == application[1])):
            completed_application = complete_cn_application_number(raw_application, application_date)
        raw_publication = published.get("doc_number") or patent.get("doc_number")
        publication = document_number(raw_publication, jurisdiction)
        title = patent_text(localized_text(biblio.get("invention_title")))
        number = raw_application if raw_application.upper().startswith("ZL") else app or publication
        if not title or not number:
            raise ValueError("Lens 专利缺少标题或编号")
        legal = patent.get("legal_status") or {}
        document_type = str(patent.get("publication_type") or "").upper()
        code = str(published.get("kind") or patent.get("kind") or "").upper()
        document = publication_document(raw_publication, jurisdiction=published.get("jurisdiction") or jurisdiction,
                                        kind_code=code, pub_date=published.get("date") or patent.get("date_published"))
        if document and document["stage"] == PUBLICATION and document_type in (*GRANTED, "GRANTED"):
            document["stage"] = GRANT_ANNOUNCEMENT
        documents = (document,) if document else ()
        category = KINDS.get(app[4]) if jurisdiction == "CN" and re.fullmatch(r"20\d{2}[123]\d{7}(?:\.[\dX])?", app) else None
        if not category:
            if document_type == "DESIGN_RIGHT" or (jurisdiction == "CN" and code.startswith(("S", "D"))):
                category = KINDS["3"]
            elif jurisdiction == "CN" and code.startswith(("U", "Y")):
                category = KINDS["2"]
            elif code.startswith(("A", "B", "C")) and document_type not in {"PLANT_PATENT"}:
                category = KINDS["1"]
        authors = (biblio.get("parties") or {}).get("inventors") or []
        people = []
        for author in sorted(authors, key=lambda item: item.get("sequence") or 0):
            extracted = author.get("extracted_name") or {}
            people.append(extracted.get("value") or author.get("name"))
        inventors = clean_inventors("、".join(person_names(*people)))
        keywords = dict.fromkeys(
            clean(item.get("symbol")) for key in ("classifications_cpc", "classifications_ipcr", "classifications_ipc")
            for item in (biblio.get(key) or {}).get("classifications", []) if item.get("symbol")
        )
        ipc = biblio.get("classifications_ipc") or {}
        if symbol := clean(ipc.get("main_classification") or ipc.get("main_symbol")):
            keywords[symbol] = None
        evidence = patent.get("date_published") or published.get("date") or ""
        granted = legal.get("grant_date") or (evidence if document_type in GRANTED else "")
        year = re.match(r"\d{4}", granted)
        status = str(legal.get("patent_status") or "").strip().upper()
        lens_id = str(patent.get("lens_id") or "").upper()
        url = f"https://www.lens.org/lens/patent/{lens_id}" if LENS_ID.fullmatch(lens_id) else ""
        aliases = tuple(patent_key("", value) for value in (app, app_ref, publication) if value)
        grant_evidence = (document_type in (*GRANTED, "GRANTED") or patent_date(legal.get("grant_date"))
                          or status in ("GRANTED", "PATENTED")
                          or document and document["stage"] == GRANT_ANNOUNCEMENT)
        # ACTIVE alone can describe a pending application. Keep explicit expiry handling.
        state = STATUSES.get(status)
        if state != "无效":
            state = "授权" if grant_evidence and status in ("", "ACTIVE", "GRANTED", "PATENTED") else None
        granted_cn = (state == "授权" and application_country == "CN" and jurisdiction in ("", "CN")
                      and (not document or document["jurisdiction"] in ("", "CN")))
        if granted_cn and application and (not raw_reference or reference and reference[1] == application[1]):
            formatted = cn_grant_number(completed_application or raw_application, application_date)
            if formatted and (not reference or not reference[2] or formatted.endswith("." + reference[2])):
                number = formatted
                aliases += patent_lookup_keys((patent_key("", number),))
        if document:
            aliases += (document["normalized_key"],)
        if url:
            aliases += ("lens:" + lens_id,)
        # Lens inventor names alone do not establish an ECNU department.
        # The offline patent linkage uses independent evidence to assign one.
        return Entry("patents", patent_key(title, number), {
            "专利名称": title, "专利号": number, "专利类型": category,
            "申请号": completed_application or raw_application, "申请日": application_date, **publication_summary(documents),
            "技术领域关键词": "、".join(list(keywords)[:8]),
            "技术摘要": patent_text(localized_text(patent.get("abstract"))), "授权年份": int(year[0]) if year else None,
            "发明人": inventors, "法律状态": state,
        }, url, aliases=tuple(dict.fromkeys(aliases)), evidence_date=evidence, patent_documents=documents,
            patent_application_jurisdiction=application_country,
            patent_application_number_derived=completed_application is not None)

    def collect(self):
        if self.options.get("replay_cache"):
            for _, raw in self.cached("application/json", cache_if=lens_cache_valid):
                for patent in json.loads(raw)["data"]:
                    self.ctx.heartbeat()
                    self.emit_patent(patent)
            return
        credential = token()
        today = datetime.fromisoformat(self.ctx.started_at).astimezone(ZoneInfo(self.ctx.db.config["timezone"])).date()
        order = self.options.get("sort_order", "desc")
        year = self.options.get("publication_year")
        from_date = self.options.get("from_date")
        start = max(date.fromisoformat(from_date) if from_date else date(1900, 1, 1), date(year or 1900, 1, 1))
        end = min(today, date(year, 12, 31)) if year else today
        key = "publication:" + digest([year, from_date, order, self.config["applicants"], self.config.get("jurisdictions")])
        previous = self.ctx.previous_cursor.get(key, {}) if self.ctx.mode == "incremental" else {}
        if previous.get("watermark"):
            start = max(start, date.fromisoformat(previous["watermark"]) - timedelta(days=30))
        windows = [list(window[:2]) for window in previous.get("windows", ())] or [[start.isoformat(), end.isoformat()]]
        ceiling = previous.get("ceiling") if previous.get("windows") else end.isoformat()
        processed = set(previous.get("processed_ids", ()))
        limit = self.options.get("max_patents") or float("inf")
        count = 0
        offset = 0
        scanned = set()

        def checkpoint():
            self.ctx.checkpoint(key, {"windows": windows, "ceiling": ceiling, "processed_ids": sorted(processed)}
                                if windows else {"watermark": ceiling})

        while windows:
            lower, upper = windows[0]
            if lower > upper:
                windows.pop(0)
                continue
            size = min(100, OFFSET_LIMIT - offset)
            page = self.request(self.query(lower, upper, order, offset, size), credential) if size > 0 else None
            total = page.get("total") if page is not None else None
            if page is None or type(total) is int and total > OFFSET_LIMIT:
                begin, finish = date.fromisoformat(lower), date.fromisoformat(upper)
                if begin == finish:
                    raise ValueError("Lens 同一天的结果超过分页上限，请缩小申请人或专利局范围")
                pivot = begin + (finish - begin) // 2
                parts = [[lower, pivot.isoformat()], [(pivot + timedelta(days=1)).isoformat(), upper]]
                windows[:1] = parts if order == "asc" else parts[::-1]
                offset = 0
                scanned.clear()
            else:
                items = page["data"]
                for patent in items:
                    ident = patent.get("lens_id")
                    if not ident and patent.get("doc_number"):
                        ident = ":".join(str(patent.get(field) or "") for field in ("jurisdiction", "doc_number", "kind"))
                    if not ident or ident in scanned:
                        checkpoint()
                        raise ValueError("Lens 分页出现不明或重复的专利标识，本窗口将重新核对")
                    scanned.add(ident)
                    if ident in processed:
                        continue
                    if count >= limit:
                        checkpoint()
                        self.ctx.partial = True
                        return
                    self.emit_patent(patent)
                    processed.add(ident)
                    count += 1
                if len(items) < size or type(total) is int and offset + len(items) >= total:
                    if type(total) is int and len(scanned) != total:
                        checkpoint()
                        raise ValueError("Lens 分页记录数与窗口总数不一致，本窗口将重新核对")
                    windows.pop(0)
                    offset = 0
                    scanned.clear()
                else:
                    offset += len(items)
            checkpoint()
        self.ctx.partial = bool(windows)
