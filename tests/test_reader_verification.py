"""「人机阅读验证」（章节页图片验证码）的回归测试（离线，假 playwright / 假 HTTP）。

覆盖：
  - 两类验证页的区分（搜索验证 vs 人机阅读验证）；
  - Fetcher.get_html 识别阅读验证页 → 交互验证 → 带 UA+cookie 重试同一 URL；
  - 通行 cookie 与 UA 绑定：页面请求带验证时的 UA+Cookie，图片请求不带；
  - 会话文件过期/损坏处理；
  - reader_auth.obtain_reader_verification 的可见窗口流程（假 Playwright）。
"""

import time
from pathlib import Path

import pytest

from linovelib import fetcher as fetcher_mod
from linovelib import reader_auth
from linovelib.reader_auth import ReaderVerificationRequired, load_reader_session, save_reader_session
from linovelib.search_gate import (
    is_reader_gate,
    is_search_gate,
    parse_reader_gate,
    parse_search_gate,
)

FIXTURES = Path(__file__).parent / "fixtures"
GATE_HTML = (FIXTURES / "reader_captcha_page.html").read_text(encoding="utf-8")
SEARCH_GATE_HTML = (FIXTURES / "search_captcha_page.html").read_text(encoding="utf-8")
CHAPTER_HTML = (
    '<html><head><title>后记_哔哩轻小说</title></head><body>'
    '<div id="TextContent"><p>第一段正文。</p><p>第二段正文。</p></div></body></html>'
)
URL = "https://www.linovelib.com/novel/3095/186468.html"


class _Resp:
    def __init__(self, text):
        self.text = text
        self.status_code = 200
        self.headers = {}
        self.content = text.encode("utf-8")

    def raise_for_status(self):
        pass


# ---------------------------------------------------------------- 解析分类

def test_reader_and_search_gates_are_classified_separately():
    rg = parse_reader_gate(GATE_HTML)
    assert rg is not None
    assert rg.kind == "reader"
    assert rg.challenge == "5e6cfbd9d7260789268d5aa59e6b4981"
    assert rg.searchkey == ""
    assert "module=reader" in rg.image_url
    assert is_reader_gate(GATE_HTML) is True
    assert parse_search_gate(GATE_HTML) is None

    assert parse_reader_gate(SEARCH_GATE_HTML) is None
    sg = parse_search_gate(SEARCH_GATE_HTML)
    assert sg is not None and sg.kind == "search"
    assert is_search_gate(SEARCH_GATE_HTML) is True

    assert is_reader_gate(CHAPTER_HTML) is False
    assert parse_reader_gate(CHAPTER_HTML) is None
    assert parse_reader_gate("") is None


# ---------------------------------------------------------------- Fetcher 自动验证后重试

def test_get_html_solves_reader_gate_once_and_retries_with_bound_ua_and_cookie(monkeypatch, tmp_path):
    state = tmp_path / "reader_session.json"
    calls = []
    obtained = []

    def fake_request(method, url, timeout=None, headers=None, **kwargs):
        headers = headers or {}
        calls.append(dict(headers))
        if len(calls) == 1:
            # 首次：普通浏览器头、无通行 cookie → 站点返回阅读验证页
            assert headers.get("User-Agent") == fetcher_mod.CHROME_UA
            assert "Cookie" not in headers
            return _Resp(GATE_HTML)
        # 验证后：必须同时带上验证时的 UA 与 jieqiReaderVerified cookie
        assert headers.get("User-Agent") == "VerifyEdgeUA/159.0"
        assert headers.get("Cookie") == "jieqiReaderVerified=rtok123"
        return _Resp(CHAPTER_HTML)

    def fake_obtain(url, timeout=None, state_path=None, channel="msedge"):
        obtained.append(url)
        session = {"ua": "VerifyEdgeUA/159.0", "cookie": "rtok123",
                   "expires": time.time() + 86400, "saved_at": time.time()}
        save_reader_session(session, state_path)
        return session

    monkeypatch.setattr(fetcher_mod.requests, "request", fake_request)
    monkeypatch.setattr(fetcher_mod, "obtain_reader_verification", fake_obtain)
    f = fetcher_mod.Fetcher(delay=0, retries=1, timeout=5, reader_state_path=state)
    html = f.get_html(URL)
    assert "第一段正文" in html
    assert len(calls) == 2
    assert obtained == [URL]
    saved = load_reader_session(state)
    assert saved["ua"] == "VerifyEdgeUA/159.0" and saved["cookie"] == "rtok123"


def test_get_html_raises_if_still_gated_after_verification(monkeypatch, tmp_path):
    state = tmp_path / "reader_session.json"
    calls = []

    def fake_request(method, url, timeout=None, headers=None, **kwargs):
        calls.append(dict(headers or {}))
        return _Resp(GATE_HTML)

    def fake_obtain(url, timeout=None, state_path=None, channel="msedge"):
        session = {"ua": "VerifyEdgeUA/159.0", "cookie": "rtok123",
                   "expires": time.time() + 86400}
        save_reader_session(session, state_path)
        return session

    monkeypatch.setattr(fetcher_mod.requests, "request", fake_request)
    monkeypatch.setattr(fetcher_mod, "obtain_reader_verification", fake_obtain)
    f = fetcher_mod.Fetcher(delay=0, retries=1, timeout=5, reader_state_path=state)
    with pytest.raises(ReaderVerificationRequired) as ei:
        f.get_html(URL)
    assert "仍返回验证码页" in str(ei.value)
    assert len(calls) == 2


