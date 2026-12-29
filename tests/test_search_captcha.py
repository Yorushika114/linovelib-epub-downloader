"""站内搜索「搜索验证」图片验证码（通过后 30 分钟免验证）的回归测试（离线）。

覆盖：
  - 验证页解析（challenge / 图片 / 查询词）；
  - resolver 把验证页/5 秒频控页识别为可行动错误，而不是「未找到」；
  - RenderFetcher：无头遇验证码 → 换可见窗口等用户完成 → 保存会话状态（cookie）；
  - 同一状态在后续搜索中复用（不再弹验证）；
  - 5 秒频控页自动等待重试；
  - 精确书名 302 到详情页时仍合成候选（不丢 redirect 处理）。
"""

import json
import time
from pathlib import Path

import pytest

from linovelib import render as render_mod
from linovelib import resolver as resolver_mod
from linovelib.search_gate import (
    SearchAttemptsLocked,
    SearchVerificationRequired,
    is_search_gate,
    is_search_throttled,
    parse_search_gate,
    search_attempts_lock_message,
)

FIXTURES = Path(__file__).parent / "fixtures"
GATE_HTML = (FIXTURES / "search_captcha_page.html").read_text(encoding="utf-8")
GATE_ERROR_HTML = GATE_HTML.replace("搜索关键词：", "验证码错误或已过期，请重新输入。搜索关键词：")

RESULTS_HTML = """
<html><head><title>与败北女角太多了有关的小说_哔哩轻小说</title></head><body>
<div class="search-result-list clearfix">
  <div class="fl se-result-infos"><h2 class="tit"><a href="/novel/3095.html">败北女角太多了！</a></h2></div>
</div>
</body></html>
"""

THROTTLE_HTML = (
    "<html><head><title>出现错误！哔哩轻小说</title></head><body>"
    "<p>抱歉，两次搜索的间隔时间不得少于 5 秒</p></body></html>"
)

DETAIL_HTML = (
    '<!DOCTYPE html><html><head>'
    '<title>&lt;书名&gt; &amp; 副标题_作者作品_小学馆_哔哩轻小说</title>'
    '</head><body></body></html>'
)


# ---------------------------------------------------------------- 解析层

def test_parse_search_gate_extracts_form_fields_and_absolute_image_url():
    gate = parse_search_gate(GATE_HTML)
    assert gate is not None
    assert gate.challenge == "c139adb314c69fd2e92fdda28d539cdb"
    assert gate.searchkey == "败北女角太多了"
    assert gate.searchtype == "all"
    assert gate.image_url == (
        "https://www.linovelib.com/checkcode.php?scope=search&module=article"
        "&id=c139adb314c69fd2e92fdda28d539cdb"
    )
    assert is_search_gate(GATE_HTML) is True


def test_parse_search_gate_ignores_result_and_throttle_and_empty_pages():
    assert parse_search_gate(RESULTS_HTML) is None
    assert parse_search_gate(THROTTLE_HTML) is None
    assert parse_search_gate("") is None
    assert is_search_throttled(THROTTLE_HTML) is True
    assert is_search_throttled(RESULTS_HTML) is False


# ---------------------------------------------------------------- resolver

class _NoFallbackFetcher:
    """验证码/频控不是「查无此书」：不该再回落到站外引擎。"""

    def get_html(self, *args, **kwargs):
        raise AssertionError("站外兜底不应被调用")


class _CaptchaBrowser:
    def search_html(self, name):
        return GATE_HTML


class _ThrottleBrowser:
    def search_html(self, name):
        return THROTTLE_HTML


def test_resolver_reports_captcha_instead_of_not_found():
    with pytest.raises(resolver_mod.ResolveError) as ei:
        resolver_mod.search_hits("败北女角太多了", _NoFallbackFetcher(), browser=_CaptchaBrowser())
    msg = str(ei.value)
    assert "验证码" in msg and "30 分钟" in msg
    assert "未找到" not in msg


def test_resolver_reports_throttle_instead_of_not_found():
    with pytest.raises(resolver_mod.ResolveError) as ei:
        resolver_mod.search_hits("败北女角太多了", _NoFallbackFetcher(), browser=_ThrottleBrowser())
    assert "5 秒" in str(ei.value)


