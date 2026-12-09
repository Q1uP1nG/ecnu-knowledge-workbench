import re
from dataclasses import replace
from datetime import date, timedelta
from pathlib import PurePosixPath
from urllib.parse import unquote, urlsplit

from bs4 import BeautifulSoup
from sqlalchemy import select

from ..attachments import Original, clean_filename
from ..db import records
from ..store import local_date
from .base import BaseCollector, FetchError, clean, link, preferred, text_of
from .js_browser import JSBrowser

SKIP_TITLES = {"分享到", "分享", "打印", "关闭", "字号", "字体"}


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
            if (text or allow_images and node.find("img")) and not text.startswith(("本区域包含", "无障碍")) and text not in SKIP_TITLES:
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


def archived_originals(url, title, article, raw, selector):
    originals = [Original("page_html", url, clean_filename(f"{title}.html"), raw)]
    for anchor in article.select(selector):
        target = link(url, (anchor.get("href") or "").strip())
        if not target:
            continue
        path = PurePosixPath(unquote(urlsplit(target).path))
        if path.suffix.lower() not in {".pdf", ".doc", ".docx", ".xls", ".xlsx", ".zip"}:
            continue
        label = text_of(anchor).strip("[]【】 ")
        if not label or label in {"下载", "查看", "点击下载"}:
            label = path.name
        if not label.lower().endswith(path.suffix.lower()):
            label += path.suffix
        originals.append(Original("policy_attachment", target, clean_filename(label)))
    return tuple({original.url: original for original in originals}.values())


class NoticeCollector(BaseCollector):
    cap_option = ""
    record_kinds = ()

    def _js_browser(self):
        browser = getattr(self, "_pw_browser", None)
        if browser is None:
            ua = self.ctx.db.config.get("http", {}).get("user_agent", "")
            browser = JSBrowser(user_agent=ua)
            self._pw_browser = browser
        return browser

    def close(self):
        browser = getattr(self, "_pw_browser", None)
        if browser is not None:
            browser.close()
            self._pw_browser = None
        super().close()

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

    def articles(self):
        selectors = self.config["selectors"]
        full_limit = int(self.config.get("full_page_limit", 15))
        page_limit = self.config.get("page_limit", 5) if self.options.get(self.cap_option) else full_limit
        seen_articles = set()
        js_urls = getattr(self, "_js_urls", None)
        if js_urls is None:
            js_urls = set()
            self._js_urls = js_urls
        keep_expired_urls = getattr(self, "_keep_expired_urls", None)
        if keep_expired_urls is None:
            keep_expired_urls = set()
            self._keep_expired_urls = keep_expired_urls

        for listing in self.config["listings"]:
            url = listing["url"]
            render_js = bool(listing.get("render_js"))
            host = urlsplit(url).hostname
            visited = set()
            latest_date = ""
            try:
                while url and url not in visited and len(visited) < page_limit:
                    if render_js:
                        page = BeautifulSoup(self._js_browser().fetch_html(url), "lxml")
                    else:
                        page = self.html(url)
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
            if item.get("keep_expired"):
                keep_expired_urls.add(target)
            yield target, ""

    def parts(self, url, raw, listing_date):
        soup = BeautifulSoup(raw, "lxml")
        selectors = self.config["selectors"]
        title_node = first_nonempty(soup, selectors["title"])
        if title_node is not None and title_node.select_one(".dropdown, .dropdown-menu"):
            title_node = BeautifulSoup(str(title_node), "lxml")
            for menu in title_node.select(".dropdown, .dropdown-menu"):
                menu.decompose()
        title = clean(title_node.get_text()) if title_node is not None else ""
        if not title and soup.title:
            title = re.split(r"[-_|]", text_of(soup.title))[0].strip()
        allow_images = self.record_kinds == ("policies",)
        article = first_nonempty(soup, selectors["article"], allow_images=allow_images)
        if article is None or not text_of(article) and not (allow_images and article.find("img")):
            article = next((s for s in soup.select("section") if len(text_of(s)) > 150), None)
        if not title or article is None or not text_of(article) and not (allow_images and article.find("img")):
            raise ValueError("未命中有标题和正文的详情页")
        for node in article.select("script, style, iframe, noscript"):
            node.decompose()
        published = (
            notice_date(text_of(first_nonempty(soup, selectors["published"])))
            or listing_date
            or url_date(url)
        )
        return title, article, published, archived_originals(url, title, article, raw, selectors["attachment"])

    def collect(self):
        if self.options.get("replay_cache"):
            self.replay()
            return
        cap = self.options.get(self.cap_option)
        try:
            for index, (url, published) in enumerate(self.articles(), 1):
                if cap and index > cap:
                    self.ctx.partial = True
                    break
                try:
                    if url in getattr(self, "_js_urls", ()):
                        raw = self._js_browser().fetch_html(url).encode("utf-8")
                    else:
                        raw = self.fetch(url, follow_redirects=False)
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
            browser = getattr(self, "_pw_browser", None)
            if browser is not None:
                browser.close()
                self._pw_browser = None

    def replay(self):
        listings = {}
        for listing in self.config["listings"]:
            root = urlsplit(listing["url"])
            stem, separator, extension = root.path.rpartition(".")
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
        selectors = self.config["selectors"]
        for url, raw in self.cached("text/html"):
            parsed = urlsplit(url)
            candidates = listings.get(parsed.hostname)
            if not candidates or url in seen:
                continue
            seen.add(url)
            listing = next((item for pattern, item in candidates if pattern.fullmatch(parsed.path)), None)
            page = BeautifulSoup(raw, "lxml")
            if listing is not None:
                for target, published in self.listing_links(url, page, listing):
                    if published:
                        listing_dates.setdefault(target, published)
            else:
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