def test_get_html_without_interaction_raises_instead_of_retrying_into_empty(monkeypatch, tmp_path):
    calls = []

    def fake_request(method, url, timeout=None, headers=None, **kwargs):
        calls.append(dict(headers or {}))
        return _Resp(GATE_HTML)

    def must_not_obtain(*args, **kwargs):
        raise AssertionError("未开启交互验证时不应弹窗/开浏览器")

    monkeypatch.setattr(fetcher_mod.requests, "request", fake_request)
    monkeypatch.setattr(fetcher_mod, "obtain_reader_verification", must_not_obtain)
    f = fetcher_mod.Fetcher(delay=0, retries=3, timeout=5, reader_state_path=tmp_path / "none.json",
                            allow_reader_verification=False)
    with pytest.raises(ReaderVerificationRequired) as ei:
        f.get_html(URL)
    assert "人机阅读验证" in str(ei.value)
    assert len(calls) == 1, "验证页是 200 页面，get 本身不该把它当网络错误重试"


def test_declined_reader_verification_does_not_reopen_window_for_next_chapter(monkeypatch, tmp_path):
    calls = []
    obtain_calls = []

    def fake_request(method, url, timeout=None, headers=None, **kwargs):
        calls.append(dict(headers or {}))
        return _Resp(GATE_HTML)

    def failing_obtain(*args, **kwargs):
        obtain_calls.append(1)
        raise ReaderVerificationRequired("验证窗口已关闭，验证未完成；请重新下载。")

    monkeypatch.setattr(fetcher_mod.requests, "request", fake_request)
    monkeypatch.setattr(fetcher_mod, "obtain_reader_verification", failing_obtain)
    f = fetcher_mod.Fetcher(delay=0, retries=1, timeout=5, reader_state_path=tmp_path / "none.json")
    with pytest.raises(ReaderVerificationRequired):
        f.get_html(URL)
    with pytest.raises(ReaderVerificationRequired) as ei:
        f.get_html(URL)
    assert len(obtain_calls) == 1, "同一轮下载里用户已关窗，后续章节不应再反复弹窗"
    assert "已放弃人机阅读验证" in str(ei.value)
    assert len(calls) == 2


# ---------------------------------------------------------------- UA/cookie 只随页面请求发送

def test_reader_session_headers_apply_to_page_requests_but_not_image_requests(monkeypatch, tmp_path):
    state = tmp_path / "reader_session.json"
    save_reader_session({"ua": "BoundUA/1.0", "cookie": "abc", "expires": time.time() + 3600}, state)
    seen = []

    def fake_request(method, url, timeout=None, headers=None, **kwargs):
        seen.append((url, dict(headers or {})))
        if "img3.readpai.com" in url:
            r = _Resp("binary")
            r.content = b"\xff\xd8\xff"
            return r
        return _Resp("ok")

    monkeypatch.setattr(fetcher_mod.requests, "request", fake_request)
    f = fetcher_mod.Fetcher(delay=0, retries=1, timeout=5, reader_state_path=state)
    assert f.get_html(URL) == "ok"
    assert f.get_bytes("https://img3.readpai.com/3/3095/154931/200726.jpg") == b"\xff\xd8\xff"

    page_url, page_headers = seen[0]
    assert page_headers["User-Agent"] == "BoundUA/1.0"
    assert page_headers["Cookie"] == "jieqiReaderVerified=abc"
    img_url, img_headers = seen[1]
    assert "Cookie" not in img_headers
    assert img_headers["User-Agent"] == fetcher_mod.CHROME_UA


# ---------------------------------------------------------------- 会话文件

def test_reader_session_file_expiry_and_corruption(tmp_path):
    state = tmp_path / "reader_session.json"
    save_reader_session({"ua": "UA/1", "cookie": "c", "expires": time.time() + 3600}, state)
    loaded = load_reader_session(state)
    assert loaded["ua"] == "UA/1" and loaded["cookie"] == "c"

    save_reader_session({"ua": "UA/1", "cookie": "c", "expires": time.time() - 1}, state)
    assert load_reader_session(state) is None
    state.write_text("{broken", encoding="utf-8")
    assert load_reader_session(state) is None
    assert load_reader_session(tmp_path / "missing.json") is None
    assert save_reader_session({"ua": "UA/1", "cookie": "c", "expires": None}, state) is True
    assert load_reader_session(state)["expires"] is None


# ---------------------------------------------------------------- reader_auth 可见窗口流程

