import time
import io
import json
import re
import shutil
import os
import tempfile
import weakref
import requests
from urllib.parse import urlparse, urljoin
from lxml import etree
from PIL import Image
from pathlib import Path

from .search_gate import is_reader_gate
from .reader_auth import (ReaderVerificationRequired, load_reader_session,
                          obtain_reader_verification, reader_cookie_header)

CHROME_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
             "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")

# 完整浏览器请求头：站点对「极简 UA+Referer」的脚本式请求会扣留长文，
# 在本章末尾追加「（內容加載失敗！請刷新或更換瀏覽器）」并截断正文。
# 补全 Accept / Accept-Language / Sec-Fetch-* 后可取回完整正文（见 154933 实测）。
# 注意：不设 Accept-Encoding，交给 requests 自会协商（含 br 时若缺 brotli 解码库会报错）。
BROWSER_HEADERS = {
    "User-Agent": CHROME_UA,
    "Accept": ("text/html,application/xhtml+xml,application/xml;q=0.9,"
               "image/avif,image/webp,*/*;q=0.8"),
    "Accept-Language": "zh-CN,zh;q=0.9",
    "Upgrade-Insecure-Requests": "1",
    "Sec-Fetch-Dest": "document",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Site": "same-origin",
    # 同源页面带 Referer 无害；个别页面同样需要它
    "Referer": "https://www.linovelib.com/",
}

# 图片 CDN（img3.readpai.com）带防盗链：缺失 Referer 会返回 403。
# 图片请求保持极简，只带 UA + Referer（Referer 为种子站），避免多余头干扰。
IMAGE_HEADERS = {
    "User-Agent": CHROME_UA,
    "Referer": "https://www.linovelib.com/",
}

# bilinovel 备用源：2026-12 起 linovelib 桌面版对《刀剑神域》等书籍的章节返回
# 「沒有可閱讀的章節 內容可能審核未通過或需要足夠的權限」（HTTP 200，非验证码/非空页，
# 重试无意义）；同站移动端 www.bilinovel.com 带 night=1 cookie 可取到完整正文与插图。
# 其原始 HTML 的段落后缀仍是乱序 + 隐藏诱饵，由页面脚本在浏览器内还原真序，故走
# Playwright 本地渲染后剔除 display:none / transform:matrix(0,0,0,0,0,0) 诱饵再取文本。
BILINOVEL_BASE = "https://www.bilinovel.com"
BILINOVEL_HEADERS = {
    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64; rv:133.0) Gecko/20100101 Firefox/133.0",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "zh-CN,zh;q=0.9",
    "Accept-Charset": "utf-8",
}
BILINOVEL_COOKIES = {"night": "1"}

_CHAPTER_UNAVAILABLE_MARKERS = (
    "沒有可閱讀的章節", "没有可阅读的章节",
    "內容可能審核未通過", "内容可能审核未通过",
)


def is_chapter_unavailable(html):
    """桌面版章节页是否为「没有可阅读的章节」的确定性下线/权限页。"""
    if not html:
        return False
    return any(m in html for m in _CHAPTER_UNAVAILABLE_MARKERS)


def to_bilinovel_url(url):
    """把 linovelib 章节/卷 URL 映射到同站 bilinovel.com。"""
    parsed = urlparse(url)
    if "bilinovel.com" in (parsed.netloc or "").lower():
        return url
    return url.replace("://www.linovelib.com", "://www.bilinovel.com").replace(
        "://linovelib.com", "://www.bilinovel.com").replace(
        "://w.linovelib.com", "://www.bilinovel.com")


# 浏览器位置不是项目资源：优先尊重调用方传入的路径，再从系统 PATH 发现常用浏览器。
# 不保留任何机器特定的安装绝对路径，项目移动或克隆后无需改源码。
DEFAULT_BROWSER_COMMANDS = ("msedge", "microsoft-edge", "google-chrome", "chrome", "chromium")

# 从实时 DOM 提取正文（真序）。必须在浏览器里跑（page.run_js），解析 page.html 快照会
# 拿到乱序 R。该脚本返回 JSON 字符串，含标题、按 DOM 顺序的段落文本、插图绝对 URL。
_BODY_JS = r"""
return (function () {
  var box = document.querySelector('#TextContent') || document.querySelector('.TextContent');
  if (!box) return null;
  var h1 = document.querySelector('h1');
  var title = h1 ? h1.textContent.trim() : '';
  var paras = [], imgs = [];
  var ps = box.querySelectorAll('p');
  for (var i = 0; i < ps.length; i++) {
    var t = ps[i].textContent.trim();
    if (!t) continue;
    // 克隆段（duplicate 文本）照常收集，交给 Python 端按文本去重。
    paras.push({text: t});
  }
  var ils = box.querySelectorAll('img');
  for (var i = 0; i < ils.length; i++) {
    var src = ils[i].getAttribute('data-src') || ils[i].getAttribute('src') || '';
    if (!src) continue;
    if (src.indexOf('//') === 0) src = 'https:' + src;
    imgs.push(src);
  }
  return JSON.stringify({title: title, paras: paras, imgs: imgs});
})();
"""


