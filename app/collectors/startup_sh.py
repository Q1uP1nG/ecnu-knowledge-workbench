import json
import re

from .base import clean, link, text_of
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
        for item in value.values():
            yield from template_files(item)
    elif isinstance(value, list):
        for item in value:
            yield from template_files(item)
    elif target := public_file(value):
        yield target


def registration_time(value):
    if not isinstance(value, str):
        return ""
    value = re.sub(r"(?<!\d)(20\d{2})\.(?=\d{1,2}\.)", r"\1年", value)
    return re.sub(r"(?<!\d)(\d{1,2})\.(\d{1,2})(?!\d)", r"\1月\2日", clean(value))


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
    for key in ("templateUrl", "applicationTemplateFile"):
        for target in dict.fromkeys(template_files(detail.get(key))):
            body.append(soup.new_tag("a", href=target))
    originals = archived_originals(url, title, body, raw, attachment_selector)
    return title, body, "", originals