class _RPage:
    def __init__(self, ctx):
        self.ctx = ctx
        self.closed = False
        self.front = False
        self.url = ""
        self.html = GATE_HTML
        self.polls = 0

    def set_default_timeout(self, t):
        pass

    def goto(self, url, wait_until=None, timeout=None):
        self.url = url

    def bring_to_front(self):
        self.front = True

    def is_closed(self):
        return self.closed

    def content(self):
        if self.closed:
            raise RuntimeError("Target page, context or browser has been closed")
        return self.html

    def wait_for_timeout(self, ms):
        self.polls += 1
        if self.ctx.pw.close_on_wait:
            self.closed = True
        elif self.polls >= 2:
            self.html = CHAPTER_HTML

    def evaluate(self, script):
        return "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/159.0.0.0 Safari/537.36 Edg/159.0.0.0"


class _RCtx:
    def __init__(self, pw, kwargs):
        self.pw = pw
        self.kwargs = kwargs
        self.page = _RPage(self)

    def new_page(self):
        return self.page

    def cookies(self):
        return [
            {"name": "jieqiReaderVerified", "value": "rtok123", "expires": time.time() + 86400},
            {"name": "other", "value": "x", "expires": -1},
        ]


class _RBrowser:
    def __init__(self, pw, headless):
        self.pw = pw
        self.headless = headless
        self.closed = False
        self.context = None

    def new_context(self, **kwargs):
        self.context = _RCtx(self.pw, kwargs)
        return self.context

    def close(self):
        self.closed = True


class _RChromium:
    def __init__(self, pw):
        self.pw = pw

    def launch(self, channel=None, headless=None, **kwargs):
        self.pw.launched_headless = headless
        self.pw.browser = _RBrowser(self.pw, headless)
        return self.pw.browser


class _RPW:
    def __init__(self, close_on_wait=False):
        self.close_on_wait = close_on_wait
        self.chromium = _RChromium(self)
        self.launched_headless = None
        self.browser = None
        self.started = False
        self.stopped = False

    def start(self):
        self.started = True
        return self

    def stop(self):
        self.stopped = True


def test_obtain_reader_verification_visible_window_saves_ua_and_cookie(monkeypatch, tmp_path, capsys):
    pw = _RPW()
    monkeypatch.setattr("playwright.sync_api.sync_playwright", lambda: pw)
    state = tmp_path / "reader_session.json"
    session = reader_auth.obtain_reader_verification(URL, timeout=10, state_path=state, auto_solve=False)
    assert session["ua"].endswith("Edg/159.0.0.0")
    assert session["cookie"] == "rtok123"
    assert session["expires"] > time.time() + 80000
    saved = load_reader_session(state)
    assert saved["cookie"] == "rtok123" and saved["ua"] == session["ua"]

    assert pw.launched_headless is False          # 必须可见窗口，用户才能看到验证码
    page = pw.browser.context.page
    assert page.front is True
    assert page.polls >= 2
    assert pw.stopped is True and pw.browser.closed is True
    err = capsys.readouterr().err
    assert "人机阅读验证" in err and "继续阅读" in err


def test_obtain_reader_verification_reports_closed_window(monkeypatch, tmp_path):
    pw = _RPW(close_on_wait=True)
    monkeypatch.setattr("playwright.sync_api.sync_playwright", lambda: pw)
    with pytest.raises(ReaderVerificationRequired) as ei:
        reader_auth.obtain_reader_verification(URL, timeout=5, state_path=tmp_path / "s.json", auto_solve=False)
    assert "关闭" in str(ei.value)
    assert pw.stopped is True and pw.browser.closed is True


def test_obtain_reader_verification_prefers_auto_without_opening_window(monkeypatch, tmp_path):
    calls = []

    def fake_auto(url, state_path=None, channel="msedge", attempts=6):
        calls.append((url, attempts))
        return {"ua": "AutoUA/1.0", "cookie": "auto-cookie", "expires": time.time() + 3600}

    monkeypatch.setattr(reader_auth, "_auto_solve_reader_session", fake_auto)

    def must_not_open_manual(*args, **kwargs):
        raise AssertionError("自动识别成功时不应进入可见窗口手动流程")

    monkeypatch.setattr("playwright.sync_api.sync_playwright", must_not_open_manual)
    session = reader_auth.obtain_reader_verification(
        URL, state_path=tmp_path / "s.json", auto_attempts=3)
    assert session["cookie"] == "auto-cookie"
    assert calls == [(URL, 3)]


def test_obtain_reader_verification_falls_back_to_manual_window_when_auto_fails(
        monkeypatch, tmp_path, capsys):
    pw = _RPW()
    monkeypatch.setattr("playwright.sync_api.sync_playwright", lambda: pw)
    monkeypatch.setattr(reader_auth, "_auto_solve_reader_session", lambda *a, **k: None)
    session = reader_auth.obtain_reader_verification(URL, timeout=10, state_path=tmp_path / "s.json")
    assert session["cookie"] == "rtok123"
    assert pw.launched_headless is False
    assert "切换为可见窗口手动输入" in capsys.readouterr().err