def _all_paragraphs(nodes):
    """从浏览器 DOM 快照取全部段落文本（含可见与 CSS 隐藏的克隆），维持 DOM 原始顺序。

    克隆段是否「可见」因站点版本而异：有时 pctheme 用 display:none 隐藏（此时
    计算样式可见性为 False），有时直接可见插入。无论哪种，克隆都是「与某真段文本完全
    相同」的多余重复，交给 downloader 的 _dedup_keep_order 按文本去重即可，这里不做
    可见性过滤——避免漏掉可见克隆（漏网会让正文出现重复回放）。
    """
    paragraphs = []
    for node in nodes:
        if not isinstance(node, dict):
            continue
        text = str(node.get("text") or "").strip()
        if text:
            paragraphs.append(text)
    return paragraphs


# ---------- 参考无关的正文字体（纯 requests + Fisher-Yates 反洗牌） ----------
#
# 反爬真因（2026-08-30 深度实测 + 参照 Novel-Scraper-Python / bilinovel-downloader 的公开逆向）：
#   linovelib 对【纯请求】下发的正文是乱序 R——每页 #TextContent 的前 TH=20 段天然有序
#   （所以开头本来就是真序），其后缀被 Fisher-Yates 洗牌，种子由章节 id 推导。页面里
#   真正的乱序只在「首 20 之后的段落后缀」，提前确认序由纯请求即可拿到。
#   旧浏览器路径反而因「连续两拍一致就提前返回」采到 chapterlog 重排前的乱序 DOM，把真序的
#   开头打乱了。故正文字体改走：raw 提取 + 逐页反洗牌（自算逆置换），无需浏览器、无需参考书。

_LINES_TRUNCATED = ("內容加載失敗", "内容加载失败", "請刷新或更換瀏覽器", "请刷新或更换浏览器")

# 单次重试的退避封顶。旧实现 time.sleep(2**attempt) 在 main(retries=8) 下累积到
# 1+2+4+…+128=255 秒：站点对高频访问会返回 429(Too Many Requests) 或 403(Cloudflare 挑战)，
# 一个被限流的页（正文页或插图）就能硬等 4 分多钟，看起来就像「卡住/假死」。把指数收敛到
# 几秒级，既保留对偶发网络错误/5xx 的重试，又不会让任何单页拖死整次下载。429 优先尊重
# 服务器 Retry-After（限流信号，不是瞬时错误，短等即恢复）。
_MAX_BACKOFF = 4
_429_WAIT = 3
_429_MAXWAIT = 30

# 站点对【个别整本小说】的 /novel/{nid}/ 页面统一返回 403 + Cloudflare 的静态
# 「Attention Required! | Cloudflare」拦截页——这是按 URL 规则的防火墙封禁（多为主流授权/
# 被要求下架的作品，如 无职转生 主篇 id=2013）。它不是临时网络错误：对同一本书的落地页、
# 目录页、卷页、章节页每一页都命中，重试（加头、换浏览器渲染、带 cf_clearance cookie）
# 都无法拿下——只有换一个未被屏蔽的编号/卷才是出路。抓取器识别到该拦截页即抛出专用异常，
# 让上层给出明确提示，而不是一路抛出「403 Client Error」原始异常。
class CloudflareBlockedError(Exception):
    """一个特定编号的整本小说页面被站点 Cloudflare 防火墙按 URL 规则封禁。"""


def _is_cloudflare_block(resp):
    """判断响应是否为 Cloudflare 的静态「Attention Required!」硬拦截页。

    只看响应状态/正文，不动网络。返回 True 表示这一整本的页面被站点封禁，应尽快
    停止并对用户给出明确提示（换用可下载的编号/卷），而非当作普通 403/坏页重试。
    """
    if getattr(resp, "status_code", None) != 403:
        return False
    try:
        text = getattr(resp, "text", "") or ""
    except Exception:
        return False
    return "Attention Required" in text and "cloudflare" in text.lower()


