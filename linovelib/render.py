"""真实浏览器渲染抓取器。

linovelib 会对「非浏览器请求」返回降级/打乱的内容：段数变少、正文顺序被改
（例如「直勾勾→生日喔」被当成真序发给请求脚本，而真实浏览器看到的是
「直勾勾→你有点冷漠喔」）。用 requests/BeautifulSoup 直接读服务器 HTML 会拿到
被防爬处理过的假序假内容。

解决办法：用真实浏览器（系统 Edge）渲染页面、让站点自身的 JS 完整执行后，
再取 #TextContent 的可见段落。这就和用户在浏览器里看到的一模一样。

2026-12 起站内搜索 /S6/ 增加了「搜索验证」图片验证码（通过后 30 分钟内免验证）。
本模块的 search_html 负责：
  - 识别验证码页（linovelib.search_gate），绝不把它当成「0 条结果」；
  - 持久化浏览器会话（storage_state：cookie 含 HttpOnly 的 jieqiSearchVerified_article
    与 cf_clearance），下次搜索 / 下次启动进程在 30 分钟内直接复用，不再弹验证码；
  - 无头上下文遇到验证码时，切换到可见的 Edge 窗口，由用户在页面里输入验证码并提交，
    程序轮询页面直到通过后自动继续；
  - 站点「两次搜索间隔不得少于 5 秒」的频控页，自动等待后重试。

本类实现与 `Fetcher` 相同的接口（get_html / get_bytes / is_valid_image / retries），
从而可以原样替换进 downloader / main，而无需改动那些模块。
"""

import json
import os
import sys
import time
from html import escape as _html_escape
from pathlib import Path
from urllib.parse import quote

from .fetcher import Fetcher
from .paths import CACHE_DIR
from .search_gate import (
    BASE,
    GATE_HELP_MESSAGE,
    THROTTLE_MESSAGE,
    SearchAttemptsLocked,
    SearchThrottled,
    SearchVerificationRequired,
    is_search_throttled,
    parse_search_gate,
    search_attempts_lock_message,
)

# 浏览器会话状态（cookie）落盘位置。放在 _tmp_dl/browser_session/ 下：
# 该目录被 .gitignore 忽略；WPF 退出清理只删白名单里的 images / vol_*_page.html /
# *.epub.tmp，不会碰这里，所以 30 分钟免验证窗口能跨进程复用。
STATE_PATH = CACHE_DIR / "browser_session" / "linovelib_state.json"

# 渲染后清除正文里 display:none 的重复/克隆段（防爬注入的噪声），
# 让 parse_chapter_page 只拿到用户可见的真实段落。
_STRIP_HIDDEN = """
() => {
  const box = document.getElementById('TextContent');
  if (!box) return;
  for (const p of Array.from(box.querySelectorAll('p'))) {
    const st = getComputedStyle(p);
    if (st.display === 'none' || p.offsetParent === null) {
      p.remove();
    }
  }
}
"""

# 等待正文化就绪：真正在阅读器里出现 #TextContent 且有非空段落。
_READY = """
() => {
  const box = document.getElementById('TextContent');
  if (!box) return false;
  const ps = box.querySelectorAll('p');
  return ps.length > 0;
}
"""

# 判断 pctheme.js 是否已把正文重排完成。站点防爬：服务器返回的是「打乱顺序」的
# 假内容（如直勾勾→生日喔），pctheme.js 在页面加载后按真实阅读顺序重排正文，
# 并会克隆少数走位的段落——克隆会在 DOM 里制造「重复文本」。所以一旦正文里出现
# 重复文本，就说明重排至少已开始/进行中（随后还要等 DOM 稳定，见 get_html）。
_CLONES_PRESENT = """
() => {
  const box = document.getElementById('TextContent');
  if (!box) return false;
  const texts = Array.from(box.querySelectorAll('p'))
        .map(p => (p.textContent || '').trim()).filter(x => x);
  if (!texts.length) return false;
  return new Set(texts).size < texts.length;
}
"""

# 当前正文 <p> 的数量，用于判断 DOM 是否已稳定（pctheme 克隆全部注入完毕后，
# 计数不再变化；若在「部分克隆」的中间态抓取，去重结果会随加载时机而飘）。
_COUNT = """
() => {
  const box = document.getElementById('TextContent');
  return box ? box.querySelectorAll('p').length : 0;
}
"""


