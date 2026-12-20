import re
from dataclasses import replace
from datetime import date, timedelta
from pathlib import PurePosixPath
from urllib.parse import unquote, urlsplit

from bs4 import BeautifulSoup
from sqlalchemy import select

from ..attachments import DOCUMENT_SUFFIXES, Original, clean_filename
from ..db import records
from ..errors import Cancelled
from ..store import local_date
from .base import BaseCollector, FetchError, clean, link, preferred, text_of
from .js_browser import JSBrowser

SKIP_TITLES = {"分享到", "分享", "打印", "关闭", "字号", "字体", "服务资源库"}
GENERIC_FILE_LABEL = re.compile(r"(?:点击|文件|附件)?(?:查看|下载)(?:\s*(?:PDF|附件|文件))?", re.I)


def notice_date(text):
    match = re.search(r"(?<!\d)(20\d{2})\s*[-./年]\s*(\d{1,2})\s*[-./月]\s*(\d{1,2})(?!\d)", text)
    if match:
        try:
            return date(*map(int, match.groups())).isoformat()
        except ValueError:
            pass
    return ""


def url_date(url):
    match = re.search(r"/(20\d{2})[-_/]?(\d{2})[-_/]?(\d{2})(?:/|_|\.)", url)
    if match:
        try:
            return date(*map(int, match.groups())).isoformat()
        except ValueError:
            pass
    return ""


def first_nonempty(soup, selector, *, allow_images=False):
    for part in selector.split(","):
        css = part.strip()
        if not css:
            continue
        for node in soup.select(css):
            text = text_of(node)
            if (text or allow_images and node.select_one("img, .wp_pdf_player[pdfsrc]")) and not text.startswith(("本区域包含", "无障碍")) and text not in SKIP_TITLES:
                return node
    return None


def article_lines(article):
    lines = []
    for br in article.find_all("br"):
        br.replace_with("\n")
    for node in article.select("p,li,h2,h3,h4,div"):
        if node.find_parent(["table", "li"]):
            continue
        if node.name == "div" and node.find(["p", "div", "table", "ul", "ol", "h2", "h3", "h4"]):
            continue
        raw_text = node.get_text("\n", strip=True)
        for part in raw_text.splitlines():
            cleaned = clean(part)
            if cleaned:
                lines.append(cleaned)
    return list(dict.fromkeys(lines)) or [text_of(article)]


def archived_originals(url, title, article, raw, selector, *, extra=()):
    originals = {url: Original("page_html", url, clean_filename(f"{title}.html"), raw)}
    links = [(anchor, "") for anchor in article.select(selector)] if selector else []
    links.extend((anchor, title) for anchor in extra)
    host = urlsplit(url).hostname
    for anchor, document_title in links:
        embedded_pdf = anchor.get("pdfsrc") if "wp_pdf_player" in anchor.get("class", ()) else ""
        if document_title and anchor.has_attr("onclick") and not anchor.has_attr("href"):
            match = re.fullmatch(r"""\s*window\.open\(\s*(['"])(/cmsres/[\w./-]+\.pdf)\1\s*\);?\s*""",
                                 anchor["onclick"], re.I)
            embedded_pdf = match[2] if match else ""
        target = link(url, (anchor.get("href") or embedded_pdf or "").strip(), host if document_title else None)
        if not target or target == url:
            continue
        path = PurePosixPath(unquote(urlsplit(target).path))
        if path.suffix.lower() not in DOCUMENT_SUFFIXES:
            continue
        if target in originals and originals[target].filename != clean_filename(path.name):
            continue
        label = text_of(anchor).strip("[]【】 ")
        if not label or GENERIC_FILE_LABEL.fullmatch(label):
            hint = clean(anchor.get("title") or (anchor.get("id") if embedded_pdf else ""))
            label = hint if hint and not GENERIC_FILE_LABEL.fullmatch(hint) else document_title or path.name
        if not label.lower().endswith(path.suffix.lower()):
            label += path.suffix
        originals[target] = Original("policy_attachment", target, clean_filename(label))
    return tuple(originals.values())


