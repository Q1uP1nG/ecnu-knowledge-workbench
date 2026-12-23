"""Collect ECNU library reports into a review queue, never directly into kb_patents."""
import re
import sqlite3
from collections import defaultdict
from contextlib import closing
from io import BytesIO
from urllib.parse import urljoin, urlsplit

from bs4 import BeautifulSoup
from pypdf import PdfReader

from ..db import digest
from ..errors import Cancelled
from .base import BaseCollector, FetchError, clean
from .patent_discovery import collect, extract, index


SOURCE = "ecnu_library_patents"
REPORT = re.compile(r"专利.*(?:年报|简报|季报|季度|月报|半年报|分析报告|年度报告)")


def report_links(raw, base):
    soup = BeautifulSoup(raw, "lxml", from_encoding="utf-8")
    pages, pdfs = {}, {}
    for tag in soup.select("a[href]"):
        url = urljoin(base, tag["href"].strip()).split("#")[0]
        parsed = urlsplit(url)
        if parsed.scheme != "https" or parsed.netloc != "lib.ecnu.edu.cn":
            continue
        label = clean(tag.get_text(" ") + " " + (tag.get("title") or ""))
        if parsed.path.lower().endswith(".pdf"):
            if REPORT.search(label):
                pdfs[url] = label
        elif (REPORT.search(label) or re.search("下一页|下页", label)) and url != base:
            pages[url] = label
    return list(pages), list(pdfs)


class LibraryPatentCollector(BaseCollector):
    def discover(self):
        pending = list(self.config["indexes"])
        seen = set()
        urls = dict.fromkeys(self.config.get("pdfs", []))
        while pending:
            url = pending.pop(0)
            if url in seen:
                continue
            if len(seen) >= self.config.get("page_limit", 12):
                self.ctx.partial = True
                self.ctx.log("warning", "简报目录达到翻页上限")
                break
            seen.add(url)
            try:
                raw = self.fetch(url, require_body=True)
                pages, files = report_links(raw, url)
                if not (pages or files):
                    self.ctx.failure("目录未识别到专利简报链接", url)
                pending.extend(pages)
                urls.update(dict.fromkeys(files))
            except FetchError as exc:
                self.ctx.failure(f"简报目录读取失败：{exc}", url)
        return list(urls)

    def collect(self):
        from ..patent_discovery_report import write_report

        db = self.ctx.db
        root = db.path.parent / "patent-discovery"
        inbox = getattr(db, "input_root", db.path.parent) / "patent-discovery" / "library-inbox"
        files = sorted(p for p in inbox.glob("*") if p.is_file() and not p.is_symlink()
                       and p.suffix.lower() in {".pdf", ".txt"})
        replay = self.options.get("replay_cache")
        cached = dict(self.cached("application/pdf", cache_if=lambda body: body.startswith(b"%PDF-")))
        sources = defaultdict(set)
        warnings = []
        processed = []
        downloaded = set()
        if not replay:
            urls = self.discover()
            if not urls and not cached and not files:
                raise ValueError("没有可用的专利简报，请检查目录访问或本地简报收件箱")
            for url in urls:
                if self.ctx.mode == "incremental" and url in cached:
                    continue
                try:
                    body = self.fetch(url, cache_response=False, require_body=True)
                    if not body.startswith(b"%PDF-"):
                        raise FetchError("下载内容不是 PDF")
                    cached[url] = body
                    downloaded.add(url)
                except FetchError as exc:
                    self.ctx.failure(f"简报下载失败：{exc}", url)
        for url, body in cached.items():
            self.ctx.heartbeat()
            try:
                reader = PdfReader(BytesIO(body))
                if reader.is_encrypted or not 1 <= len(reader.pages) <= 100:
                    raise ValueError("加密文件或简报页数超出范围")
                rows = []
                for i, page in enumerate(reader.pages, 1):
                    self.ctx.heartbeat()
                    text = page.extract_text(extraction_mode="layout") or page.extract_text() or ""
                    if not text.strip():
                        warnings.append(f"{url} 第 {i} 页缺少文本，需 OCR")
                    rows.extend(extract(text, "bulletin", url, page=i))
                if not rows:
                    raise ValueError("未识别到任何专利号码")
            except Cancelled:
                raise
            except Exception as exc:
                self.ctx.failure(f"简报解析失败：{exc}", url)
                continue
            if url in downloaded:
                self.snapshot(url, digest(["GET", url, None]), body, "application/pdf", 200)
            processed.append(url)
            for key, proof in rows:
                sources[key].add(proof)
        with closing(sqlite3.connect(db.path.as_uri() + "?mode=ro", uri=True)) as conn:
            conn.execute("BEGIN")
            local, errors = collect(conn, files, faculty=False)
            warnings.extend(errors)
            for key, items in local.items():
                sources[key].update(items)
            classify = index(conn)
        expected = self.config.get("expected_publications", {})
        counts = defaultdict(set)
        for (kind, number), proof in sources.items():
            if kind == "publication":
                for item in proof:
                    counts[item.location].add(number)
        for location in processed + [p.resolve().as_uri() for p in files]:
            name = urlsplit(location).path.split("/")[-1]
            if name in expected:
                count = len(counts[location])
                if name.endswith(".txt") and count and any(
                        len(numbers) == expected[name] and counts[location] <= numbers
                        for url, numbers in counts.items() if urlsplit(url).path.lower().endswith(".pdf")):
                    continue  # A complete PDF supersedes its partial text extract.
                if count != expected[name]:
                    warnings.append(f"{name} 预计 {expected[name]} 个授权公告号，实际识别 {count} 个，需核对原件")
        for message in warnings:
            self.ctx.log("warning", message)
            self.ctx.partial = True
        if not sources:
            raise ValueError("简报未产生任何线索，检查下载记录、PDF 文本或本地收件箱")
        message = f"简报识别 {len(sources)} 个不同号码，正式专利库未改动"
        if self.ctx.counts["failed"]:
            warnings.append("部分目录或文件处理失败，详见本次采集日志")
        if not self.ctx.dry_run:
            folder, summary = write_report(root / "library", sources, classify, warnings,
                                           False, processed + files)
            message += f"，待查询 {summary['counts']['candidate']} 个，输出 {folder}"
        self.ctx.log("info", message)