# ---------------------------------------------------------------- RenderFetcher（假 playwright）

class _FakeLocator:
    def __init__(self, page, selector):
        self.page = page
        self.selector = selector

    def screenshot(self, timeout=None):
        return b"FAKE-PNG"

    def focus(self, timeout=None):
        pass


class _FakePage:
    def __init__(self, browser):
        self.browser = browser
        self.pw = browser.pw
        self.url = "about:blank"
        self._current = ""
        self.closed = False
        self.front = False
        self.filled = None
        self.submitted = 0
        self._pending_results = False

    def set_default_timeout(self, timeout):
        pass

    def goto(self, url, wait_until=None, timeout=None):
        if self.closed:
            raise RuntimeError("Target page, context or browser has been closed")
        self.url = url
        if "/S6/" in url:
            self._current = self.pw.search_handler(self, self.browser)
        elif url.rstrip("/") == "https://www.linovelib.com":
            self._current = "<html><title>home</title></html>"
        else:
            self._current = "<html></html>"

    def content(self):
        if self.closed:
            raise RuntimeError("Target page, context or browser has been closed")
        return self._current

    def wait_for_selector(self, selector, timeout=None):
        # 模拟验证通过后先返回中间页、前端异步渲染结果列表的情况。
        if self._pending_results and "search-result-list" not in self._current:
            self._current = RESULTS_HTML
            self._pending_results = False
        if "search-result-list" not in self._current:
            raise TimeoutError("selector not found")

    def wait_for_load_state(self, state, timeout=None):
        pass

    def bring_to_front(self):
        self.front = True

    def wait_for_timeout(self, ms):
        if not self.browser.headless and self.pw.on_wait is not None:
            self.pw.on_wait(self)

    def is_closed(self):
        return self.closed

    # —— 自动 OCR 用的页面交互 ——
    def locator(self, selector):
        return _FakeLocator(self, selector)

    def fill(self, selector, value, timeout=None):
        if selector == "#search_code":
            self.filled = value

    def click(self, selector, timeout=None):
        if selector == "#refresh-code":
            self.pw.refresh_clicks = getattr(self.pw, "refresh_clicks", 0) + 1
        elif selector == "button[type=submit]":
            self.submitted += 1
            expected = getattr(self.pw, "expected_code", None)
            if expected is not None and self.filled == expected:
                if getattr(self.pw, "delayed_results", False):
                    # 验证页消失但结果尚未渲染：先给一个没有结果列表的中间页。
                    self._current = "<html><title>搜索</title><body>正在加载…</body></html>"
                    self._pending_results = True
                else:
                    self._current = RESULTS_HTML
            else:
                self._current = GATE_ERROR_HTML


class _FakeContext:
    def __init__(self, browser, kwargs):
        self.browser = browser
        self.kwargs = kwargs
        self.page = _FakePage(browser)

    def set_default_timeout(self, timeout):
        pass

    def new_page(self):
        return self.page

    def storage_state(self, path=None):
        state = {
            "cookies": [{
                "name": "jieqiSearchVerified_article",
                "value": "verified-token",
                "domain": "www.linovelib.com",
                "path": "/",
                "expires": time.time() + 1800,
                "httpOnly": True,
                "secure": True,
                "sameSite": "Lax",
            }],
            "origins": [],
        }
        if path:
            Path(path).write_text(json.dumps(state), encoding="utf-8")
        return state


class _FakeBrowser:
    def __init__(self, pw, headless):
        self.pw = pw
        self.headless = headless
        self.closed = False
        self.contexts = []

    def new_context(self, **kwargs):
        ctx = _FakeContext(self, kwargs)
        self.contexts.append(ctx)
        return ctx

    def close(self):
        self.closed = True
        for ctx in self.contexts:
            ctx.page.closed = True


class _FakeChromium:
    def __init__(self, pw):
        self.pw = pw

    def launch(self, channel=None, headless=None, **kwargs):
        self.pw.launches.append(headless)
        browser = _FakeBrowser(self.pw, headless)
        self.pw.browsers.append(browser)
        return browser


