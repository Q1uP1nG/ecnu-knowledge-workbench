"""Public WeChat albums published by 上海产业政策服务."""

import json
import re
from datetime import datetime
from urllib.parse import parse_qs, urlencode, urlsplit
from zoneinfo import ZoneInfo

from sqlalchemy import select

from ..attachments import archive_matches, original_path
from ..db import attachments, digest, records
from ..policy_identity import INDUSTRY_ACCOUNT as ACCOUNT, cloud_title_key, wechat_article_url
from ..store import policy_attachment_missing
from .base import FetchError, clean

BIZ = "MzI2ODQxNTI1Mw=="
ENDPOINT = "https://mp.weixin.qq.com/mp/appmsgalbum"
SNAPSHOT_TYPE = "text/html; workbench=industry-wechat"
CATEGORY = re.compile(r"^(申报|政策)\s*[|｜丨:：]\s*(?=\S)")
OTHER_ZONE = re.compile(r"临港新片区|张江科学城|紫竹高新区|虹桥国际中央商务区")


def album_priority(name):
    # An article can also be cross-posted to a district or topic album.
    return {"上海市": 0, "普陀区": 1}.get(name, 2)


def page(raw, name, first):
    data = json.loads(raw)
    reply = data.get("getalbum_resp") if isinstance(data, dict) else None
    if not isinstance(reply, dict) or not isinstance(data.get("base_resp"), dict) or data["base_resp"].get("ret") != 0:
        raise ValueError("微信未返回公开合集，可能需要在客户端验证")
    info = reply.get("base_info") or {}
    if not isinstance(info, dict):
        raise ValueError("微信合集信息格式错误")
    if (first or "nickname" in info or "title" in info) and (info.get("nickname") != ACCOUNT or info.get("title") != name):
        raise ValueError("合集名称或公众号不匹配")
    rows = reply.get("article_list")
    more = str(reply.get("continue_flag"))
    if more not in {"0", "1"} or not isinstance(rows, list) or (not rows and (more == "1" or str(info.get("article_count")) != "0")):
        raise ValueError("未取得合集文章列表")
    return rows, more == "1"


def article(row):
    if not isinstance(row, dict) or not isinstance(row.get("url"), str) or not isinstance(row.get("title"), str):
        raise ValueError("缺少文章地址或标题")
    url = wechat_article_url(row["url"].replace("http://mp.weixin.qq.com/", "https://mp.weixin.qq.com/", 1))
    params = parse_qs(urlsplit(url).query)
    if not url or params.get("__biz") != [BIZ] or any(
            params.get(key) != [str(row[field])] or not str(row[field]).isdigit()
            for key, field in (("mid", "msgid"), ("idx", "itemidx"))):
        raise ValueError("合集文章地址与账号或文章编号不符")
    stamp = str(row["create_time"])
    if not re.fullmatch(r"[1-9]\d{9}", stamp):
        raise ValueError("文章发布时间无效")
    day = datetime.fromtimestamp(int(stamp), ZoneInfo("Asia/Shanghai")).date().isoformat()
    return url, clean(row["title"]), day


def short_link_identity(document):
    # The public /s/<token> and album links carry the same identifiers in WeChat's page metadata.
    for script in document.select("script:not([src])"):
        text = script.string or ""
        if "var biz" not in text:
            continue
        fields = dict(re.findall(r'\bvar (biz|mid|idx|sn)\s*=\s*"([\w=]+)"', text))
        if (fields.get("biz") == BIZ and fields.get("mid", "").isdigit() and fields.get("idx", "").isdigit()
                and re.fullmatch("[0-9a-f]{32}", fields.get("sn", ""))):
            return "https://mp.weixin.qq.com/s?" + urlencode(dict(__biz=BIZ, mid=fields["mid"], idx=fields["idx"], sn=fields["sn"]))
    return ""


def archived(ctx):
    if ctx.mode != "incremental":
        return {}
    table = records["policies"]
    query = select(attachments.c.identity, attachments.c.relative_path, attachments.c.sha256).join(
        table, table.c.id == attachments.c.record_id).where(
        attachments.c.kind == "policies", attachments.c.role == "page_html",
        attachments.c.identity.startswith("page_html:https://mp.weixin.qq.com/s?__biz=" + BIZ.rstrip("=")),
        attachments.c.fetch_status == "downloaded", ~table.c["values"]["状态"].as_string().startswith("待补全文"),
        ~policy_attachment_missing(table.c.id).correlate(table))
    with ctx.db.engine.connect() as conn:
        return {wechat_article_url(identity.removeprefix("page_html:"), include_checksum=False): (path, sha)
                for identity, path, sha in conn.execute(query)}


