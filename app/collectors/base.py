import gzip
import hashlib
import json
import os
import random
import re
import time
import zlib
from abc import ABC, abstractmethod
from contextlib import closing, contextmanager
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit

import httpx
from ..network import GuardedClient
from bs4 import BeautifulSoup
from sqlalchemy import select
from sqlalchemy.dialects.sqlite import insert

from ..db import digest, now, request_refresh, snapshots
from ..network import CheckedHTTPTransport, NetworkBoundary, ReadBudget, ResponseTooLarge, host_allowed
from ..paper_evidence import AUTHORSHIP_SOURCES, faculty_snapshot_evidence, index_authorships, read_authorship_snapshot


def lens_cache_valid(raw):
    try:
        page = json.loads(raw)
        return (isinstance(page, dict) and isinstance(page.get("data"), list)
                and all(isinstance(item, dict) and item.get("lens_id") for item in page["data"]))
    except (ValueError, TypeError):
        return False


def public_url(url):
    parts = urlsplit(str(url))
    query = urlencode([(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True)
                       if k.lower() not in {"api_key", "mailto"}])
    return urlunsplit((parts.scheme, parts.netloc, parts.path, query, ""))


INVISIBLE = re.compile(r"[\u00ad\u200b-\u200f\u202a-\u202e\u2060\ufeff]")


def clean(text):
    return re.sub(r"\s+", " ", INVISIBLE.sub("", text or "")).strip()


def text_of(element):
    return clean(element.get_text(" ", strip=True)) if element else ""


def preferred(soup, selectors):
    return next((result for selector in selectors.split(",") if (result := soup.select_one(selector.strip()))), None)


def link(base, value, host=None):
    if not value:
        return ""
    try:
        target = urlsplit(urljoin(base, value))
    except ValueError:
        return ""
    if target.scheme not in {"http", "https"} or not target.hostname or target.username or target.password:
        return ""
    if host and target.hostname != host:
        return ""
    scheme = "https" if target.hostname in {"faculty.ecnu.edu.cn", "kjy.ecnu.edu.cn"} else target.scheme
    return urlunsplit((scheme, target.netloc, target.path or "/", target.query, ""))


class FetchError(RuntimeError):
    def __init__(self, message, status=None, *, connection_failed=False):
        super().__init__(message)
        self.status = status
        self.connection_failed = connection_failed