class _FakePlaywright:
    def __init__(self, search_handler=None, on_wait=None):
        self.launches = []
        self.browsers = []
        self.search_visits = 0
        self.search_handler = search_handler or (lambda page, browser: RESULTS_HTML)
        self.on_wait = on_wait
        self.chromium = _FakeChromium(self)
        self.stopped = False

    def start(self):
        return self

    def stop(self):
        self.stopped = True


@pytest.fixture
def install_fake_playwright(monkeypatch):
    def _install(pw):
        monkeypatch.setattr("playwright.sync_api.sync_playwright", lambda: pw)
        return pw
    return _install


def test_auto_ocr_solves_search_captcha_headless_without_visible_window(
        install_fake_playwright, tmp_path, monkeypatch, capsys):
    pw = _FakePlaywright(search_handler=lambda page, browser: GATE_HTML)
    pw.expected_code = "9642"
    install_fake_playwright(pw)
    seen_images = []

    def fake_solve(png):
        seen_images.append(png)
        return "9642"

    monkeypatch.setattr("linovelib.captcha_solver.solve_captcha", fake_solve)
    state_path = tmp_path / "state.json"
    fetcher = render_mod.RenderFetcher(headless=True, state_path=state_path, captcha_timeout=10)
    try:
        html = fetcher.search_html("无职转生")
    finally:
        fetcher.close()

    assert "search-result-list" in html
    assert pw.launches == [True], "自动识别成功时不应再弹可见窗口"
    assert seen_images == [b"FAKE-PNG"]
    page = pw.browsers[0].contexts[0].page
    assert page.filled == "9642" and page.submitted == 1
    err = capsys.readouterr().err
    assert "本地 OCR 第 1/4 次：9642" in err
    assert "已打开 Edge 窗口" not in err
    saved = json.loads(state_path.read_text(encoding="utf-8"))
    assert any(c["name"] == "jieqiSearchVerified_article" for c in saved["cookies"])


def test_auto_ocr_retries_with_refreshed_image_after_wrong_code(
        install_fake_playwright, tmp_path, monkeypatch, capsys):
    pw = _FakePlaywright(search_handler=lambda page, browser: GATE_HTML)
    pw.expected_code = "1111"
    install_fake_playwright(pw)
    answers = iter(["9642", "1111"])
    monkeypatch.setattr("linovelib.captcha_solver.solve_captcha", lambda png: next(answers))
    fetcher = render_mod.RenderFetcher(headless=True, state_path=tmp_path / "state.json", captcha_timeout=10)
    try:
        html = fetcher.search_html("无职转生")
    finally:
        fetcher.close()

    assert "search-result-list" in html
    assert pw.launches == [True]
    page = pw.browsers[0].contexts[0].page
    assert page.submitted == 2, "第一次提交错误后应刷新图片并再试一次"
    assert pw.refresh_clicks >= 1
    err = capsys.readouterr().err
    assert "第 2/4 次：1111" in err


def test_auto_ocr_waits_for_async_results_after_gate_disappears(
        install_fake_playwright, tmp_path, monkeypatch):
    """验证通过后页面先闪现无结果列表的中间态，必须等结果渲染完再返回，不能返回 0 条。"""
    pw = _FakePlaywright(search_handler=lambda page, browser: GATE_HTML)
    pw.expected_code = "9642"
    pw.delayed_results = True
    install_fake_playwright(pw)
    monkeypatch.setattr("linovelib.captcha_solver.solve_captcha", lambda png: "9642")
    fetcher = render_mod.RenderFetcher(headless=True, state_path=tmp_path / "state.json", captcha_timeout=10)
    try:
        html = fetcher.search_html("无职转生")
    finally:
        fetcher.close()
    assert "search-result-list" in html
    assert "search_hit_count" not in html
    hits = resolver_mod._parse_search_results(html)
    assert hits and all(h.id for h in hits)
    assert pw.launches == [True]