class NoticeCollector(BaseCollector):
    cap_option = ""
    record_kinds = ()

    def _js_browser(self):
        browser = getattr(self, "_pw_browser", None)
        if browser is None:
            browser = JSBrowser(self.http)
            self._pw_browser = browser
        return browser

    def close(self):
        browser = getattr(self, "_pw_browser", None)
        if browser is not None:
            browser.close()
            self._pw_browser = None

    def matches(self, title, listing):
        raise NotImplementedError

    def entries(self, url, raw, listing_date):
        raise NotImplementedError

    def replay_attachments(self, originals):
        download = self.options.get("download_cached_attachments", False)
        return tuple(replace(item, fetchable=download and item.fetchable and item.role == "policy_attachment")
                     for item in originals)

    def listing_links(self, url, page, listing):
        host = urlsplit(url).hostname
        for anchor in page.select(listing.get("list_link") or self.config["selectors"]["list_link"]):
            heading = clean(anchor.get("title")) or text_of(anchor)
            target = link(url, anchor.get("href"), host)
            if target and self.matches(heading, listing):
                published = ""
                for parent in list(anchor.parents)[:3]:
                    if parent.name in {"body", "html", "main", "section"}:
                        break
                    if any(link(url, other.get("href"), host) != target for other in parent.select("a[href]")):
                        break
                    if published := notice_date(text_of(parent)):
                        break
                yield target, published

    @staticmethod
    def fallback_listing(listing):
        fallback = listing.get("fallback_listing")
        if fallback:
            return listing | fallback | {"fallback_listing": None}

    def articles(self):
        selectors = self.config["selectors"]
        full_limit = int(self.config.get("full_page_limit", 15))
        page_limit = self.options.get("policy_page_limit") or (
            self.config.get("page_limit", 5) if self.options.get(self.cap_option) else full_limit)
        seen_articles = set()
        js_urls = getattr(self, "_js_urls", None)
        if js_urls is None:
            js_urls = set()
            self._js_urls = js_urls

        for listing in self.config["listings"]:
            url = listing["url"]
            render_js = bool(listing.get("render_js"))
            host = urlsplit(url).hostname
            visited = set()
            latest_date = ""
            try:
                while url and url not in visited and len(visited) < page_limit:
                    # An independent backup covers only part of the original listing, never the same pagination.
                    fallback = self.fallback_listing(listing) if not visited and not render_js else None
                    try:
                        if render_js:
                            page = BeautifulSoup(self._js_browser().fetch_html(url), "lxml")
                        elif fallback:
                            page = BeautifulSoup(self.fetch(url, fail_fast_connect=True), "lxml")
                        else:
                            page = self.html(url)
                    except FetchError as exc:
                        if not fallback or not exc.connection_failed:
                            raise
                        self.ctx.partial = True
                        self.ctx.log("warning", f"原栏目连接失败：{exc}；改采同校备用栏目，原栏目覆盖仍不完整", url)
                        listing = fallback
                        url = listing["url"]
                        host = urlsplit(url).hostname
                        continue
                    visited.add(url)
                    anchors = page.select(listing.get("list_link") or selectors["list_link"])
                    if not anchors:
                        raise ValueError(f"公示列表没有命中配置的链接选择器：{url}")
                    for target, published in self.listing_links(url, page, listing):
                        latest_date = max(latest_date, published)
                        if target not in seen_articles:
                            seen_articles.add(target)
                            if render_js:
                                js_urls.add(target)
                            yield target, published
                    following = next(
                        (a for a in page.select(listing.get("next_page") or selectors["next_page"])
                         if "next" in (a.get("rel") or []) or any(k in (text_of(a) + " " + (a.get("title") or "")
                            + " " + (a.get("aria-label") or "")) for k in ("下一页", "下页", "Next", "next", ">", "›", "»"))),
                        None,
                    )
                    url = link(url, following.get("href"), host) if following else ""
                    if not url and listing.get("numbered_pages"):
                        total = next((m for script in page.select("script")
                                      if (m := re.search(r"\btotalPage\s*:\s*(\d+)", script.string or ""))), None)
                        if total and len(visited) < int(total[1]):
                            url = link(listing["url"], f"index_{len(visited) + 1}.html", host)
                if url:
                    if url in visited:
                        self.ctx.log("warning", "公示列表分页出现循环，已提前结束该栏目", url)
                    else:
                        self.ctx.partial = True
                        self.ctx.log("info", f"公示列表达到 {page_limit} 页上限，后续页面未采集", url)
                stale_days = int(listing.get("stale_after_days", self.config.get("stale_after_days", 0)))
                if stale_days and latest_date and date.fromisoformat(latest_date) < date.fromisoformat(local_date()) - timedelta(days=stale_days):
                    self.ctx.partial = True
                    self.ctx.log("warning", f"栏目最近可识别通知日期为 {latest_date}，超过 {stale_days} 天未更新，请核对入口是否停更", listing["url"])
            except Cancelled:
                raise
            except Exception as exc:
                self.ctx.failure(f"栏目抓取失败：{exc}", url)
                continue

        for item in self.config.get("direct_urls", ()):
            target = item["url"]
            if target in seen_articles:
                continue
            seen_articles.add(target)
            if item.get("render_js"):
                js_urls.add(target)
            yield target, ""

    def detail_selectors(self, url):
        return self.config["selectors"]

    def parts(self, url, raw, listing_date, *, selectors=None):
        soup = BeautifulSoup(raw, "lxml")
        selectors = selectors or self.detail_selectors(url)
        title_node = first_nonempty(soup, selectors["title"])
        title_exclude = selectors.get("title_exclude", ".dropdown, .dropdown-menu")
        if title_node is not None and title_node.select_one(title_exclude):
            title_node = BeautifulSoup(str(title_node), "lxml")
            for menu in title_node.select(title_exclude):
                menu.decompose()
        title = clean(title_node.get_text()) if title_node is not None else ""
        if not title and soup.title:
            title = re.split(r"[-_|]", text_of(soup.title))[0].strip()
        allow_images = self.record_kinds == ("policies",)
        article = first_nonempty(soup, selectors["article"], allow_images=allow_images)
        if article is None:
            article = next((s for s in soup.select("section") if len(text_of(s)) > 150), None)
        if not title or article is None:
            raise ValueError("未命中有标题和正文的详情页")
        exclusions = "script, style, iframe, noscript"
        if extra := selectors.get("article_exclude"):
            exclusions += ", " + extra
        for node in article.select(exclusions):
            node.decompose()
        published = (
            notice_date(text_of(first_nonempty(soup, selectors["published"])))
            or listing_date
            or url_date(url)
        )
        extra = soup.select(selectors["document_attachments"]) if "document_attachments" in selectors else ()
        return title, article, published, archived_originals(url, title, article, raw, selectors["attachment"], extra=extra)

    def article_html(self, url):
        if url in getattr(self, "_js_urls", ()):
            return self._js_browser().fetch_html(url).encode("utf-8")
        return self.fetch(url, follow_redirects=False)

    def collect(self):
        if self.options.get("replay_cache"):
            self.replay()
            return
        cap = self.options.get(self.cap_option)
        attempted = 0
        try:
            for index, (url, published) in enumerate(self.articles(), 1):
                if cap and index > cap:
                    self.ctx.partial = True
                    break
                attempted += 1
                try:
                    raw = self.article_html(url)
                    for entry in self.entries(url, raw, published):
                        self.ctx.emit(entry)
                except FetchError as exc:
                    if exc.status and 300 <= exc.status < 400:
                        self.ctx.log("info", "公示入口返回跳转，公开详情页跳过", url)
                        self.ctx.count("skipped")
                    else:
                        self.ctx.failure(f"公示页请求失败：{exc}", url)
                except (ValueError, RuntimeError) as exc:
                    self.ctx.failure(f"公示页采集失败：{exc}", url)
        finally:
            self.close()
        return attempted

    def replay(self, pages=None):
        listings = {}
        configured = self.config["listings"]
        for listing in (*configured, *(item for source in configured if (item := self.fallback_listing(source)))):
            root = urlsplit(listing["url"])
            stem, separator, extension = root.path.rpartition(".")
            if listing.get("numbered_pages"):
                folder = root.path.rsplit("/", 1)[0].rstrip("/")
                pattern = re.compile(re.escape(folder) + r"/(?:index(?:_\d+)?\.html)?")
            else:
                pattern = (re.compile(re.escape(stem) + r"(?:[_-]?\d+)?\." + re.escape(extension)) if separator
                           else re.compile(re.escape(root.path.rstrip("/")) + r"/?"))
            listings.setdefault(root.hostname, []).append((pattern, listing))

        record_dates = {}
        with self.ctx.db.engine.connect() as conn:
            for kind in self.record_kinds:
                table = records[kind]
                for url, published in conn.execute(select(table.c.source_url, table.c.evidence_date).where(
                    table.c.source_id == self.ctx.source_id, table.c.evidence_date != ""
                )):
                    record_dates[url] = max(published, record_dates.get(url, ""))

        listing_dates, details, seen = {}, {}, set()
        for url, raw in self.cached("text/html") if pages is None else pages:
            parsed = urlsplit(url)
            candidates = listings.get(parsed.hostname)
            if not candidates or url in seen:
                continue
            seen.add(url)
            listing = next((item for pattern, item in candidates if pattern.fullmatch(parsed.path)
                            and urlsplit(item["url"]).query in ("", parsed.query)), None)
            page = BeautifulSoup(raw, "lxml")
            if listing is not None:
                for target, published in self.listing_links(url, page, listing):
                    if published:
                        listing_dates.setdefault(target, published)
            else:
                selectors = self.detail_selectors(url)
                title = text_of(first_nonempty(page, selectors["title"]))
                if first_nonempty(page, selectors["article"], allow_images=self.record_kinds == ("policies",)) is not None and (
                    url in record_dates or any(self.matches(title, item) for _, item in candidates)
                ):
                    details[url] = raw

        for url in reversed(details):
            self.ctx.heartbeat()
            try:
                published = listing_dates.get(url) or record_dates.get(url, "")
                for entry in self.entries(url, details[url], published):
                    self.ctx.emit(replace(entry, attachments=self.replay_attachments(entry.attachments)))
            except (ValueError, RuntimeError) as exc:
                self.ctx.failure(f"公示快照解析失败：{exc}", url)
        self.ctx.log("info", f"本地公示快照重解析 · {len(details)} 篇")
