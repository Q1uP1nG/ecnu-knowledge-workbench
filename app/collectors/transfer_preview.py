"""Read-only discovery. A listing, a transfer event and its works are distinct."""
import re
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

from bs4 import BeautifulSoup

from ..db import digest
from ..policy_documents import document_lines
from ..policy_identity import wechat_article_url
from .base import clean, link, text_of
from .notices import article_lines, notice_date
from .transfer import notice_fields

SOURCES = {
    "notices": "https://kjc.ecnu.edu.cn/tgzh/list.htm",
    "disclosure": "https://xxgk.ecnu.edu.cn/11860/list.htm",
    "showcase": "https://kjc.ecnu.edu.cn/cgtj/list.htm",
}
HOSTS = {"kjc.ecnu.edu.cn", "xxgk.ecnu.edu.cn", "mp.weixin.qq.com"}
RIGHTS = re.compile(r"(?:专利|技术|成果|软件著作权|软著|著作权).{0,12}(?:赋权|转让|许可|作价入股)")
EXCLUDE = re.compile(r"入选名单|现金奖励|参展项目|管理办法|实施细则|征求意见|培训|招聘|会议通知")


def canonical(url):
    try:
        parsed = urlsplit(url)
    except ValueError:
        return ""
    if parsed.hostname == "mp.weixin.qq.com":
        return wechat_article_url(url, include_checksum=False)
    if parsed.hostname not in HOSTS or parsed.netloc != parsed.hostname or parsed.scheme not in ("http", "https"):
        return ""
    if not re.search(r"/page\.(?:htm|psp)$", parsed.path):
        return ""
    return urlunsplit(("https", parsed.hostname, re.sub(r"^/_t\d+/", "/", parsed.path), "", ""))


def classify(source, title):
    if source == "showcase":
        return "推介", ""
    if m := EXCLUDE.search(title):
        return "排除", m[0]
    if RIGHTS.search(title) or ("公示" in title and re.search(r"专利|成果转化|产学研|作价", title)):
        return "转化公示", ""
    return "排除", "未识别为转化公示"


@dataclass
class Candidate:
    url: str
    title: str
    date: str
    kind: str
    reason: str
    origins: list = field(default_factory=list)
    state: str = "仅列表"
    project_ids: list = field(default_factory=list)
    works: list = field(default_factory=list)
    terms: dict = field(default_factory=dict)
    excerpt: str = ""


def listing(source, url, raw):
    soup = BeautifulSoup(raw, "lxml", from_encoding="utf-8")
    selector = ".lby_bt a[href]" if source != "disclosure" else "a[href*='/page.htm'], a[href*='/page.psp']"
    found = []
    for a in soup.select(selector):
        title = clean(a.get("title")) or text_of(a)
        if not title:
            continue
        target = link(url, a.get("href"))
        key = canonical(target)
        date = ""
        for parent in list(a.parents)[:3]:
            if parent.name in {"body", "html", "main"} or len(parent.select("a[href]")) > 1:
                break
            date = notice_date(text_of(parent))
            if date:
                break
        kind, reason = classify(source, title)
        if not key:
            kind, reason = "排除", "无效或未支持的详情链接"
        if key and urlsplit(target).hostname != "mp.weixin.qq.com":
            target = urlsplit(target)._replace(scheme="https").geturl()
        found.append((key, Candidate(target, title, date, kind, reason)))
    if not found:
        raise ValueError("列表选择器未命中，请检查页面或访问权限")
    nxt = soup.select_one(".wp_paging a.next[href], a[rel~=next][href]")
    following = link(url, nxt.get("href"), urlsplit(url).hostname) if nxt else ""
    if following:
        p = urlsplit(following)
        root = urlsplit(SOURCES[source]).path.rsplit("/", 1)[0]
        if not re.fullmatch(re.escape(root) + r"/list\d*\.(htm|psp)", p.path) or p.scheme != "https":
            raise ValueError("下一页地址不在原栏目内")
    return found, following


def detail(row, raw, collector):
    if urlsplit(row.url).hostname == "mp.weixin.qq.com":
        soup = BeautifulSoup(raw, "lxml", from_encoding="utf-8")
        article = soup.select_one("#js_content")
        if not article or not text_of(article):
            raise ValueError("微信正文不可读或仅有图片")
        if title := soup.select_one("#activity-name"):
            row.title = text_of(title)
    else:
        title, article, published, _ = collector.parts(row.url, raw, row.date)
        row.title, row.date = title, published
    if row.kind == "转化公示" and EXCLUDE.search(row.title):
        row.kind, row.reason, row.state = "排除", "详情不属于转化公示", "已排除"
        return
    row.excerpt = text_of(article)[:400]
    if row.kind == "推介":
        row.state = "推介待核对"
        return
    items, row.terms = notice_fields(article, article_lines(article))
    for item in items:
        if item.get("name"):
            row.works.append(item)
    row.state = "已提取成果" if row.works else "正文待核对"


def discover(sources, read, collector, known, pages, details, *, include_known=False):
    rows, errors, counts = {}, [], Counter()
    for source in sources:
        url, visited = SOURCES[source], set()
        while url:
            if url in visited or len(visited) >= pages:
                errors.append({"url": url, "reason": "分页循环" if url in visited else "达到预览页数上限"})
                break
            visited.add(url)
            try:
                entries, following = listing(source, url, read(url))
            except (OSError, ValueError, RuntimeError) as exc:
                errors.append({"url": url, "reason": str(exc)})
                break
            counts[source] += len(entries)
            if not any(key for key, _ in entries):
                errors.append({"url": url, "reason": "本页未识别到受支持的详情链接"})
            for key, row in entries:
                original_url, original_title = row.url, row.title
                identity = key or digest([url, row.title, row.url])
                if identity in rows:
                    saved = rows[identity]
                    row.origins = saved.origins
                    if saved.kind != "排除" or row.kind == "排除":
                        row = saved
                row.origins.append({"source": source, "list": url, "url": original_url, "title": original_title})
                rows[identity] = row
            url = following
    for key, row in rows.items():
        row.project_ids = known.get(key, [])
        if row.kind == "排除":
            row.state = "已排除"
        elif details > 0 and (not row.project_ids or include_known):
            details -= 1
            try:
                detail(row, read(row.url), collector)
            except (OSError, ValueError, RuntimeError) as exc:
                row.state, row.reason = "详情未取得", str(exc)
                errors.append({"url": row.url, "reason": str(exc)})
        elif row.project_ids:
            row.state = "库中已有"
    return list(rows.values()), errors, dict(counts)


def pdf_candidates(path: Path):
    if path.suffix.lower() != ".pdf":
        raise ValueError("汇编必须为 PDF")
    pages = []
    try:
        document_lines(path, path.name, page_text=pages)
    except ValueError as exc:
        if not pages or "无足够可提取文字" not in str(exc):
            raise
    if not pages:
        raise ValueError("汇编没有可读取页面")
    for number, lines in enumerate(pages, 1):
        text = "\n".join(lines)
        titles = re.findall(r"(?:项目名称|成果名称|技术名称)\s*[:：]\s*([^\n]{1,120}?)"
                            r"(?=(?:项目名称|成果名称|技术名称|技术简介|成果简介|负责人|所属学院|所属单位|联系人|团队)[:：]|\n|$)", text)
        for title in titles or [f"第 {number} 页"]:
            yield Candidate(path.resolve().as_uri() + f"#page={number}", title, "", "汇编", "",
                            state="汇编待核对" if text.strip() else "待OCR", excerpt=text[:400])