def test_auto_ocr_invalid_result_is_skipped_without_submitting(
        install_fake_playwright, tmp_path, monkeypatch):
    pw = _FakePlaywright(search_handler=lambda page, browser: GATE_HTML)
    pw.expected_code = "9642"
    install_fake_playwright(pw)
    answers = iter([None, "9642"])
    monkeypatch.setattr("linovelib.captcha_solver.solve_captcha", lambda png: next(answers))
    fetcher = render_mod.RenderFetcher(headless=True, state_path=tmp_path / "state.json", captcha_timeout=10)
    try:
        html = fetcher.search_html("无职转生")
    finally:
        fetcher.close()
    assert "search-result-list" in html
    page = pw.browsers[0].contexts[0].page
    assert page.submitted == 1
    assert pw.refresh_clicks >= 1


def test_captcha_falls_back_to_visible_browser_and_saves_session_state(
        install_fake_playwright, tmp_path, capsys):
    pw = _FakePlaywright()

    def handler(page, browser):
        if browser.headless:
            return GATE_HTML
        return GATE_HTML

    solved = {"polls": 0}

    def on_wait(page):
        # 模拟用户在可见页面里输入验证码并点击「验证并搜索」，两次轮询后落到结果页。
        solved["polls"] += 1
        if solved["polls"] >= 2:
            page._current = RESULTS_HTML

    pw.search_handler = handler
    pw.on_wait = on_wait
    install_fake_playwright(pw)

    state_path = tmp_path / "session" / "state.json"
    fetcher = render_mod.RenderFetcher(headless=True, state_path=state_path, captcha_timeout=10)
    try:
        html = fetcher.search_html("败北女角太多了")
    finally:
        fetcher.close()

    assert "search-result-list" in html
    assert pw.launches == [True, False]          # 无头拿不到 → 换可见窗口
    headed_page = pw.browsers[1].contexts[0].page
    assert headed_page.front is True             # 可见窗口被置前，用户能看到验证码
    assert solved["polls"] == 2
    err = capsys.readouterr().err
    assert "搜索验证" in err and "输入验证码" in err

    saved = json.loads(state_path.read_text(encoding="utf-8"))
    cookies = {c["name"]: c for c in saved["cookies"]}
    assert "jieqiSearchVerified_article" in cookies
    assert cookies["jieqiSearchVerified_article"]["httpOnly"] is True
    assert pw.browsers[0].closed is True
    assert pw.stopped is True


def test_verified_state_is_reused_by_next_search_without_captcha(install_fake_playwright, tmp_path):
    # 第一次：完成验证并保存状态
    pw1 = _FakePlaywright(search_handler=lambda page, browser: GATE_HTML)
    pw1.on_wait = lambda page: setattr(page, "_current", RESULTS_HTML)
    install_fake_playwright(pw1)
    state_path = tmp_path / "state.json"
    f1 = render_mod.RenderFetcher(headless=True, state_path=state_path, captcha_timeout=10)
    try:
        assert "search-result-list" in f1.search_html("败北女角太多了")
    finally:
        f1.close()
    assert pw1.launches == [True, False]
    assert state_path.is_file()

    # 第二次（新进程等价）：无头上下文加载了状态，站点直接返回结果页，不再升级到可见窗口。
    pw2 = _FakePlaywright(search_handler=lambda page, browser: RESULTS_HTML)
    install_fake_playwright(pw2)
    f2 = render_mod.RenderFetcher(headless=True, state_path=state_path, captcha_timeout=10)
    try:
        html = f2.search_html("败北女角太多了")
    finally:
        f2.close()
    assert "search-result-list" in html
    assert pw2.launches == [True]
    assert "storage_state" in pw2.browsers[0].contexts[0].kwargs
    loaded = pw2.browsers[0].contexts[0].kwargs["storage_state"]
    assert any(c["name"] == "jieqiSearchVerified_article" for c in loaded["cookies"])


def test_non_interactive_mode_raises_clear_error_instead_of_empty_results(
        install_fake_playwright, tmp_path):
    pw = install_fake_playwright(_FakePlaywright(search_handler=lambda page, browser: GATE_HTML))
    fetcher = render_mod.RenderFetcher(
        headless=True, state_path=tmp_path / "state.json",
        allow_interactive_captcha=False, captcha_timeout=1)
    with pytest.raises(SearchVerificationRequired) as ei:
        fetcher.search_html("败北女角太多了")
    assert "验证码" in str(ei.value) and "30 分钟" in str(ei.value)
    assert pw.launches == [True]
    fetcher.close()