def candidate(collector, name, url, title, day):
    if not CATEGORY.match(title) or OTHER_ZONE.search(title) or not collector.in_scope(title, day):
        return ""
    key = wechat_article_url(url, include_checksum=False)
    if previous := collector.industry_posts.get(key):
        # Replay encounters the most recently fetched album first.
        if previous[1:] == (title, day) and album_priority(name) < album_priority(previous[0]):
            collector.industry_posts[key] = (name, title, day)
        return ""
    collector.industry_posts[key] = (name, title, day)
    return key


def articles(collector, albums):
    ctx = collector.ctx
    done = archived(ctx)
    limit = collector.options.get("policy_page_limit") or 100
    year = collector.config["collection_scope"]["from_year"]
    for name in sorted(albums, key=album_priority):
        album_id = albums[name]
        params = dict(action="getalbum", __biz=BIZ, album_id=album_id, count=10, f="json")
        cursors = set()
        queued = skipped = 0
        try:
            for index in range(limit):
                raw = collector.fetch(ENDPOINT, params=params, follow_redirects=False, cache_response=False)
                rows, more = page(raw, name, index == 0)
                address = ENDPOINT + "?" + urlencode(params)
                collector.snapshot(address, digest(["GET", address]), raw, "application/json", 200)
                older = True
                for row in rows:
                    try:
                        url, title, day = article(row)
                    except (KeyError, TypeError, ValueError, AttributeError) as exc:
                        older = False
                        ctx.failure(f"{ACCOUNT}《{name}》文章信息异常：{exc}", address)
                        continue
                    if int(day[:4]) < year:
                        continue
                    older = False
                    if not (key := candidate(collector, name, url, title, day)):
                        continue
                    if (saved := done.get(key)) and archive_matches(original_path(ctx.db, saved[0]), saved[1]):
                        skipped += 1
                        continue
                    queued += 1
                    yield url, day
                if older or not more:
                    break
                cursor = (str(rows[-1]["msgid"]), str(rows[-1]["itemidx"]))
                if cursor in cursors or not all(v.isdigit() for v in cursor):
                    raise ValueError("合集分页游标无效或重复")
                cursors.add(cursor)
                params.update(begin_msgid=cursor[0], begin_itemidx=cursor[1])
            else:
                ctx.partial = True
                ctx.log("info", f"{ACCOUNT}《{name}》达到 {limit} 页上限，后续未采集", address)
        except (FetchError, ValueError, KeyError, TypeError, AttributeError) as exc:
            ctx.failure(f"{ACCOUNT}《{name}》列表读取失败：{exc}", ENDPOINT)
        ctx.log("info", f"{ACCOUNT}《{name}》候选文章 {queued} 篇，复用已有归档 {skipped} 篇", ENDPOINT)


def replay_page(collector, url, raw):
    params = parse_qs(urlsplit(url).query)
    albums = collector.config.get("industry_wechat_albums", {})
    name = next((k for k, v in albums.items() if [v] == params.get("album_id")), "")
    if not name or params.get("__biz") != [BIZ]:
        return
    rows, _ = page(raw, name, "begin_msgid" not in params)
    for row in rows:
        try:
            target, title, day = article(row)
        except (KeyError, TypeError, ValueError, AttributeError):
            continue
        candidate(collector, name, target, title, day)


def clean_body(body):
    # WeChat uses section for both paragraphs and wrappers. Leave the archived HTML intact.
    for tag in body.select("section"):
        tag.name = "div"
    for node in body.select("p, div, center"):
        text = clean(node.get_text())
        if text in (ACCOUNT, ACCOUNT + "中心") or text.startswith(("项目申报办公室：", "*本文发布的政策内容由上海产业政策服务")):
            marker = node
            while node is not body:
                for sibling in list(node.next_siblings):
                    sibling.extract()
                node = node.parent
            marker.decompose()
            break


def summary_lines(title, lines):
    # A covering notice often precedes a second title and the actual measures.
    if title.startswith("政策") and any("印发给你们" in line for line in lines[:5]):
        subject = cloud_title_key(title).replace("的", "")
        for i, line in enumerate(lines[:20]):
            heading = cloud_title_key(line).replace("的", "")
            if len(heading) >= 8 and f"《{heading}》" in subject and i + 1 < len(lines):
                return lines[i + 1:]
    return lines
