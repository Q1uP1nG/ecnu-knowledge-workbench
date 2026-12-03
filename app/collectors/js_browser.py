"""Playwright headless browser helper for JS-rendered policy pages."""

from contextlib import contextmanager


def _require_playwright():
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as exc:
        raise RuntimeError(
            "采集 JS 动态渲染页面需要安装 Playwright：请运行 "
            "`pip install playwright && playwright install chromium`"
        ) from exc
    return sync_playwright


class JSBrowser:
    def __init__(self, user_agent="", timeout_ms=35000, wait_ms=1800):
        self.user_agent = user_agent
        self.timeout_ms = timeout_ms
        self.wait_ms = wait_ms
        self._pw = None
        self._browser = None
        self._context = None

    def _ensure_open(self):
        if self._context is not None:
            return
        sync_playwright = _require_playwright()
        self._pw = sync_playwright().start()
        self._browser = self._pw.chromium.launch(headless=True)
        kwargs = {}
        if self.user_agent:
            kwargs["user_agent"] = self.user_agent
        self._context = self._browser.new_context(**kwargs)

    def fetch_html(self, url):
        self._ensure_open()
        page = self._context.new_page()
        try:
            try:
                page.goto(url, wait_until="domcontentloaded", timeout=self.timeout_ms)
            except Exception:
                html = page.content()
                if len(html) > 500:
                    return html
                raise
            try:
                page.wait_for_load_state("networkidle", timeout=min(self.timeout_ms, 8000))
            except Exception:
                pass
            if self.wait_ms:
                page.wait_for_timeout(self.wait_ms)
            return page.content()
        finally:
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


@contextmanager
def open_js_browser(user_agent="", timeout_ms=35000, wait_ms=1800):
    browser = JSBrowser(user_agent=user_agent, timeout_ms=timeout_ms, wait_ms=wait_ms)
    try:
        yield browser
    finally:
        browser.close()
