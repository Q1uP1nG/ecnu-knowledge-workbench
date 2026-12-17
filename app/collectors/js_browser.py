"""Render public notices with network access scoped to the current site."""

from urllib.parse import urlsplit

import httpx

from ..network import NetworkBoundary, checked_addresses, private_networks_for
from ..policy_identity import wechat_article_url

PUBLIC_ASSETS = {
    "mp.weixin.qq.com": {"res.wx.qq.com", "res2.wx.qq.com", "mmbiz.qpic.cn", "mmbiz.qlogo.cn"},
    "startup-sh.cn": {"content.westartglobal.com"},
}
SITE_ALIASES = {"dipa.cn", "shpt.gov.cn", "startup-sh.cn"}
PAGE_TYPES = {"document", "stylesheet", "script", "xhr", "fetch"}
READ_POST = "https://www.startup-sh.cn/wic-pub/cms/pub/article/page"
STARTUP_SIGN_IN_PATHS = {
    "/wic-pub/oauth2/authorization/sso", "/sso/pub/oauth/authorize",
    "/wic-pub/login/oauth2/code/sso", "/cyds/sso-callback",
}


class StartupReturnError(ValueError):
    """The startup site did not return from its sign-in redirect."""


class DetailAddressMismatch(ValueError):
    """The browser finished on a different page."""


def _require_playwright():
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as exc:
        raise RuntimeError(
            "采集 JS 动态渲染页面需要安装 Playwright：请运行 "
            "`pip install playwright && playwright install chromium`"
        ) from exc
    return sync_playwright


def page_hosts(origin):
    host = origin.hostname or ""
    site = host.removeprefix("www.")
    sites = {site, "www." + site} if host.startswith("www.") or site in SITE_ALIASES else {host}
    return sites, sites | PUBLIC_ASSETS.get(site, set())


def allowed_url(target, origin, hosts):
    try:
        parsed = urlsplit(target)
        return (parsed.hostname in hosts and parsed.scheme in {"http", "https"}
                and (origin.scheme != "https" or parsed.scheme == "https")
                and parsed.username is None and parsed.port in {None, 443 if parsed.scheme == "https" else 80})
    except ValueError:
        return False


class JSBrowser:
    def __init__(self, config, timeout_ms=35000, wait_ms=1800):
        self.config = config
        self.timeout_ms = timeout_ms
        self.wait_ms = wait_ms
        self._pw = None
        self._browser = None
        self._context = None
        self._checked_hosts = set()

    def _ensure_open(self):
        if self._context is not None:
            return
        sync_playwright = _require_playwright()
        self._pw = sync_playwright().start()
        self._browser = self._pw.chromium.launch(headless=True, ignore_default_args=["--disable-popup-blocking"], args=[
            "--force-webrtc-ip-handling-policy=disable_non_proxied_udp",
        ])
        self._context = self._browser.new_context(user_agent=self.config["user_agent"], service_workers="block",
                                                  accept_downloads=False)

    def check_request(self, session, event, origin):
        request = event["request"]
        resource = event["resourceType"].lower()
        target, method = request["url"], request["method"]
        sites, assets = page_hosts(origin)
        hosts = sites if resource == "document" else assets
        method_allowed = method in {"GET", "HEAD"} or method == "POST" and target == READ_POST
        params = {"requestId": event["requestId"]}
        if resource in PAGE_TYPES and method_allowed and allowed_url(target, origin, hosts):
            parsed = urlsplit(target)
            host, port = parsed.hostname, 443 if parsed.scheme == "https" else 80
            if (host, port) not in self._checked_hosts:
                try:
                    if checked_addresses(host, port, private_networks_for(host, self.config)):
                        self._checked_hosts.add((host, port))
                except (NetworkBoundary, httpx.ConnectError):
                    pass
            if (host, port) in self._checked_hosts:
                session.send("Fetch.continueRequest", params)
                return
        session.send("Fetch.failRequest", params | {"errorReason": "BlockedByClient"})

    def fetch_html(self, url, *, capture=None):
        origin = urlsplit(url)
        self._ensure_open()
        page = self._context.new_page()
        closing = False

        try:
            # Playwright routes see only the first URL in a redirect chain.
            session = self._context.new_cdp_session(page)

            def route_request(event):
                if closing:
                    return
                try:
                    self.check_request(session, event, origin)
                except Exception:
                    if not closing:
                        raise

            session.on("Fetch.requestPaused", route_request)
            session.send("Fetch.enable", {"patterns": [{"urlPattern": "*", "requestStage": "Request"}]})
            try:
                response = page.goto(url, wait_until="domcontentloaded", timeout=self.timeout_ms)
            except Exception as exc:
                raise RuntimeError("浏览器未能加载公开页面") from exc
            if response is None or not response.ok:
                status = response.status if response else "无响应"
                raise ValueError(f"浏览器页面请求失败（{status}）")
            try:
                page.wait_for_load_state("networkidle", timeout=min(self.timeout_ms, 8000))
            except Exception:
                pass
            if self.wait_ms:
                page.wait_for_timeout(self.wait_ms)
            sites, _ = page_hosts(origin)

            def requested_page(target):
                if not allowed_url(target, origin, sites):
                    return False
                if article := wechat_article_url(url, include_checksum=False):
                    return wechat_article_url(target, include_checksum=False) == article
                final = urlsplit(target)
                return final.path.rstrip("/") == origin.path.rstrip("/") and final.query == origin.query

            current = page.url
            if (origin.hostname in {"startup-sh.cn", "www.startup-sh.cn"} and origin.path.startswith("/cyds/")
                    and allowed_url(current, origin, sites) and urlsplit(current).path in STARTUP_SIGN_IN_PATHS):
                # For anonymous visits, the public site briefly navigates away before restoring the detail URL.
                try:
                    page.wait_for_url(requested_page, wait_until="domcontentloaded", timeout=min(self.timeout_ms, 8000))
                except Exception as exc:
                    raise StartupReturnError("浏览器等待赛事官网返回原详情页失败") from exc
            if not requested_page(page.url):
                raise DetailAddressMismatch("浏览器详情页返回了其他地址")
            try:
                html = page.content()
            except Exception as exc:
                raise RuntimeError("浏览器页面渲染未完成") from exc
            if capture:
                html = capture(page, html)
                if not requested_page(page.url):
                    raise DetailAddressMismatch("浏览器详情页返回了其他地址")
            if len(html.encode("utf-8")) > self.config["max_response_bytes"]:
                raise ValueError("渲染后的浏览器页面超出大小上限")
            return html
        finally:
            closing = True
            page.close()

    def close(self):
        if self._context is not None:
            self._context.close()
            self._context = None
        if self._browser is not None:
            self._browser.close()
            self._browser = None
        if self._pw is not None:
            self._pw.stop()
            self._pw = None
        self._checked_hosts.clear()
