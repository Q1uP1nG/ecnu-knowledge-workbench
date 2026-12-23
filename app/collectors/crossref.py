"""DOI-only enrichment. Never create papers or change their attribution."""
import json
import re

from sqlalchemy import select

from ..db import digest, records
from ..paper_text import clean_paper_text
from ..store import Entry, doi_key
from .base import BaseCollector

URL = "https://api.crossref.org/works"


def abstracts(raw, requested):
    page = json.loads(raw)
    message = page["message"]
    if page["status"] != "ok" or not isinstance(message["items"], list):
        raise ValueError("Crossref 返回结构异常")
    if message["total-results"] != len(message["items"]):
        raise ValueError("Crossref 返回结果不完整")
    result = {}
    for item in message["items"]:
        key = doi_key(item.get("DOI"))
        if key not in requested or key in result:
            raise ValueError("Crossref 返回未请求或重复的 DOI")
        result[key] = clean_paper_text(item.get("abstract") or "")
    return result


class CrossrefCollector(BaseCollector):
    def collect(self):
        table = records["papers"]
        targets, seen = {}, set()
        with self.ctx.db.engine.connect() as conn:
            for row in conn.execute(select(table.c["values"], table.c.locked_fields,
                                           table.c.is_manual_locked)).mappings():
                values = row["values"]
                key = doi_key(values.get("DOI/链接"))
                if not key or not re.fullmatch(r"doi:10\.\d{4,9}/[^,\s]{1,180}", key):
                    continue
                if key in seen:
                    targets.pop(key, None)
                    continue
                seen.add(key)
                if (not row["is_manual_locked"] and "技术摘要" not in row["locked_fields"]
                        and not values.get("技术摘要") and values.get("论文标题")):
                    targets[key] = values

        def apply(items):
            for key, abstract in items.items():
                if key in targets and abstract:
                    old = targets.pop(key)
                    self.ctx.emit(Entry("papers", key, {"论文标题": old["论文标题"],
                        "DOI/链接": old["DOI/链接"], "技术摘要": abstract}, URL))

        if self.options.get("replay_cache"):
            for _, raw in self.cached("application/json"):
                apply(json.loads(raw))
            return
        after = self.ctx.previous_cursor.get("doi", "") if self.ctx.mode == "incremental" else ""
        # Distribute publishers across batches, retaining a stable restart point.
        ordered = sorted(targets, key=digest)
        keys = [k for k in ordered if digest(k) > after] or ordered
        limit = self.options.get("max_papers") or len(keys)
        batch = keys[:limit]
        for i in range(0, len(batch), 10):
            group = batch[i:i+10]
            params = {"filter": ",".join(group), "select": "DOI,abstract", "rows": len(group)}
            raw = self.fetch(URL, params=params, cache_response=False, require_body=True)
            items = abstracts(raw, group)
            self.snapshot(URL, digest(group), json.dumps(items).encode(), "application/json", 200)
            apply(items)
            self.ctx.checkpoint("doi", "" if group[-1] == keys[-1] else digest(group[-1]))
        self.ctx.log("info", f"本批查询 {len(batch)} 个 DOI，本轮剩余 {len(keys)-len(batch)} 个")
