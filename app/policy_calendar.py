"""Resolve public policy links without treating application periods as publication dates."""

import gzip
import json
import re
import zlib
from urllib.parse import unquote

from sqlalchemy import func, select

from .db import snapshots
from .policy_identity import CLOUD_POLICY_PREFIX, cloud_title_key

CALENDAR_PAGE = "https://shqyfw.h5yunban.cn/qyfwyl-v2/web/index.php#/pages/policy/policy"
CALENDAR_DETAIL_PREFIX = CALENDAR_PAGE.split("#")[0] + "#/pages/detail/detail?id="
CLOUD_MOBILE = "https://shpolicy.ssme.sh.gov.cn/ssme-mobile/#/knowLedge/all/details/"
CLOUD_DETAIL = re.compile(r"https://shpolicy\.ssme\.sh\.gov\.cn/(?:knowledge/#/detail2?|ssme-mobile/#/knowLedge/all/details)/([A-Za-z0-9-]+)")
MINISTRY_NOTICE = re.compile(r"https://zxkt\.mofcom\.gov\.cn/portal/news/view\?id=\d+")
CALENDAR_SOURCE = "企业服务云转载 · 企业服务月历"
OPC_URL = "https://sopc.xy-nova.com/"


def is_calendar_policy_link(url):
    if url == OPC_URL or CLOUD_DETAIL.fullmatch(url) or MINISTRY_NOTICE.fullmatch(url):
        return True
    return bool(re.fullmatch(
        r"https://(?:zwdt\.sh\.gov\.cn/qykj/shell_oc_policy_zq/policy/(?:policy|project)-detail"
        r"\?id=[0-9a-fA-F]+(?:&freeEnjoy=(?:true|false))?"
        r"|www\.ssme\.sh\.gov\.cn/public/product!activityDetail\.do\?productId=[0-9a-fA-F]+"
        r"|(?:(?:www\.)?[a-z0-9-]+\.sh\.gov\.cn|www\.shanghai\.gov\.cn|www\.sast\.gov\.cn|www\.shccio\.com)"
        r"/(?:[\w./-]+\.html(?:[?#][^\s<>]*)?|gwk/search/content/[\w-]+))", url))


def cloud_response(raw):
    payload = json.loads(raw)
    data = payload.get("data") if isinstance(payload, dict) else None
    info = data.get("respData") if isinstance(data, dict) else None
    if not isinstance(info, dict) or info.get("dataList") is not None and not isinstance(info["dataList"], list):
        raise ValueError("企业服务云响应格式有误")
    return info | {"dataList": info.get("dataList") or []}


def cached_cloud_pages(conn, api_url):
    pages = select(snapshots.c.content_gzip).where(
        snapshots.c.source_id == "shanghai_policies", snapshots.c.url == api_url,
        snapshots.c.http_status == 200).order_by(snapshots.c.last_seen_at.desc(), snapshots.c.id.desc())
    for compressed in conn.scalars(pages):
        try:
            yield cloud_response(gzip.decompress(compressed))["dataList"]
        except (ValueError, OSError, EOFError, zlib.error):
            continue


def cloud_detail_url(conn, api_url, url, title):
    """The feed code identifies a record, but only its document id opens the article."""
    version = conn.execute(select(func.count(), func.max(snapshots.c.id), func.max(snapshots.c.fetched_at)).where(
        snapshots.c.source_id == "shanghai_policies", snapshots.c.url == api_url, snapshots.c.http_status == 200)).one()
    # Keep just the identifiers for this database connection, never the decompressed policy bodies.
    key, links = conn.info.get("cloud_detail_links", (None, None))
    if key != (api_url, version):
        links = {}
        for items in cached_cloud_pages(conn, api_url):
            for item in items:
                if not isinstance(item, dict) or not item.get("code"):
                    continue
                doc_id = item.get("id")
                if not isinstance(doc_id, str) or not re.fullmatch(r"[A-Za-z0-9-]+", doc_id):
                    continue
                ref = (str(item["code"]), cloud_title_key(str(item.get("name") or item.get("title") or "")))
                if links.setdefault(ref, doc_id) != doc_id:
                    links[ref] = None
        conn.info["cloud_detail_links"] = (api_url, version), links
    doc_id = links.get((unquote(url.removeprefix(CLOUD_POLICY_PREFIX)), cloud_title_key(title)))
    return CLOUD_MOBILE + doc_id if doc_id else url


def calendar_notice(conn, api_url, title, start, end, target):
    """Only accept a unique cloud notice for the same original or the same dated call."""
    title = cloud_title_key(title)
    if len(title) < 6 or not start or not end or MINISTRY_NOTICE.fullmatch(target) or CLOUD_DETAIL.fullmatch(target):
        return None
    match = None
    for items in cached_cloud_pages(conn, api_url):
        for row in items:
            if (not isinstance(row, dict) or row.get("area") not in ("上海市", "普陀区")
                    or not isinstance(row.get("id"), str) or not re.fullmatch(r"[A-Za-z0-9-]+", row["id"])
                    or title not in cloud_title_key(str(row.get("name") or "")) or not row.get("content")):
                continue
            if target:
                if row.get("originalURL") != target:
                    continue
            else:
                if str(row.get("publishTime"))[:10] != start or not re.fullmatch(r"20\d\d-\d\d-\d\d", end):
                    continue
                year, month, day = end.split("-")
                if not re.search(rf"{year}年0?{int(month)}月0?{int(day)}日|{end}", str(row["content"])):
                    continue
            if match and match["id"] != row["id"]:
                return None
            match = match or row
    return match


def policy_source_url(row, *, db=None, conn=None):
    url = row.get("source_url") or ""
    values = row["values"]
    if row.get("source_id") != "shanghai_policies" or "@source_url" in (row.get("locked_fields") or ()):
        return url
    config = db.config.get("sources", {}).get("shanghai_policies", {}) if db and conn else {}
    api_url = config.get("ssme_cloud", {}).get("url")
    if api_url and url.startswith(CLOUD_POLICY_PREFIX) and values.get("政策名称"):
        return cloud_detail_url(conn, api_url, url, values["政策名称"])
    if values.get("来源") != CALENDAR_SOURCE:
        return url
    # Older section cards saved their link only in the summary.
    if url.startswith(CALENDAR_DETAIL_PREFIX) and url[len(CALENDAR_DETAIL_PREFIX):].isdigit():
        summary = values.get("政策摘要") or ""
        links = re.findall(r"^原文：(\S+)$", summary, re.M)
        if summary.startswith("政策申报") and len(links) == 1 and is_calendar_policy_link(links[0]):
            return links[0]
    if api_url and values.get("状态") == "月历卡片，原文待核对":
        notice = calendar_notice(conn, api_url, values.get("政策名称") or "", values.get("申报开始时间"),
                                 values.get("申报截止时间"), "" if url == CALENDAR_PAGE else url)
        if notice:
            return CLOUD_MOBILE + str(notice["id"])
    return url
