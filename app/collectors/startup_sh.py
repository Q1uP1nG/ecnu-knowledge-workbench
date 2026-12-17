import json
import re
from base64 import b64encode
from html import escape

from bs4 import BeautifulSoup

from ..attachments import Original, check_signature, clean_filename
from .base import FetchError, clean, link, text_of
from .notices import archived_originals, notice_date


SITE = "https://www.startup-sh.cn"
ANNOUNCEMENTS = SITE + "/wic-pub/cms/pub/article/page"
PROFESSIONAL = SITE + "/wic-pub/competition/professional/list"
CONTENT_HOST = "content.westartglobal.com"


def public_data(raw):
    payload = json.loads(raw)
    if not isinstance(payload, dict) or payload.get("code") != 0:
        raise ValueError("赛事官网公开接口返回异常")
    return payload.get("data")


def announcements(data):
    if not isinstance(data, dict) or not isinstance(data.get("list"), list) or type(data.get("total")) is not int:
        raise ValueError("赛事公告列表格式异常")
    for row in data["list"]:
        if not isinstance(row, dict) or row.get("linkType") != 0:
            continue
        item_id = str(row.get("id") or "")
        title = row.get("title")
        if re.fullmatch(r"\d{1,24}", item_id) and isinstance(title, str):
            yield f"{SITE}/cyds/article?id={item_id}", clean(title), notice_date(str(row.get("publishDate") or ""))


def professional_events(rows):
    if not isinstance(rows, list):
        raise ValueError("专业赛列表格式异常")
    current = {}
    for row in rows:
        if not isinstance(row, dict) or row.get("type") != "professional":
            continue
        year = str(row.get("year") or "")
        title = row.get("name")
        if not re.fullmatch(r"20\d{2}", year) or not isinstance(title, str) or not clean(title):
            continue
        try:
            detail = json.loads(row.get("extend") or "{}")
        except (TypeError, ValueError):
            continue
        route = detail.get("href") if isinstance(detail, dict) else None
        if not isinstance(route, str) or not re.fullmatch(r"/competition/[a-zA-Z0-9_-]+/?", route):
            continue
        route = route.rstrip("/")
        # The unversioned detail route displays the latest edition.
        if route not in current or year > current[route][1]:
            current[route] = (clean(title), year, detail)
    for route, (title, year, detail) in current.items():
        yield f"{SITE}/cyds{route}?year={year}", title, year, detail


def public_file(value):
    target = link(SITE, value, CONTENT_HOST) if isinstance(value, str) else ""
    return target if target.startswith("https://") else ""


def template_files(value):
    if isinstance(value, dict):
        if target := public_file(value.get("path")):
            name = value.get("name")
            yield target, clean(name) if isinstance(name, str) else ""
            return
        for item in value.values():
            yield from template_files(item)
    elif isinstance(value, list):
        for item in value:
            yield from template_files(item)
    elif target := public_file(value):
        yield target, ""


def registration_time(value):
    if not isinstance(value, str):
        return ""
    value = re.sub(r"(?<!\d)(20\d{2})\.(?=\d{1,2}\.)", r"\1年", value)
    return re.sub(r"(?<!\d)(\d{1,2})\.(\d{1,2})(?!\d)", r"\1月\2日", clean(value))


def capture_topics(collector, page, html):
    # Vue mounts only the open dialog. Keep its contents outside the policy text for offline replay.
    if 'id="attachments"' not in html:
        return html
    # Image requests are blocked during rendering. Save the URL before Vue substitutes its placeholder.
    page.evaluate("""() => document.addEventListener("error", ({target}) => {
        if (target.matches?.('[role="dialog"] img')) target.dataset.topicSrc ||= target.src
    }, true)""")
    cards = page.locator("#attachments button")
    dialog = page.locator('[role="dialog"][aria-modal="true"]')
    topics = []
    remaining = collector.http["max_response_bytes"] - len(html.encode())
    for index, label in enumerate(cards.all_inner_texts()):
        match = re.fullmatch(r"附件\s*(\d{1,3})\s+(.+?)\s*查看详情", clean(label))
        if not match:
            continue
        number, name = match.groups()
        collector.ctx.heartbeat()
        try:
            cards.nth(index).click(timeout=2500)
            try:
                content = dialog.inner_html(timeout=2500)
            finally:
                if dialog.is_visible():
                    dialog.locator('button[aria-label="关闭弹窗"]').click(timeout=1500)
                    dialog.wait_for(state="hidden", timeout=1500)
        except Exception:
            collector.ctx.log("warning", f"赛题附件 {number} 弹窗读取失败", page.url)
            continue
        doc = BeautifulSoup(content, "lxml")
        if text_of(doc.h2) != f"附件 {number}：{name}" or not text_of(doc.find(["p", "li"])):
            collector.ctx.log("warning", f"赛题附件 {number} 标题不符或正文为空", page.url)
            continue
        budget = remaining - len(content.encode()) - 1024
        for img in doc.select("img[src]"):
            if not (target := public_file(img.get("data-topic-src") or img["src"])):
                collector.ctx.log("warning", f"赛题附件 {number} 插图地址不可用", page.url)
                continue
            try:
                data = collector.fetch(target, cache_response=False)
                mime = next((m for m in ("image/png", "image/jpeg", "image/webp", "image/gif")
                             if check_signature(m, data)), None)
                if not mime or len(data) * 4 // 3 > budget:
                    raise ValueError("图片格式或大小不符合要求")
                img["src"] = f"data:{mime};base64," + b64encode(data).decode()
                budget -= len(img["src"])
            except (FetchError, ValueError) as exc:
                collector.ctx.log("warning", f"赛题附件 {number} 插图仅保留链接：{exc}", target)
                anchor = doc.new_tag("a", href=target)
                anchor.string = img.get("alt") or "查看原图"
                img.replace_with(anchor)
        topic = f'<template data-startup-topic="{number}">{escape(doc.body.decode_contents(), quote=False)}</template>'
        size = len(topic.encode())
        if size > remaining:
            collector.ctx.log("warning", f"赛题附件 {number} 超过快照大小上限", page.url)
            continue
        remaining -= size
        topics.append(topic)
    return html.replace("</body>", "".join(topics) + "</body>", 1)


