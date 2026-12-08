import gzip
import hashlib
import os
import random
import re
import time
from abc import ABC, abstractmethod
from contextlib import closing, contextmanager
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit

import httpx
from bs4 import BeautifulSoup
from sqlalchemy import select
from sqlalchemy.dialects.sqlite import insert

from ..db import digest, now, snapshots
from ..network import CheckedHTTPTransport, NetworkBoundary, ReadBudget, ResponseTooLarge, host_allowed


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
    target = urlsplit(urljoin(base, value))
    if target.scheme not in {"http", "https"} or not target.hostname or target.username or target.password:
        return ""
    if host and target.hostname != host:
        return ""
    scheme = "https" if target.hostname in {"faculty.ecnu.edu.cn", "kjy.ecnu.edu.cn"} else target.scheme
    return urlunsplit((scheme, target.netloc, target.path or "/", target.query, ""))


class FetchError(RuntimeError):
    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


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
        elif not use_env_proxy:
            kwargs["transport"] = CheckedHTTPTransport(self.http)
        self.client = httpx.Client(**kwargs)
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
            with closing(self.client.send(request, stream=True, follow_redirects=False)) as response:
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
              cache_response=True, https_redirect_host=None, cache_if=None):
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
                    if cache_response and (cache_if is None or not response.is_success or cache_if(body)):
                        request = [method, request_url, data]
                        if json_body is not None:
                            request.append(json_body)
                        self.snapshot(self.response_url, digest(request), body,
                                      response.headers.get("content-type", ""), response.status_code,
                                      request_url=request_url)
                    if response.is_success:
                        return body
                    status = response.status_code
                    hint = ""
                    if cache_response and "json" in response.headers.get("content-type", ""):
                        try:
                            import json
                            payload = json.loads(body)
                            if isinstance(payload, dict):
                                hint = str(payload.get("message", payload.get("error", "")))[:240]
                        except ValueError:
                            pass
                    error = FetchError(f"HTTP {status}" + (f" · {hint}" if hint else ""), status)
                    if status not in {408, 425, 429, 500, 502, 503, 504}:
                        raise error
                    retry = response.headers.get("retry-after", "")
                    if retry.isdigit():
                        retry_after = int(retry)
                        if retry_after > 60:
                            raise error
            except (NetworkBoundary, ResponseTooLarge) as exc:
                raise FetchError(str(exc)) from None
            except httpx.RequestError as exc:
                error = FetchError(f"网络请求失败（{type(exc).__name__}）")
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
        with self.ctx.db.write() as conn:
            self.ctx.active(conn)
            stmt = insert(snapshots).values(source_id=self.ctx.source_id, url=url, request_key=request_key,
                request_url=request_url or url,
                content_hash=fingerprint, content_type=content_type, http_status=status,
                fetched_at=stamp, last_seen_at=stamp, content_gzip=gzip.compress(body))
            conn.execute(stmt.on_conflict_do_update(
                index_elements=["source_id", "request_key", "content_hash"],
                set_={"last_seen_at": stamp, "request_url": request_url or url, "url": url}))

    def html(self, url):
        return BeautifulSoup(self.fetch(url), "lxml")

    def cached(self, content_type, *, with_request_url=False):
        query = select(snapshots.c.url, snapshots.c.request_url, snapshots.c.request_key, snapshots.c.content_gzip).where(
            snapshots.c.source_id == self.ctx.source_id, snapshots.c.http_status == 200,
            snapshots.c.content_type.startswith(content_type)).order_by(snapshots.c.last_seen_at.desc(), snapshots.c.id.desc())
        seen = set()
        with self.ctx.db.engine.connect() as conn:
            for url, request_url, key, compressed in conn.execute(query):
                if key not in seen:
                    seen.add(key)
                    raw = gzip.decompress(compressed)
                    yield (url, request_url or url, raw) if with_request_url else (url, raw)

    @abstractmethod
    def collect(self):
        """Collect a configured batch and write it through the run context."""
