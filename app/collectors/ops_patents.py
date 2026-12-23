"""EPO Open Patent Services search. Results are leads, not proof of ownership."""
import base64
import json
import os
import re
from collections import defaultdict
from datetime import date, timedelta

from lxml import etree

from ..db import digest
from ..store import local_date
from .base import BaseCollector, FetchError
from .patent_discovery import Evidence, GRANT_FORMAT, publication_number
from .patent_pool import report


TOKEN = "https://ops.epo.org/3.2/auth/accesstoken"
SEARCH = "https://ops.epo.org/3.2/rest-services/published-data/search"


def credentials():
    key = os.getenv("EPO_CONSUMER_KEY", "").strip()
    secret = os.getenv("EPO_CONSUMER_SECRET", "").strip()
    if not key or not secret:
        raise ValueError("未配置 EPO_CONSUMER_KEY 和 EPO_CONSUMER_SECRET")
    return base64.b64encode(f"{key}:{secret}".encode()).decode()


def parse_page(raw):
    try:
        root = etree.fromstring(raw, etree.XMLParser(resolve_entities=False, no_network=True))
        search = root.find(".//{*}biblio-search")
        total = int(search.get("total-result-count"))
        refs = search.findall(".//{*}publication-reference")
        numbers = []
        for ref in refs:
            doc = ref.find("{*}document-id")
            number = "".join((doc.findtext("{*}" + field) or "").strip()
                             for field in ("country", "doc-number", "kind"))
            if not re.fullmatch(r"[A-Z]{2}[A-Z0-9]+[A-Z]\d?", number):
                raise ValueError
            numbers.append(publication_number(number))
        if total < 0 or len(numbers) > total:
            raise ValueError
        return total, numbers
    except (etree.XMLSyntaxError, ValueError, TypeError, AttributeError):
        raise ValueError("OPS 检索响应缺少结果总数或完整文献号") from None


class OpsCollector(BaseCollector):
    def authorize(self):
        raw = self.fetch(TOKEN, headers={"Authorization": "Basic " + credentials()},
                         data={"grant_type": "client_credentials"}, cache_response=False,
                         follow_redirects=False, require_body=True)
        token = json.loads(raw).get("access_token")
        if not isinstance(token, str) or not re.fullmatch(r"[!-~]+", token):
            raise ValueError("OPS 未返回有效访问令牌")
        return token

    def collect(self):
        leads = defaultdict(set)
        replay = self.options.get("replay_cache")

        def add(numbers):
            for number in numbers:
                if GRANT_FORMAT.fullmatch(number):
                    leads["publication", number].add(Evidence("ops", SEARCH, excerpt=number))

        if replay:
            for _, raw in self.cached("application/xml"):
                add(parse_page(raw)[1])
            if not leads:
                raise ValueError("没有可回放的 OPS 授权线索")
        else:
            today = date.fromisoformat(local_date())
            last = self.ctx.previous_cursor.get("through")
            base = date.fromisoformat(last) if last else today
            start = base - timedelta(days=self.config["overlap_days"])
            if self.ctx.mode == "full":
                start = today - timedelta(days=self.config["full_days"])
            if self.options.get("from_date"):
                start = date.fromisoformat(self.options["from_date"])
            if start > today:
                raise ValueError("OPS 查询起点晚于今天")
            names = " or ".join(f'pa="{name}"' for name in self.config["applicants"])
            query = f"({names}) and pd within \"{start:%Y%m%d} {today:%Y%m%d}\""
            token = self.authorize()
            first, total = 1, None
            seen = set()
            while total is None or first <= total:
                params = {"q": query, "Range": f"{first}-{first+24}"}
                try:
                    raw = self.fetch(SEARCH, params=params, headers={"Authorization": "Bearer " + token,
                                     "Accept": "application/xml"}, cache_response=False,
                                     follow_redirects=False, require_body=True)
                except FetchError as exc:
                    if exc.status in (401, 403):
                        raise ValueError("OPS 授权失败，请检查凭据及配额") from None
                    raise
                count, numbers = parse_page(raw)
                if count >= 10000:
                    raise ValueError("OPS 返回数量达到截断上限，请缩短查询区间")
                if ((total is not None and count != total) or len(numbers) != min(25, count-first+1)
                        or seen.intersection(numbers) or len(set(numbers)) != len(numbers)):
                    raise ValueError("OPS 分页数量异常，保留上一次进度")
                seen.update(numbers)
                if token.encode() in raw:
                    raise ValueError("OPS 响应包含凭据，已丢弃")
                self.snapshot(SEARCH, digest(params), raw, "application/xml", 200)
                add(numbers)
                total = count
                first += 25
            self.ctx.log("info", f"OPS 检索区间 {start} 至 {today}，共 {total} 份文献")
        report(self.ctx, "ops", leads, [], [SEARCH])
        if not replay and not self.options.get("from_date"):
            self.ctx.checkpoint("through", today.isoformat())