def topic_files(url, soup):
    seen = set()
    for topic in soup.select("template[data-startup-topic]"):
        number = topic["data-startup-topic"]
        doc = BeautifulSoup(str(topic.string or ""), "lxml")
        heading = text_of(doc.h2)
        if not re.fullmatch(r"\d{1,3}", number) or number in seen or not heading.startswith(f"附件 {number}："):
            continue
        seen.add(number)
        for node in doc.select("button, svg, script, style, iframe"):
            node.decompose()
        for node in doc.body.find_all(True):
            attrs, node.attrs = node.attrs, {}
            if node.name == "a" and (target := link(url, attrs.get("href"))):
                node["href"] = target
            elif node.name == "img" and re.match(r"data:image/(png|jpeg|webp|gif);base64,", attrs.get("src", "")):
                node["src"] = attrs["src"]
                node["alt"] = attrs.get("alt", "")
            elif node.name not in {"h2", "h3", "h4", "p", "div", "span", "figure", "strong", "sup", "br",
                                   "ul", "ol", "li", "table", "tr", "td", "th"}:
                node.unwrap()
        filename = clean_filename(f"附件{number} " + heading.split("：", 1)[1].replace("/", "／") + ".html")
        detail = (f'<!doctype html><meta charset="utf-8"><title>{escape(heading)}</title>'
                  '<style>body{max-width:54em;margin:2em auto;line-height:1.7}img{max-width:100%}</style>'
                  f'{doc.body.decode_contents()}<p><a href="{escape(url)}">赛事官网</a></p>')
        yield Original("policy_attachment", f"{url}#attachment-{number}", filename, detail.encode(), fetchable=False)


def professional_parts(url, raw, soup, event, attachment_selector):
    title, year, detail = event
    body = soup.select_one(r"div.lg\:col-span-9, div:has(> #intro), div:has(> #background)")
    if body is None or not text_of(body):
        info = detail.get("info")
        poster = public_file(info.get("contentImgUrl")) if isinstance(info, dict) else ""
        if not poster or not any(public_file(img.get("src")) == poster for img in soup.select("img[src]")):
            raise ValueError("专业赛详情页没有命中正文或海报")
        body = soup.new_tag("article")
        body.append(soup.new_tag("img", src=poster))
    closed = any(text_of(button) == "报名已结束" for button in soup.select("button"))
    body["data-registration-closed"] = "true" if closed else "false"
    # The event detail can publish a different window from the registration card in the overview.
    label = soup.find("span", string=re.compile(r"^\s*报名日期\s*$"))
    visible_dates = text_of(label.parent).removeprefix("报名日期").strip(" ：:") if label else ""
    if advertised := registration_time(visible_dates or detail.get("registrationTime")):
        heading = soup.new_tag("p", attrs={"data-startup-registration": advertised})
        heading.string = f"官网报名安排：{advertised}（{year}届）" if year not in advertised else f"官网报名安排：{advertised}"
        body.insert(0, heading)
    for key in ("templateUrl", "applicationTemplateFile", "commitmentTemplateFile", "bpTemplateFiles"):
        for target, name in template_files(detail.get(key)):
            body.append(soup.new_tag("a", href=target, title=name))
    originals = archived_originals(url, title, body, raw, attachment_selector)
    return title, body, "", (*originals, *topic_files(url, soup))