def test_throttle_page_waits_five_seconds_and_retries(install_fake_playwright, tmp_path, monkeypatch):
    calls = {"n": 0}

    def handler(page, browser):
        calls["n"] += 1
        return THROTTLE_HTML if calls["n"] == 1 else RESULTS_HTML

    pw = install_fake_playwright(_FakePlaywright(search_handler=handler))
    slept = []
    monkeypatch.setattr(render_mod.time, "sleep", lambda s: slept.append(s))
    fetcher = render_mod.RenderFetcher(headless=True, state_path=tmp_path / "state.json")
    try:
        html = fetcher.search_html("败北女角太多了")
    finally:
        fetcher.close()
    assert "search-result-list" in html
    assert calls["n"] == 2
    assert slept == [5.3]
    assert pw.launches == [True]


def test_exact_title_redirect_to_detail_page_still_yields_a_candidate(install_fake_playwright, tmp_path):
    def handler(page, browser):
        page.url = "https://www.linovelib.com/novel/3095.html"
        return DETAIL_HTML

    install_fake_playwright(_FakePlaywright(search_handler=handler))
    fetcher = render_mod.RenderFetcher(headless=True, state_path=tmp_path / "state.json")
    try:
        html = fetcher.search_html("败北女角太多了")
    finally:
        fetcher.close()
    hits = resolver_mod._parse_search_results(html)
    assert [(h.id, h.title) for h in hits] == [("3095", "<书名> & 副标题")]


def test_load_saved_state_drops_expired_cookies(tmp_path):
    path = tmp_path / "state.json"
    now = time.time()
    path.write_text(json.dumps({
        "cookies": [
            {"name": "expired", "value": "x", "expires": now - 10},
            {"name": "valid", "value": "y", "expires": now + 600},
            {"name": "session", "value": "z", "expires": -1},
        ],
        "origins": [],
    }), encoding="utf-8")
    state = render_mod.load_saved_state(path)
    assert [c["name"] for c in state["cookies"]] == ["valid", "session"]
    assert render_mod.load_saved_state(tmp_path / "missing.json") is None
    (tmp_path / "broken.json").write_text("{not json", encoding="utf-8")
    assert render_mod.load_saved_state(tmp_path / "broken.json") is None


def test_wpf_resolve_timeout_covers_manual_captcha_window():
    cs = (Path(__file__).parents[1] / "wpf" / "LinovelibDesktop" / "Services"
          / "DownloaderBridge.cs").read_text(encoding="utf-8")
    assert "ResolveModeTimeoutSeconds = 260" in cs
    assert 'mode is "--resolve" or "--resolve-comic"' in cs
    assert "TimeSpan.FromSeconds(timeoutSeconds)" in cs


LOCK_HTML = """<!DOCTYPE html><html><head><meta charset="utf-8"><title>搜索验证</title></head>
<body><main><h1>搜索验证</h1>
<p>请输入图片中的验证码，通过后 30 分钟内搜索免验证。</p>
<p class="error" role="alert">验证码尝试次数过多，请 5 分钟后重试。</p>
</main></body></html>"""


def test_attempt_lock_page_is_detected_as_explicit_lock_not_empty_result():
    msg = search_attempts_lock_message(LOCK_HTML)
    assert msg and "尝试次数过多" in msg and "5 分钟" in msg
    assert "不是「查无此书」" in msg and "1667" in msg
    assert search_attempts_lock_message(GATE_HTML) is None
    assert search_attempts_lock_message(RESULTS_HTML) is None


def test_render_search_raises_explicit_lock_error_instead_of_zero_hits(
        install_fake_playwright, tmp_path):
    pw = _FakePlaywright(search_handler=lambda page, browser: LOCK_HTML)
    install_fake_playwright(pw)
    fetcher = render_mod.RenderFetcher(headless=True, state_path=tmp_path / "state.json", captcha_timeout=5)
    try:
        with pytest.raises(SearchAttemptsLocked) as ei:
            fetcher.search_html("刀剑神域")
    finally:
        fetcher.close()
    assert "验证码尝试次数过多" in str(ei.value)
    assert pw.launches == [True], "临时锁定页不应触发 OCR 提交或弹窗"