class BaseCollector(ABC):
    def __init__(self, context):
        self.ctx = context
        self.config = context.config
        self.options = context.options
        self.http = context.db.config["http"]
        self.host_times = {}
        self.upgraded_redirect_url = None

    def __enter__(self):
        proxy = (os.environ.get("KB_HTTP_PROXY") or self.http.get("proxy") or "").strip() or None
        use_env_proxy = os.environ.get("KB_USE_ENV_PROXY") == "1" or bool(self.http.get("use_env_proxy"))
        kwargs = {
            "headers": {"User-Agent": self.http["user_agent"], "Accept-Encoding": "gzip, deflate"},
            "timeout": self.http["timeout_seconds"],
            "trust_env": use_env_proxy and proxy is None,
        }
        if proxy:
            kwargs["proxy"] = proxy
        else:
            kwargs["transport"] = CheckedHTTPTransport(self.http)
            if use_env_proxy:
                from httpx._utils import get_environment_proxies
                kwargs["mounts"] = {pattern: httpx.HTTPTransport(proxy=value) if value else None
                                    for pattern, value in get_environment_proxies().items()}
        self.client = GuardedClient(**kwargs)
        return self

    def __exit__(self, *_):
        self.client.close()

    @contextmanager
    def response(self, request, *, follow_redirects, https_redirect_host=None, budget=None):
        hosts = self.http["source_hosts"].get(self.ctx.source_id, ())
        previous_scheme = request.url.scheme
        for _ in range(6):
            url = request.url
            valid_port = url.port is None or url.port == (443 if url.scheme == "https" else 80)
            if (url.scheme not in {"http", "https"} or previous_scheme == "https" and url.scheme != "https" or
                    url.userinfo or not valid_port or not host_allowed(url.host, hosts)):
                raise FetchError("采集请求地址超出来源允许范围")
            self.ctx.heartbeat()
            if budget is not None:
                request.extensions["timeout"] = budget.timeout(self.http["timeout_seconds"])
            opened = (budget.send(self.client, request, follow_redirects=False) if budget is not None else
                      self.client.send(request, stream=True, follow_redirects=False))
            with closing(opened) as response:
                if not follow_redirects or response.next_request is None:
                    yield response
                    return
                previous_scheme = url.scheme
                request = response.next_request
                target = request.url
                if (previous_scheme == "https" and target.scheme == "http"
                        and url.host == target.host == https_redirect_host
                        and not target.userinfo and target.port is None):
                    request.url = target.copy_with(scheme="https")
                    self.upgraded_redirect_url = public_url(request.url)
        raise FetchError("采集请求重定向次数过多")

    def fetch(self, url, *, params=None, data=None, json_body=None, headers=None, follow_redirects=True,
              cache_response=True, https_redirect_host=None, cache_if=None, require_body=False, fail_fast_connect=False):
        method = "GET" if data is None and json_body is None else "POST"
        host = urlsplit(url).netloc
        retries = self.http["retries"]
        for attempt in range(retries + 1):
            if https_redirect_host:
                self.upgraded_redirect_url = None
            self.ctx.heartbeat()
            delay = self.http["interval_seconds"] - (time.monotonic() - self.host_times.get(host, 0))
            if delay > 0:
                self.ctx.wait(delay)
            self.host_times[host] = time.monotonic()
            retry_after = 0
            try:
                budget = ReadBudget(self.http.get("total_timeout_seconds", 3 * self.http["timeout_seconds"]),
                                    self.http["max_response_bytes"], getattr(self.ctx, "check_cancelled", None))
                request = self.client.build_request(method, url, params=params, data=data, json=json_body, headers=headers)
                request_url = public_url(request.url)
                with self.response(request, follow_redirects=follow_redirects,
                                   https_redirect_host=https_redirect_host, budget=budget) as response:
                    self.response_url = public_url(response.url)
                    self.response_location = response.headers.get("location")
                    body = b"".join(budget.chunks(response))
                    content_type = response.headers.get("content-type", "")
                    if self.ctx.source_id == "ecnu_openalex_papers" and not response.is_success:
                        # The provider can echo the authenticated request. Retain only vetted diagnostics.
                        detail = "OpenAlex Daily Sync 权限不足" if response.status_code == 403 and b"daily sync" in body.lower() else ""
                        body = json.dumps({"message": detail}, ensure_ascii=False).encode()
                        content_type = "application/json"
                        self.response_url = request_url
                    empty = response.is_success and require_body and not body.strip()
                    if cache_response and not empty and (cache_if is None or not response.is_success or cache_if(body)):
                        request = [method, request_url, data]
                        if json_body is not None:
                            request.append(json_body)
                        self.snapshot(self.response_url, digest(request), body,
                                      content_type, response.status_code,
                                      request_url=request_url)
                    if response.is_success and not empty:
                        return body
                    status = response.status_code
                    hint = ""
                    if cache_response and "json" in content_type:
                        try:
                            payload = json.loads(body)
                            if isinstance(payload, dict):
                                hint = str(payload.get("message", payload.get("error", "")))[:240]
                        except ValueError:
                            pass
                    error = (FetchError("来源返回空响应体") if empty else
                             FetchError(f"HTTP {status}" + (f" · {hint}" if hint else ""), status))
                    if not empty and status not in {408, 425, 429, 500, 502, 503, 504}:
                        raise error
                    retry = response.headers.get("retry-after", "")
                    if retry.isdigit():
                        retry_after = int(retry)
                        if retry_after > 60:
                            raise error
            except (NetworkBoundary, ResponseTooLarge) as exc:
                raise FetchError(str(exc)) from None
            except httpx.RequestError as exc:
                connect_failure = isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout))
                error = FetchError(f"网络请求失败（{type(exc).__name__}）", connection_failed=connect_failure)
                if fail_fast_connect and connect_failure:
                    raise error from None
            if attempt == retries:
                raise error
            self.ctx.log("warning", f"{error}，准备第 {attempt + 1} 次重试", public_url(url))
            self.ctx.wait(max(retry_after, self.http["backoff_seconds"] * 2 ** attempt + random.random() * 0.2))
        raise AssertionError("unreachable")

    def snapshot(self, url, request_key, body, content_type, status, *, request_url=None):
        if self.ctx.dry_run:
            return
        stamp = now()
        fingerprint = hashlib.sha256(body).hexdigest()
        source_id = self.ctx.source_id
        compressed = gzip.compress(body)
        authorship = source_id in AUTHORSHIP_SOURCES and status == 200 and content_type.startswith("application/json")
        profile = source_id == "ecnu_faculty" and status == 200 and content_type.startswith("text/html")
        with self.ctx.db.write() as conn:
            self.ctx.active(conn)
            previous = None
            if profile:
                previous = conn.execute(select(snapshots.c.content_hash, snapshots.c.content_gzip).where(
                    snapshots.c.source_id == source_id, snapshots.c.request_key == request_key, snapshots.c.http_status == 200
                ).order_by(snapshots.c.last_seen_at.desc(), snapshots.c.id.desc()).limit(1)).first()
            stmt = insert(snapshots).values(source_id=source_id, url=url, request_key=request_key,
                request_url=request_url or url,
                content_hash=fingerprint, content_type=content_type, http_status=status,
                fetched_at=stamp, last_seen_at=stamp, content_gzip=compressed)
            snapshot_id = conn.scalar(stmt.on_conflict_do_update(
                index_elements=["source_id", "request_key", "content_hash"],
                set_={"last_seen_at": stamp, "request_url": request_url or url, "url": url}).returning(snapshots.c.id))
            if authorship and index_authorships(conn, source_id, stamp, snapshot_id,
                                                read_authorship_snapshot(source_id, compressed) or ()):
                request_refresh(conn)
            elif profile and (previous is None or previous.content_hash != fingerprint):
                try:
                    original = gzip.decompress(previous.content_gzip) if previous else b""
                except (OSError, EOFError, zlib.error):
                    original = b""
                if faculty_snapshot_evidence(original) != faculty_snapshot_evidence(body):
                    request_refresh(conn)

    def html(self, url):
        return BeautifulSoup(self.fetch(url), "lxml")

    def cached(self, content_type, *, with_request_url=False, cache_if=None, exclude=()):
        condition = snapshots.c.content_type.startswith(content_type)
        if exclude:
            condition &= snapshots.c.content_type.not_in(exclude)
        for row, raw in self._cached_responses(condition, cache_if):
            yield (row.url, row.request_url or row.url, raw) if with_request_url else (row.url, raw)

    def _cached_responses(self, condition, cache_if=None):
        query = select(snapshots.c.url, snapshots.c.request_url, snapshots.c.request_key,
                       snapshots.c.content_type, snapshots.c.content_gzip).where(
            snapshots.c.source_id == self.ctx.source_id, snapshots.c.http_status == 200, condition
        ).order_by(snapshots.c.last_seen_at.desc(), snapshots.c.id.desc())
        seen = set()
        with self.ctx.db.engine.connect() as conn:
            for row in conn.execute(query):
                if row.request_key in seen:
                    continue
                try:
                    raw = gzip.decompress(row.content_gzip)
                except (OSError, EOFError, zlib.error):
                    self.ctx.log("warning", "跳过无法解压的来源快照", row.url)
                    continue
                if cache_if is not None and not cache_if(raw):
                    self.ctx.log("warning", "跳过结构无效的来源快照", row.url)
                    continue
                seen.add(row.request_key)
                yield row, raw

    @abstractmethod
    def collect(self):
        """Collect a configured batch and write it through the run context."""