def _backoff(attempt, exc):
    """计算重试前的等待秒数（始终有界）。

    429：优先读服务器 Retry-After（封顶 _429_MAXWAIT），没有则固定 _429_WAIT；
    其余错误：指数退避但被 _MAX_BACKOFF 封顶。任何情况单次等待都不会到分钟级。
    """
    status = getattr(getattr(exc, "response", None), "status_code", None)
    if status == 429:
        try:
            ra = (exc.response.headers or {}).get("Retry-After")
            if ra and str(ra).isdigit():
                return min(int(ra), _429_MAXWAIT)
        except Exception:
            pass
        return _429_WAIT
    return min(2 ** attempt, _MAX_BACKOFF)


def extract_paragraphs_from_html(html):
    """从纯请求 HTML 里取 #TextContent 下所有 <p> 段（乱序 R，先保持原始顺序）。"""
    if not html:
        return []
    root = etree.HTML(html)
    box = root.xpath('//*[@id="TextContent"]')
    if not box:
        box = root.xpath('//*[contains(@class,"TextContent")]')
    if not box:
        return []
    paras = []
    for p in box[0].xpath(".//p"):
        t = p.xpath("string(.)").strip()
        if t:
            paras.append(t)
    return paras


def extract_images_from_html(html, base_url=None):
    """从正文页取内插图片绝对地址（data-src/src，补全协议/相对路径）。"""
    if not html:
        return []
    root = etree.HTML(html)
    box = root.xpath('//*[@id="TextContent"]')
    if not box:
        box = root.xpath('//*[contains(@class,"TextContent")]')
    if not box:
        return []
    imgs = []
    for img in box[0].xpath(".//img"):
        src = img.get("data-src") or img.get("src") or ""
        if not src:
            continue
        if src.startswith("//"):
            src = "https:" + src
        elif base_url and src.startswith("/"):
            from urllib.parse import urljoin
            src = urljoin(base_url, src)
        imgs.append(src)
    return imgs


def chapter_and_page(url):
    """从正文页 URL 解析 (chapter_id, page_index)。例 /3095/181030_13.html -> (181030, 13)。"""
    name = urlparse(url).path.rsplit("/", 1)[-1].split(".html")[0]
    m = re.match(r"^(\d+)(?:_(\d+))?$", name)
    if not m:
        return None, 1
    return int(m.group(1)), int(m.group(2) or 1)


def unscramble_paginated(paras, chapter_id, page_index, threshold=20, with_page=False):
    """对单页乱序 R 做 Fisher-Yates 逆置换，还原该页后缀真序。

    与站点/社区逆向一致的算法：
      seed = chapter_id*126+232  （本会话 2026-08-30 用参考书真序当 oracle 实证钉种：
        webcrack 解包章节共用 chapterlog.js 内为 f(Number(id),126,232)；对第4卷 ch3
        (cid 181030) 共 6 页(1/2/3/5/7/13)盲测，no-page 公式 LIS≈104/105/98/101/94/32，
        明显碾压 +page/+235/+127(<40)。seed 与页码无关，with_page 不再参与。）
      LCG: seed=(seed*9302+49397)%233280；swap_idx=int(seed/233280*(i+1))
    前 threshold（20）段固定不洗——这既是站点行为，也正是「真序开头」的来源。
    """
    if len(paras) <= threshold:
        return list(paras)
    fixed = list(paras[:threshold])
    scrambled = list(paras[threshold:])
    n = len(scrambled)
    seed = int(chapter_id) * 126 + 232  # 与页码无关（with_page 已弃用）
    indices = list(range(n))
    for i in range(n - 1, 0, -1):
        seed = (seed * 9302 + 49397) % 233280
        swap_idx = int(seed / 233280 * (i + 1))
        indices[i], indices[swap_idx] = indices[swap_idx], indices[i]
    inverse = [0] * n
    for original_pos, current_pos in enumerate(indices):
        inverse[current_pos] = original_pos
    return fixed + [scrambled[inverse[i]] for i in range(n)]