def _require_playwright():
    """构造期校验 playwright 是否可用，缺失时立刻抛带安装指引的 ImportError。

    底层 `import playwright` 原本只在首次渲染的 `_ensure_page()` 里发生（懒加载，
    避免纯编号下载被迫依赖浏览器）。但这样 `RenderFetcher(...)` 构造总会成功，
    调用方（main._resolve_identifier / wpf_bridge.run_resolve）用来判定「浏览器不可
    用 → 走站外引擎兜底」的 `browser = None` 分支永远不会触发：缺依赖时构造出的
    对象看似可用，直到搜索那一刻才抛 ImportError，被上层 try/except 吞掉后变成
    「搜索无结果」。新克隆的机器没执行 `playwright install` 时正是这个表现。
    这里把「有没有 playwright」提前到构造期判定，让降级路径按设计生效。
    """
    try:
        import playwright  # noqa: F401
    except ImportError as e:
        raise ImportError(
            "未安装 playwright，无法使用真实浏览器搜索/渲染。"
            "请执行：pip install -r requirements.txt && playwright install msedge"
        ) from e


def load_saved_state(path):
    """读取落盘的浏览器会话状态，剔除已过期 cookie；不可用时返回 None。"""
    try:
        p = Path(path)
        if not p.is_file():
            return None
        data = json.loads(p.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return None
        if "cookies" not in data and "origins" not in data:
            return None
        now = time.time()
        cookies = []
        for c in data.get("cookies", []):
            try:
                exp = c.get("expires", -1)
                if exp is not None and float(exp) > 0 and float(exp) < now:
                    continue
            except (TypeError, ValueError):
                pass
            cookies.append(c)
        data["cookies"] = cookies
        return data
    except Exception:
        return None


class RenderFetcher:
    """用系统浏览器渲染正文/搜索结果；图片仍走底层 requests 抓取器。"""

    def __init__(self, image_fetcher=None, headless=False, channel="msedge",
                 wait_after=2.5, timeout=90000, state_path=None,
                 allow_interactive_captcha=True, captcha_timeout=180.0,
                 auto_solve_captcha=True, auto_captcha_attempts=4):
        _require_playwright()
        self.img = image_fetcher or Fetcher()
        self.retries = getattr(self.img, "retries", 6)
        self.headless = headless
        self.channel = channel
        self.wait_after = wait_after
        self.timeout = timeout
        # 会话状态文件：None 表示用项目默认位置；测试可传 tmp_path 隔离。
        self.state_path = Path(state_path) if state_path is not None else STATE_PATH
        # 遇到搜索验证时是否允许弹出可见浏览器让用户完成验证。
        self.allow_interactive_captcha = allow_interactive_captcha
        self.captcha_timeout = captcha_timeout
        # 先用本地 ddddocr 自动识别（无头窗口内直接提交），全部失败后才退回可见窗口手动输入。
        self.auto_solve_captcha = auto_solve_captcha
        self.auto_captcha_attempts = max(1, int(auto_captcha_attempts))
        self._pw = None
        self._browser = None
        self._context = None
        self._page = None
        self._headless_now = None
        self._current_ua = None

    # ---------- 浏览器/上下文生命周期 ----------
    def _load_state(self):
        return load_saved_state(self.state_path) if self.state_path is not None else None

    def _save_state(self):
        """把当前上下文的 cookie/storage 原子写入状态文件（失败不阻断搜索）。"""
        if self._context is None or self.state_path is None:
            return
        try:
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.state_path.with_name(
                f"{self.state_path.name}.{os.getpid()}.tmp")
            self._context.storage_state(path=str(tmp))
            if self._current_ua:
                # 站点的通行 cookie（搜索验证 / 阅读验证）与 User-Agent 绑定：
                # 连同本次上下文的 UA 一起落盘，下次任何模式启动都用同一 UA。
                try:
                    state = json.loads(tmp.read_text(encoding="utf-8"))
                    state["ua"] = self._current_ua
                    tmp.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
                except Exception:
                    pass
            os.replace(str(tmp), str(self.state_path))
        except Exception:
            pass

    def _launch(self, headless):
        from playwright.sync_api import sync_playwright
        if self._pw is None:
            self._pw = sync_playwright().start()
        self._browser = self._pw.chromium.launch(channel=self.channel, headless=headless)
        kwargs = dict(ignore_https_errors=True, locale="zh-CN")
        if headless:
            kwargs["viewport"] = {"width": 1280, "height": 900}
        else:
            # 可见验证页是 max-width:460px 的单栏表单：用紧凑视口 + DSF=1，
            # 在 Windows 高 DPI（实测 200%）下也完整显示验证码图片/输入框/按钮，
            # 不会被放大到屏幕右侧之外。
            kwargs["viewport"] = {"width": 520, "height": 760}
            kwargs["device_scale_factor"] = 1
        state = self._load_state()
        if state is not None:
            if state.get("ua"):
                kwargs["user_agent"] = state["ua"]
            kwargs["storage_state"] = {
                "cookies": state.get("cookies", []),
                "origins": state.get("origins", []),
            }
        self._context = self._browser.new_context(**kwargs)
        self._context.set_default_timeout(self.timeout)
        self._page = self._context.new_page()
        self._page.set_default_timeout(self.timeout)
        self._headless_now = headless
        ua = kwargs.get("user_agent")
        if not ua:
            try:
                ua = self._page.evaluate("() => navigator.userAgent")
            except Exception:
                ua = None
        self._current_ua = ua

    def _close_browser(self):
        try:
            if self._browser is not None:
                self._browser.close()
        except Exception:
            pass
        self._browser = None
        self._context = None
        self._page = None
        self._headless_now = None
        self._current_ua = None

    def _ensure_page(self):
        if self._page is None:
            self._launch(headless=self.headless)
        return self._page

    def _goto(self, page, url, wait_until="networkidle"):
        try:
            page.goto(url, wait_until=wait_until, timeout=self.timeout)
        except Exception as exc:
            # networkidle 可能被第三方广告/长连接拖到超时；此时文档本身往往已可用，
            # 退回 domcontentloaded 再取，不让一次超时把整次搜索判死。
            if "Timeout" not in type(exc).__name__:
                raise
            try:
                page.goto(url, wait_until="domcontentloaded", timeout=self.timeout)
            except Exception:
                pass

    # ---------- 搜索 ----------
    def _results_settle(self, page, html):
        """结果页（非验证/非频控/非详情跳转）稍等前端把结果列表渲染出来。"""
        gate = parse_search_gate(html) is not None
        try:
            on_detail = "/novel/" in (page.url or "")
        except Exception:
            on_detail = False
        if gate or on_detail or is_search_throttled(html):
            return html
        try:
            page.wait_for_selector("div.search-result-list, .search-result-list", timeout=3000)
            return page.content()
        except Exception:
            return html

    def _goto_search(self, page, url):
        # 先到首页暖机（拿站点 cookie / Cloudflare clearance），再跳搜索。
        try:
            page.goto(BASE + "/", wait_until="networkidle", timeout=self.timeout)
        except Exception:
            pass
        self._goto(page, url, wait_until="networkidle")
        return self._results_settle(page, page.content())

    def _auto_solve_search_gate(self, url, attempts=None):
        """在当前页面（搜索验证页）用本地 OCR 自动识别并提交；成功返回结果页 HTML，否则 None。

        失败的尝试不浪费：识别结果不是合法 4 位字母数字时不提交，直接点刷新换图；
        提交后仍是验证页（验证码错误）则点刷新换图继续，最多 auto_captcha_attempts 次。
        单次点击/等待异常只影响该次尝试：下一轮刷新或重新打开搜索 URL 继续，不直接放弃。
        """
        if not self.auto_solve_captcha:
            return None
        page = self._page
        if page is None:
            return None
        try:
            from .captcha_solver import solve_captcha
        except Exception:
            return None
        attempts = int(attempts or self.auto_captcha_attempts)
        need_refresh = False
        need_reload = False
        for attempt in range(attempts):
            try:
                if page.is_closed():
                    return None
                if need_reload:
                    page.goto(url, wait_until="domcontentloaded", timeout=45000)
                    page.wait_for_timeout(900)
                    need_reload = False
                    need_refresh = False
                if need_refresh:
                    page.click("#refresh-code", timeout=2500)
                    page.wait_for_timeout(600)
                    need_refresh = False
                png = page.locator("#search-captcha").screenshot(timeout=3000)
            except Exception:
                if attempt == attempts - 1:
                    break
                need_reload = True
                continue
            code = solve_captcha(png)
            if not code:
                # 模型输出非法字符/长度：不提交，直接换一张图再识别。
                if attempt == attempts - 1:
                    break
                try:
                    page.click("#refresh-code", timeout=2500)
                    page.wait_for_timeout(600)
                except Exception:
                    need_reload = True
                continue
            print(f"[搜索验证] 本地 OCR 第 {attempt + 1}/{attempts} 次：{code}",
                  file=sys.stderr, flush=True)
            try:
                page.fill("#search_code", code, timeout=3000)
                page.click("button[type=submit]", timeout=3000)
            except Exception:
                need_reload = True
                continue
            # 轮询等待结果：验证页消失（结果列表 / 302 详情页 / 频控错误页）即返回。
            deadline = time.time() + 8.0
            solved_html = None
            while time.time() < deadline:
                try:
                    page.wait_for_timeout(350)
                    current = page.content()
                except Exception:
                    continue
                if parse_search_gate(current) is None:
                    solved_html = current
                    break
                if "验证码错误或已过期" in current:
                    break
            if solved_html is not None:
                # 验证页刚消失时可能只是验证通过后的中间页：搜索结果由前端异步渲染，
                # 必须等结果列表出现再取内容，否则会拿到空壳被误判为「0 条」。
                try:
                    on_detail = "/novel/" in (page.url or "")
                except Exception:
                    on_detail = False
                if (not on_detail and not is_search_throttled(solved_html)
                        and not search_attempts_lock_message(solved_html)):
                    try:
                        page.wait_for_load_state("networkidle", timeout=6000)
                    except Exception:
                        pass
                    try:
                        page.wait_for_selector("div.search-result-list, .search-result-list",
                                               timeout=4000)
                    except Exception:
                        pass
                    try:
                        solved_html = page.content()
                    except Exception:
                        pass
                return solved_html
            need_refresh = True
        return None

    def _handle_search_gate(self, url, interactive):
        """当前页面是搜索验证页：先自动 OCR；失败再按需切可见窗口或抛错。返回结果页 HTML。"""
        html = self._auto_solve_search_gate(url)
        if html is not None:
            return html
        if not interactive:
            raise SearchVerificationRequired(GATE_HELP_MESSAGE)
        if self.auto_solve_captcha:
            print("[搜索验证] 自动识别未通过，切换为可见窗口手动输入…",
                  file=sys.stderr, flush=True)
        return self._solve_captcha_interactive(url)

    def _raise_if_search_locked(self, html):
        msg = search_attempts_lock_message(html)
        if msg:
            # 临时锁定页是多次错误验证码后的冷却提示，不是「查无此书」。
            raise SearchAttemptsLocked(msg)

    def _solve_captcha_interactive(self, url):
        """切到可见浏览器，等用户在页面里完成「搜索验证」，返回通过后的结果页 HTML。"""
        if self._page is not None and self._headless_now:
            # 无头上下文已经拿到验证页：保存 cookie，换成可见窗口（同一份状态）。
            self._save_state()
            self._close_browser()
        if self._page is None:
            try:
                self._launch(headless=False)
            except Exception as exc:
                raise SearchVerificationRequired(
                    "站点要求完成搜索验证，但无法打开可见浏览器窗口"
                    f"（{type(exc).__name__}: {str(exc)[:200]}）。"
                    "请确认本机有图形桌面与 Edge 浏览器，或改用编号直接下载（如 --novel 3095）。"
                ) from exc
        page = self._page
        html = self._goto_search(page, url)
        if parse_search_gate(html) is None:
            # 重建上下文后频控或已直接放行：交回 search_html 的后续分支处理。
            return html
        print(
            "[搜索验证] 站点要求输入图片验证码（通过后 30 分钟内搜索免验证）。\n"
            "[搜索验证] 已打开 Edge 窗口，请在弹出的页面里输入验证码并点击「验证并搜索」；"
            f"完成后会自动继续（最多等待 {int(self.captcha_timeout)} 秒）。",
            file=sys.stderr, flush=True,
        )
        try:
            page.bring_to_front()
        except Exception:
            pass
        try:
            from .winfocus import bring_captcha_window_to_front
            bring_captcha_window_to_front()
        except Exception:
            pass
        try:
            # 把键盘焦点明确放回验证码输入框（不依赖页面 autofocus 是否被浏览器菜单抢走）。
            page.locator("#search_code").focus(timeout=1500)
        except Exception:
            pass
        deadline = time.time() + self.captcha_timeout
        while time.time() < deadline:
            try:
                if page.is_closed():
                    raise SearchVerificationRequired(
                        "搜索验证窗口已关闭，验证未完成；请重新搜索。")
                page.wait_for_timeout(500)
                html = page.content()
            except SearchVerificationRequired:
                raise
            except Exception as exc:
                closed = False
                try:
                    closed = page.is_closed()
                except Exception:
                    closed = True
                if closed:
                    raise SearchVerificationRequired(
                        "搜索验证窗口已关闭或浏览器已退出，验证未完成；请重新搜索。") from exc
                # 页面正在提交/跳转时读取可能瞬时失败：继续等。
                time.sleep(0.3)
                continue
            if parse_search_gate(html) is None:
                # 验证通过（表单 POST 后落到结果页或 302 到 /novel/{id}.html）。
                try:
                    page.wait_for_load_state("networkidle", timeout=10000)
                except Exception:
                    pass
                try:
                    page.wait_for_selector("div.search-result-list, .search-result-list",
                                           timeout=2500)
                except Exception:
                    pass
                return page.content()
        raise SearchVerificationRequired(
            f"等待搜索验证超时（{int(self.captcha_timeout)} 秒），验证未完成；"
            "请重新搜索并在弹出的浏览器窗口里输入验证码，或改用编号直接下载。")

    def search_html(self, name, search_url=None, interactive=None):
        """渲染站点搜索结果页（书名→结果），返回序列化后的结果页 HTML。

        站点 /S6/?searchkey= 只会把结果返回给真实浏览器：对脚本化 requests 吐空壳，
        且未在本会话访问过首页（拿到 Cloudflare cookie）时，搜索页也常是空 <body></body>。
        所以必须先到首页暖机、再跳转搜索。

        导航必须用 networkidle 等待（让客户端 JS 把结果请求发出并落地），且【不要】再追加
        额外 sleep 或 wait_for_selector——实测一加等待就拿回空壳。返回页含 div.search-result-list
        结果项，由 resolver.parse_search_results 解析（本站自站搜索，参考无关）。

        【精确命中会 302 到小说页】：当查询词能唯一定位一本书时（如完整书名），站点
        不渲染结果列表，而是直接把 /S6/?searchkey=… 重定向到 /novel/{id}.html。此时页面
        里没有 search-result-list，按结果列表解析会得到「0 条」，并被上层误判成「查无此书」
        而不再兜底。故这里检测落点：若被送到小说详情页，就合成一条候选（编号取自 URL，
        标题取自页面 <title>），保持「搜到 1 条」的语义与结果列表路径一致。

        【搜索验证】：未通过时站点返回 HTTP 200 的「搜索验证」图片验证码页。此时：
          - interactive 且 allow_interactive_captcha：弹出可见 Edge 窗口让用户在页面里
            输入验证码；通过后自动继续，并保存会话状态供 30 分钟内后续搜索复用；
          - 否则抛 SearchVerificationRequired（带可行动提示），绝不返回空结果冒充「未找到」。
        """
        if interactive is None:
            interactive = self.allow_interactive_captcha
        url = search_url or (BASE + "/S6/?searchkey=" + quote(name))
        page = self._ensure_page()
        html = self._goto_search(page, url)
        self._raise_if_search_locked(html)
        if parse_search_gate(html) is not None:
            html = self._handle_search_gate(url, interactive)
            self._raise_if_search_locked(html)
        # 「两次搜索间隔不得少于 5 秒」：自动等过窗口再试，最多两轮。
        for attempt in range(3):
            if not is_search_throttled(html):
                break
            if attempt == 2:
                raise SearchThrottled(THROTTLE_MESSAGE)
            time.sleep(5.3)
            page = self._ensure_page()
            html = self._goto_search(page, url)
            self._raise_if_search_locked(html)
            if parse_search_gate(html) is not None:
                html = self._handle_search_gate(url, interactive)
                self._raise_if_search_locked(html)
        # 精确命中（完整书名）时站点不渲染结果列表，而是 302 到 /novel/{id}.html。
        # 必须在此按落点合成为一条候选，否则 _parse_search_results 得到 0 条，
        # 上层又会误报「未找到」。
        try:
            final_url = self._page.url if self._page is not None else ""
        except Exception:
            final_url = ""
        redirected = self._redirect_hit(final_url, html)
        if redirected is not None:
            nid, title = redirected
            html = ('<div class="search-result-list"><h2 class="tit">'
                    f'<a href="/novel/{nid}.html">{_html_escape(title, quote=False)}</a>'
                    '</h2></div>')
        self._save_state()
        return html

    # ---------- 正文渲染（旧接口保留） ----------
    def get_html(self, url, method="GET", **kw):
        page = self._ensure_page()
        page.goto(url, wait_until="commit", timeout=self.timeout)
        # 容忍 Cloudflare 挑战：轮询等待正文容器出现。
        for _ in range(20):
            try:
                if page.evaluate(_READY):
                    break
            except Exception:
                pass
            page.wait_for_timeout(1000)
        # 等待 pctheme.js 重排正文：先等「克隆文本出现」（说明重排已启动），再等
        # <p> 计数彻底稳定（说明 pctheme 全部克隆注入完毕）。只在「部分克隆」的
        # 中间态抓取，去重结果会随加载时机飘移。提前抓取则拿到服务器返回的乱序
        # 假内容（直勾勾→生日喔，而非直勾勾→你有点冷漠喔）。
        for _ in range(28):
            try:
                if page.evaluate(_CLONES_PRESENT):
                    break
            except Exception:
                pass
            page.wait_for_timeout(300)
        last, stable = -1, 0
        for _ in range(30):  # 最多约 12s；已稳定多次读数后提前结束
            try:
                n = page.evaluate(_COUNT)
            except Exception:
                n = 0
            if n == last and n > 0:
                stable += 1
                if stable >= 4:
                    break
            else:
                stable = 0
            last = n
            page.wait_for_timeout(400)
        page.wait_for_timeout(int(self.wait_after * 1000))  # 再静置，留一点给懒加载图
        # 去掉隐藏克隆段，保证只保留用户可见的真实段落。
        page.evaluate(_STRIP_HIDDEN)
        return page.content()

    @staticmethod
    def _redirect_hit(final_url, html):
        """搜索结果页被 302 送到小说详情页时，返回 (编号, 标题)；否则 None。

        只有落点形如 /novel/{id}.html 才算「精确命中直达」；停在 /S6/ 的结果页
        （含 0 条）一律返回 None，交由常规结果列表解析处理，避免把「查无此书」误判成命中。

        标题取详情页 <title> 的首段（站点格式「书名_作者作品_出版社_哩哩轻小说」），
        这样上层 is_exact_match 仍能标记「书名吻合」，与结果列表路径行为一致。
        """
        import re
        m = re.search(r"/novel/(\d+)\.html", final_url or "")
        if not m:
            return None
        t = re.search(r"<title[^>]*>(.*?)</title>", html or "",
                      re.S | re.I)
        raw = t.group(1) if t else ""
        title = raw.split("_", 1)[0].strip()
        # <title> 里可能的 HTML 实体/标签清掉，只留纯文本。
        title = re.sub(r"<[^>]+>", "", title)
        for ent, ch in (("&amp;", "&"), ("&lt;", "<"), ("&gt;", ">"),
                        ("&quot;", '"'), ("&#39;", "'"), ("&nbsp;", " ")):
            title = title.replace(ent, ch)
        return m.group(1), title.strip()

    def get_bytes(self, url, **kw):
        return self.img.get_bytes(url, **kw)

    def is_valid_image(self, data):
        return self.img.is_valid_image(data)

    def close(self):
        self._save_state()
        self._close_browser()
        try:
            if self._pw:
                self._pw.stop()
        except Exception:
            pass
        self._pw = None