class Fetcher:
    """带 UA、重试、限速的 HTTP 抓取器。可注入 session 便于测试。

    另支持真浏览器（DrissionPage + Edge）抓正文页以拿到真序：懒加载单个常驻
    Chromium tab 跨章节复用，避免每页/每章重建浏览器。
    """

    def __init__(self, delay=0.4, retries=6, timeout=15, session=None, browser_path=None,
                 use_page_seed=False, allow_reader_verification=True, reader_timeout=180.0,
                 reader_state_path=None):
        self.delay = delay
        self.retries = retries
        self.timeout = timeout
        # session 为 None 时每次用全新连接（requests.request），避免服务器 keep-alive
        # 被复用而产生 ReadTimeout。测试可通过 session 注入 mock。
        self.session = session
        self.browser_path = browser_path
        # 正文反洗牌 seed 与页码无关：实测定为 cid*126+232（本会话用参考书真序 oracle 确认），
        # use_page_seed 已不再叠加页码，此处仅保留字段以兼容外部显式传参（传何值均无影响）。
        self.use_page_seed = use_page_seed
        self._page = None  # 懒加载；None 表示尚未启动浏览器
        # 人机阅读验证：章节被图片验证码拦住时，弹出可见 Edge 让用户完成一次验证，
        # 拿到与 User-Agent 绑定的 jieqiReaderVerified cookie 后由纯 requests 请求复用。
        self.allow_reader_verification = allow_reader_verification
        self.reader_timeout = reader_timeout
        self.reader_state_path = reader_state_path
        # 用户在本次运行里关闭/超时了阅读验证窗口后，不再为后续每一章反复弹窗。
        self._reader_declined = False
        # bilinovel 备用源的原始页面缓存（发现分页时已取过，正文阶段直接复用，不重复请求）。
        self._bilinovel_raw_cache = {}
        # 备用源正文真序还原用的无头浏览器（懒加载，整次下载复用；进程退出时 atexit 关闭）。
        self._order_pw = None
        self._order_browser = None
        self._order_context = None
        self._order_page = None
        self._order_finalizer = None

    def _active_reader_session(self):
        """返回仍有效的阅读通行会话（UA + cookie）；没有/已过期返回 None。"""
        try:
            return load_reader_session(self.reader_state_path)
        except Exception:
            return None

    # ---------- 真浏览器（正文页真序抓取） ----------
    def _resolve_edge(self):
        if self.browser_path:
            return self.browser_path
        for command in DEFAULT_BROWSER_COMMANDS:
            found = shutil.which(command)
            if found:
                return found
        return None

    def _get_browser_page(self):
        if self._page is None:
            from DrissionPage import ChromiumOptions, ChromiumPage
            path = self._resolve_edge()
            co = ChromiumOptions().set_browser_path(path).headless().set_argument("--disable-gpu")
            self._page = ChromiumPage(co)
            # 不要去拦截 chapterlog.js —— 它才是把实时 DOM 还原成真序的脚本。
            # 实测（2026-08-30，推翻旧「拦截=真序」的注释）：linovelib 对纯请求下发的是
            # **乱序**正文，chapterlog.js 在浏览器里把它还原成真序、并注入完整正文、并掺入
            # 文本相同的克隆段。若在此拦截 chapterlog，实时 DOM 就停留在服务器下发的乱序
            # 状态（36 段、随波逐流@23）；不拦则立即真序（56 段、随波逐流=末段、稳定不随时间
            # 恶化）。克隆段由 downloader 的 _dedup_keep_order 按文本去重。
        return self._page

    def get_page_html(self, url, browser=True):
        """抓正文页（HTML 快照）。browser=True 用真浏览器渲染；False 退回纯 requests。

        注意：pctheme 只把【真序】体现在实时 DOM 里，page.html（outerHTML 快照）
        里 #TextContent 仍是乱序 R。要拿真序必须用 get_page_body（从实时 DOM 读）。
        此方法仅作兜底/信息用，正文抓取请用 get_page_body。
        """
        if not browser:
            return self.get_html(url)
        page = self._get_browser_page()
        for _ in range(self.retries):
            page.get(url)
            try:
                page.wait.doc_loaded(5)
            except Exception:
                pass
            html = page.html or ""
            if "Access denied" in html and "Cloudflare" in html:
                continue
            return html
        return page.html or ""

    def _restart_browser(self):
        """断连/卡死时彻底重建浏览器。先尽力关掉旧 tab，再置 None 以便下一次懒重建。
        DrissionPage 崩掉后同进程重开会抛 AttributeError('_dl_mgr')，所以直接换全新对象。"""
        try:
            if self._page is not None:
                try:
                    self._page.quit()
                except Exception:
                    pass
        except Exception:
            pass
        finally:
            self._page = None

    def get_page_body(self, url):
        """抓正文页 —— 参考无关（纯 requests + 逐页 Fisher-Yates 反洗牌）还原真序。

        返回 (title, paras, image_urls)：
          title   —— h1 标题（可能为空）
          paras   —— 反洗牌后的正文段落（每页前 20 段天然真序，后缀已按章节 id 逆置换）
          image_urls —— 页内插图 URL（已补全为绝对地址）

        为何不用浏览器：实测（2026-08-30 深度对照参考书 + 社区公开逆向）linovelib 对纯请求
        下发的乱序 R 里，每页 #TextContent 的前 20 段天然有序（开头本来就是真序），其**后缀**
        才是被站点 Fisher-Yates 洗牌的乱序段。旧「真浏览器实时 DOM」路径反而因「连续两拍一致
        就提前返回」采到 chapterlog 重排前的乱序 DOM，连真序的开头都被打乱。故这里退回纯
        requests（更快、无浏览器依赖），并复用站点/社区一致的逆置换把每页后缀还原。
        seed 用本章节共用 chapterlog.js 的常量 cid*126+232，与页码无关（已实证钉种）。

        拿不到【完整】正文（站点偶发对脚本式请求截断，追加「內容加載失敗…」）时重试并明确报错，
        绝不静默写入残缺/乱序正文。
        """
        if "bilinovel.com" in (urlparse(url).netloc or "").lower():
            return self._get_bilinovel_page_body(url)
        for _ in range(self.retries):
            html = self.get_html(url)
            if is_chapter_unavailable(html):
                # 确定性下线/权限页：重试只会白等数分钟，立即报错交给上层/备用源。
                raise RuntimeError(
                    "章节页提示「沒有可閱讀的章節」（内容可能审核未通过或权限不足）")
            if any(m in html for m in _LINES_TRUNCATED):
                time.sleep(self.delay)
                continue
            paras = extract_paragraphs_from_html(html)
            imgs = extract_images_from_html(html, base_url=url)
            # 只有当「无段落且无插图」时才判定为空页/被拦而重试；短章（尾声/插画章节
            # 段落极少甚至只有图）是合法内容，不能因段落数少就丢弃。
            if not paras and not imgs:
                time.sleep(self.delay)
                continue
            cid, page_idx = chapter_and_page(url)
            if cid is not None:
                paras = unscramble_paginated(paras, cid, page_idx,
                                             with_page=self.use_page_seed)
            title = ""
            try:
                h1 = etree.HTML(html).xpath("//h1")
                if h1:
                    title = h1[0].xpath("string(.)").strip()
            except Exception:
                pass
            return title, paras, imgs
        return "", [], []

    # ---------- bilinovel 备用源（night=1 完整正文 + 浏览器还原真序） ----------
    def _fetch_bilinovel_html(self, url, use_cache=True):
        """从 www.bilinovel.com 取原始章节 HTML（必须带 night=1，否则只给约 500 字预览）。"""
        url = to_bilinovel_url(url)
        if use_cache and url in self._bilinovel_raw_cache:
            return self._bilinovel_raw_cache[url]
        self._throttle()
        last = None
        for attempt in range(self.retries):
            try:
                kwargs = dict(headers=dict(BILINOVEL_HEADERS), timeout=self.timeout,
                              cookies=dict(BILINOVEL_COOKIES))
                if self.session is None:
                    resp = requests.request("GET", url, **kwargs)
                else:
                    resp = self.session.request("GET", url, **kwargs)
                resp.raise_for_status()
                text = resp.text
                if any(m in text for m in _LINES_TRUNCATED):
                    last = RuntimeError("bilinovel 页面被截断（缺少 night 通行 cookie 或站点限流）")
                    if attempt < self.retries - 1:
                        time.sleep(_backoff(attempt, last))
                        continue
                    raise last
                self._bilinovel_raw_cache[url] = text
                return text
            except requests.RequestException as e:
                last = e
                if attempt < self.retries - 1:
                    time.sleep(_backoff(attempt, e))
        if isinstance(last, Exception):
            raise last
        raise RuntimeError("bilinovel 备用源页面获取失败")

    def _solve_bilinovel_reader_gate(self, url, attempts=4):
        """备用源自身的人机阅读验证：同 session 取图 → OCR → POST challenge/code → 取正文。

        仅在备用源返回「人机阅读验证」页时触发；成功返回完整章节 HTML 并更新缓存，
        失败/识别次数耗尽抛 RuntimeError（不写空页，也不退回乱序内容）。
        """
        from .search_gate import parse_reader_gate, search_attempts_lock_message
        from .captcha_solver import solve_captcha

        url = to_bilinovel_url(url)
        attempts = max(1, int(attempts))
        session = requests.Session()
        try:
            host = urlparse(url).hostname or "www.bilinovel.com"
            session.cookies.set("night", "1", domain=host, path="/")
            base_headers = dict(BILINOVEL_HEADERS)

            def _get(u, referer=None):
                headers = dict(base_headers)
                if referer:
                    headers["Referer"] = referer
                resp = session.get(u, headers=headers, timeout=self.timeout)
                resp.raise_for_status()
                return resp

            try:
                html = _get(url).text
            except Exception as exc:
                raise RuntimeError(f"bilinovel 备用源人机验证页面获取失败：{exc}") from exc

            last_error = None
            for _attempt in range(attempts):
                lock_msg = search_attempts_lock_message(html)
                if lock_msg:
                    raise RuntimeError(lock_msg)
                gate = parse_reader_gate(html, url)
                if gate is None:
                    if any(m in html for m in _LINES_TRUNCATED):
                        raise RuntimeError("bilinovel 备用源正文被截断")
                    self._bilinovel_raw_cache[url] = html
                    return html

                self._throttle()
                code = None
                try:
                    img_resp = _get(gate.image_url, referer=url)
                    code = solve_captcha(img_resp.content)
                except Exception as exc:
                    last_error = exc
                if not code:
                    # 模型不可用/结果非法：不提交，重新拉章节页换一张图。
                    try:
                        html = _get(url).text
                    except Exception as exc:
                        raise RuntimeError(f"bilinovel 备用源刷新验证码失败：{exc}") from exc
                    continue

                form = {"search_challenge": gate.challenge, "search_code": code}
                if gate.searchkey:
                    form["searchkey"] = gate.searchkey
                    form["searchtype"] = gate.searchtype or "all"
                self._throttle()
                try:
                    post = session.post(url, headers={**base_headers, "Referer": url},
                                        data=form, timeout=self.timeout)
                    post.raise_for_status()
                    html = post.text
                except Exception as exc:
                    last_error = exc
                    try:
                        html = _get(url).text
                    except Exception as exc2:
                        raise RuntimeError(f"bilinovel 备用源验证提交失败：{exc2}") from exc2
                    continue

                lock_msg = search_attempts_lock_message(html)
                if lock_msg:
                    raise RuntimeError(lock_msg)
                if not is_reader_gate(html):
                    if any(m in html for m in _LINES_TRUNCATED):
                        raise RuntimeError("bilinovel 备用源正文被截断")
                    self._bilinovel_raw_cache[url] = html
                    return html
                # 仍是验证页：重新 GET 一次拿新 challenge 再试。
                try:
                    html = _get(url).text
                except Exception as exc:
                    last_error = exc

            msg = f"bilinovel 备用源人机阅读验证自动识别未通过（已尝试 {attempts} 次）"
            if last_error:
                msg += f"：{last_error}"
            raise RuntimeError(msg)
        finally:
            try:
                session.close()
            except Exception:
                pass

    def bilinovel_page_urls(self, base_url):
        """列出备用源的一章全部分页（按 ReadParams.url_next 跟随同 cid 的下一页）。"""
        start = to_bilinovel_url(base_url)
        cid, _ = chapter_and_page(start)
        urls, seen = [], set()
        url = start
        while url and url not in seen:
            seen.add(url)
            urls.append(url)
            try:
                html = self._fetch_bilinovel_html(url)
            except Exception:
                break
            if is_reader_gate(html):
                try:
                    html = self._solve_bilinovel_reader_gate(url)
                except Exception:
                    break
            m = re.search(r"url_next\s*:\s*['\"]([^'\"]*)['\"]", html)
            if not m:
                break
            raw_next = m.group(1).replace("\\/", "/")
            nxt = urljoin(url, raw_next)
            ncid, _ = chapter_and_page(nxt)
            if cid is None or ncid != cid:
                break
            if not re.search(re.escape(str(cid)) + r"(?:_\d+)?\.html$", urlparse(nxt).path):
                break
            url = nxt
        return urls

    def _init_order_browser(self):
        if self._order_page is not None:
            return self._order_page
        try:
            from playwright.sync_api import sync_playwright
        except Exception as exc:
            raise RuntimeError(f"bilinovel 正文真序还原需要 playwright：{exc}") from exc
        try:
            self._order_pw = sync_playwright().start()
            self._order_browser = self._order_pw.chromium.launch(
                channel="msedge", headless=True, args=["--disable-gpu"])
            self._order_context = self._order_browser.new_context(
                locale="zh-CN", viewport={"width": 1280, "height": 900},
                ignore_https_errors=True)

            def _route(route):
                try:
                    if route.request.resource_type == "image":
                        route.abort()
                    else:
                        route.continue_()
                except Exception:
                    pass

            self._order_context.route("**/*", _route)
            self._order_page = self._order_context.new_page()
            self._order_page.set_default_timeout(30000)
            # 用 weakref.finalize 而不是 atexit.register(self.close)：后者持有 self 的强引用，
            # 会让 Fetcher（连同无头 Edge）在 launcher.py 这类长驻循环里永不释放。finalize
            # 只持弱引用，main() 返回后对象被回收即自动关闭浏览器；进程退出时同样会触发。
            self._order_finalizer = weakref.finalize(
                self, Fetcher._close_order_resources,
                self._order_page, self._order_context, self._order_browser, self._order_pw)
        except Exception:
            # 初始化中途失败（如 Edge 不存在/启动超时）也要收掉已经启动的 Playwright 驱动，
            # 否则每次重试都会漏一个子进程；此时 finalizer 还没注册，必须显式清理。
            self._close_order_resources(self._order_page, self._order_context,
                                        self._order_browser, self._order_pw)
            self._order_page = None
            self._order_context = None
            self._order_browser = None
            self._order_pw = None
            raise
        return self._order_page

    @staticmethod
    def _close_order_resources(page, context, browser, pw):
        for obj in (page, context, browser):
            if obj is not None:
                try:
                    obj.close()
                except Exception:
                    pass
        if pw is not None:
            try:
                pw.stop()
            except Exception:
                pass

    def close(self):
        """关闭备用源排序浏览器（可重复调用；对象被回收或进程退出时也会自动调用）。"""
        finalizer = self._order_finalizer
        self._order_finalizer = None
        if finalizer is not None:
            try:
                finalizer()  # 触发一次后即失效，重复调用无副作用
            except Exception:
                pass
        else:
            self._close_order_resources(self._order_page, self._order_context,
                                        self._order_browser, self._order_pw)
        self._order_page = None
        self._order_context = None
        self._order_browser = None
        self._order_pw = None

    def _render_bilinovel_html(self, html):
        """把 bilinovel 原始章节 HTML 在无头 Edge 中跑完还原脚本，剔除隐藏诱饵段后取真序。

        返回 (title, paras, image_urls)；页面无正文容器/无内容返回 None。
        """
        page = self._init_order_browser()
        try:
            root = etree.HTML(html)
            box = root.xpath('//*[@id="acontent"]')
            raw_n = len(box[0].xpath(".//p")) if box else 0
        except Exception:
            raw_n = 0
        safe = html.replace("window.location.replace", "console.log")
        safe = safe.replace('src="/', 'src="https://www.bilinovel.com/')
        safe = safe.replace("src='/", "src='https://www.bilinovel.com/")
        safe = safe.replace('href="/', 'href="https://www.bilinovel.com/')
        safe = safe.replace("href='/", "href='https://www.bilinovel.com/")
        fd, tmp_name = tempfile.mkstemp(prefix="linovelib_order_", suffix=".html")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(safe)
            try:
                page.goto(Path(tmp_name).resolve().as_uri(),
                          wait_until="domcontentloaded", timeout=30000)
                page.wait_for_selector("#acontent", state="visible", timeout=8000)
            except Exception:
                return None
            # 正常文本页脚本会插入 20 个 transform:matrix(0,0,0,0,0,0) 的诱饵并还原真序；
            # 等诱饵出现即说明脚本已执行（插图页 raw_n<=20 不洗牌，短暂等待后直接取）。
            started = time.time()
            deadline = started + 6.0
            saw_zero = False
            while time.time() < deadline:
                try:
                    state = page.evaluate(
                        """() => {
                          const b = document.getElementById('acontent');
                          if (!b) return null;
                          const ps = [...b.querySelectorAll('p')];
                          let zero = 0;
                          for (const el of ps) {
                            const t = getComputedStyle(el).transform;
                            if (t === 'matrix(0, 0, 0, 0, 0, 0)' || getComputedStyle(el).display === 'none') zero++;
                          }
                          return {n: ps.length, zero: zero};
                        }"""
                    )
                except Exception:
                    state = None
                if state and state.get("zero", 0) > 0:
                    saw_zero = True
                    break
                if raw_n <= 20 and time.time() - started >= 0.7:
                    break
                page.wait_for_timeout(160)
            if raw_n > 20 and not saw_zero:
                raise RuntimeError("bilinovel 正文排序脚本未生效，拒绝写入可能乱序的内容")
            res = page.evaluate(
                """() => {
                  const box = document.getElementById('acontent');
                  if (!box) return null;
                  // 站点广告节点与提示条不属于正文。
                  box.querySelectorAll('.csgo, .cgo, .co, .google-auto-placed, ins.adsbygoogle, center').forEach(el => el.remove());
                  // 剔除被脚本隐藏的诱饵段（display/visibility/opacity/零矩阵变换）。
                  const els = [...box.querySelectorAll('*')].reverse();
                  for (const el of els) {
                    const cs = getComputedStyle(el);
                    if (cs.display === 'none' || cs.visibility === 'hidden' ||
                        cs.opacity === '0' || cs.transform === 'matrix(0, 0, 0, 0, 0, 0)') {
                      el.remove();
                    }
                  }
                  const ps = [...box.querySelectorAll('p')]
                    .map(el => (el.textContent || '').trim()).filter(Boolean);
                  const imgs = [...box.querySelectorAll('img')]
                    .map(el => el.getAttribute('data-src') || el.getAttribute('src') || '')
                    .filter(u => u && !u.startsWith('data:') && !u.includes('sloading'))
                    .map(u => u.startsWith('//') ? 'https:' + u :
                               (u.startsWith('/') ? 'https://www.bilinovel.com' + u : u));
                  const t = document.getElementById('atitle');
                  return {title: t ? (t.textContent || '').trim() : '', ps: ps, imgs: imgs};
                }"""
            )
        finally:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
        if not res:
            return None
        paras = [p for p in res.get("ps", []) if p]
        imgs = [u for u in res.get("imgs", []) if u]
        if not paras and not imgs:
            return None
        return res.get("title") or "", paras, imgs

    def _get_bilinovel_page_body(self, url):
        try:
            html = self._fetch_bilinovel_html(url)
        except Exception:
            return "", [], []
        if is_reader_gate(html):
            html = self._solve_bilinovel_reader_gate(url)
        try:
            res = self._render_bilinovel_html(html)
        except RuntimeError:
            raise
        except Exception:
            return "", [], []
        if not res:
            return "", [], []
        title, paras, imgs = res
        if any(m in "\n".join(paras) for m in _LINES_TRUNCATED):
            raise RuntimeError("bilinovel 备用源正文被截断")
        return title, paras, imgs

    def _throttle(self):
        if self.delay:
            time.sleep(self.delay)

    def get(self, url, method="GET", browser=False, **kw):
        self._throttle()
        headers = dict(kw.pop("headers", {}))
        defaults = BROWSER_HEADERS if browser else IMAGE_HEADERS
        for k, v in defaults.items():
            headers.setdefault(k, v)
        if browser:
            # 人机阅读验证的通行 cookie 与验证时的 User-Agent 绑定：两者必须配套发送。
            reader = self._active_reader_session()
            if reader:
                headers["User-Agent"] = reader["ua"]
                headers["Cookie"] = reader_cookie_header(reader)
        # 每请求尽量用全新连接，避免服务器保持 keep-alive 而被复用产生 ReadTimeout
        headers.setdefault("Connection", "close")
        last = None
        for attempt in range(self.retries):
            try:
                if self.session is None:
                    resp = requests.request(method, url, timeout=self.timeout,
                                            headers=headers, **kw)
                else:
                    resp = self.session.request(method, url, timeout=self.timeout,
                                                headers=headers, **kw)
                if _is_cloudflare_block(resp):
                    # 整本小说的页面被站点防火墙按 URL 规则封禁：不是瞬时错误，重试/换头/唤
                    # 浏览器都无解。立即停止并对用户给出明确提示，而不是当作坏页反复重试——
                    # 否则一整个编号的所有页码都会各自重试 retries 次，白白拖延并刷屏。
                    raise CloudflareBlockedError(
                        f"{url} 被站点 Cloudflare 防火墙拦截（403 Attention Required）")
                resp.raise_for_status()
                return resp
            except requests.RequestException as e:
                last = e
                if attempt < self.retries - 1:
                    time.sleep(_backoff(attempt, e))
        raise last

    def get_html(self, url, **kw):
        # 页面请求用完整浏览器头，规避站点对脚本式请求的正文截断
        text = self.get(url, browser=True, **kw).text
        if not is_reader_gate(text):
            return text
        # 章节页返回 HTTP 200 的「人机阅读验证」页：不是空页/坏页，不能靠快速重试撞过去。
        if not self.allow_reader_verification:
            raise ReaderVerificationRequired(
                "章节页被站点的人机阅读验证（图片验证码）拦截，当前抓取器未开启交互验证。")
        if self._reader_declined:
            raise ReaderVerificationRequired(
                "本次运行已放弃人机阅读验证（验证窗口被关闭或等待超时）；"
                "请重新运行下载，并在弹出的 Edge 窗口里输入验证码完成验证。")
        try:
            obtain_reader_verification(url, timeout=self.reader_timeout,
                                       state_path=self.reader_state_path)
        except ReaderVerificationRequired:
            self._reader_declined = True
            raise
        # 带上刚保存的 UA + cookie 重试同一 URL（get 每次都会重新读取会话文件）。
        text = self.get(url, browser=True, **kw).text
        if not is_reader_gate(text):
            return text
        raise ReaderVerificationRequired(
            "已完成人机阅读验证，但章节页仍返回验证码页（通行 cookie 可能已失效或与请求不匹配）；"
            "请重试下载。")

    def get_bytes(self, url, **kw):
        # 图片请求只带 UA + Referer（防盗链）
        return self.get(url, browser=False, **kw).content

    def is_valid_image(self, data):
        try:
            Image.open(io.BytesIO(data)).verify()
            return True
        except Exception:
            return False
