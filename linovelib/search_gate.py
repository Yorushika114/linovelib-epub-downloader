"""linovelib 图片验证码页（「搜索验证」与「人机阅读验证」）的识别与解析。

站点自 2026-12 起加了两道同构的图片验证码（都是 HTTP 200 的普通页面，不是 4xx）：

1) 搜索验证：/S6/?searchkey=… 没有有效通行 cookie 时返回（标题「搜索验证」）；
   通过后 30 分钟内搜索免验证（cookie: jieqiSearchVerified_article）。
2) 人机阅读验证：短时间大量阅读章节后，章节页 /novel/{id}/{cid}.html 返回
   （标题「人机阅读验证」）；通过后回到当前阅读页，cookie: jieqiReaderVerified
   （实测有效期 24 小时）。该 cookie 与 User-Agent 绑定，换 UA 即失效。

两类页面共用同一套表单字段：
    searchkey         查询词
    searchtype        all
    search_challenge  本次挑战令牌
    search_code       用户输入的验证码（输入框）
（阅读验证页没有 searchkey/searchtype）
图片地址：
    搜索：/checkcode.php?scope=search&module=article&id={search_challenge}
    阅读：/checkcode.php?scope=search&module=reader&id={search_challenge}

本模块只做纯解析（无网络、无浏览器依赖），供 RenderFetcher 与 resolver 共用。
"""

from __future__ import annotations

from dataclasses import dataclass
import re
from urllib.parse import urljoin

from bs4 import BeautifulSoup

BASE = "https://www.linovelib.com"
SEARCH_URL = BASE + "/S6/"
VERIFIED_COOKIE = "jieqiSearchVerified_article"
READER_VERIFIED_COOKIE = "jieqiReaderVerified"
# 通过验证后该 cookie 的有效期（秒），仅用于展示说明。
VERIFY_WINDOW_SECONDS = 30 * 60

GATE_HELP_MESSAGE = (
    "站点要求完成搜索验证（图片验证码，通过后 30 分钟内搜索免验证）。"
    "请重新搜索：程序会打开浏览器窗口，在页面里输入验证码并点击「验证并搜索」，"
    "完成后会自动继续；也可改用编号直接下载（如 --novel 3095）。"
)
THROTTLE_MESSAGE = (
    "站点限制了搜索频率：两次搜索的间隔时间不得少于 5 秒，请稍等几秒后重试。"
)


class SearchGateError(Exception):
    """搜索被站点的验证/频控挡下，需要用户等待或完成验证。"""


class SearchVerificationRequired(SearchGateError):
    """搜索页是图片验证码页（或验证窗口被关闭/超时），不是「查无此书」。"""


class SearchThrottled(SearchGateError):
    """站点提示两次搜索间隔不足 5 秒。"""


class SearchAttemptsLocked(SearchGateError):
    """搜索验证码错误尝试次数过多，被站点临时锁定（通常需等待 5 分钟）。"""


@dataclass
class SearchGate:
    challenge: str
    image_url: str
    searchkey: str = ""
    searchtype: str = "all"
    prompt: str = "搜索验证"
    kind: str = "search"          # "search" | "reader"


def parse_challenge_page(html, page_url=SEARCH_URL):
    """若 html 是任一类图片验证码页则返回 SearchGate，否则返回 None。

    以表单字段 search_challenge + search_code + 验证码图片三者同时存在为判据，
    不依赖 title 文案（站点文案可能改），也不误伤普通结果页/详情页/正文页。
    """
    if not html or "search_challenge" not in html or "search_code" not in html:
        return None
    try:
        soup = BeautifulSoup(html, "lxml")
    except Exception:
        return None
    challenge_el = soup.find("input", attrs={"name": "search_challenge"})
    code_el = soup.find("input", attrs={"name": "search_code"})
    if challenge_el is None or code_el is None:
        return None
    challenge = (challenge_el.get("value") or "").strip()
    if not challenge:
        return None
    img = soup.find("img", id="search-captcha")
    if img is None:
        for cand in soup.find_all("img", src=True):
            src = cand.get("src") or ""
            if "checkcode.php" in src or "captcha" in src.lower():
                img = cand
                break
    if img is None:
        return None
    src = (img.get("src") or "").strip()
    if not src:
        return None
    searchkey_el = soup.find("input", attrs={"name": "searchkey"})
    searchtype_el = soup.find("input", attrs={"name": "searchtype"})
    title_el = soup.find("title")
    heading = soup.find("h1")
    prompt = ((heading.get_text(strip=True) if heading else "")
              or (title_el.get_text(strip=True) if title_el else "")
              or "搜索验证")
    if searchkey_el is not None or "module=article" in src:
        kind = "search"
    elif "module=reader" in src or "人机阅读验证" in prompt:
        kind = "reader"
    else:
        kind = "search" if "搜索验证" in prompt else "reader"
    return SearchGate(
        challenge=challenge,
        image_url=urljoin(page_url or SEARCH_URL, src),
        searchkey=((searchkey_el.get("value") if searchkey_el else "") or ""),
        searchtype=((searchtype_el.get("value") if searchtype_el else "") or "all"),
        prompt=prompt,
        kind=kind,
    )


def parse_search_gate(html, page_url=SEARCH_URL):
    """若 html 是「搜索验证」页则返回 SearchGate，否则返回 None（阅读验证页返回 None）。"""
    gate = parse_challenge_page(html, page_url)
    return gate if gate is not None and gate.kind == "search" else None


def parse_reader_gate(html, page_url=SEARCH_URL):
    """若 html 是「人机阅读验证」页则返回 SearchGate，否则返回 None。"""
    # 正文页也含 search_code 等字样的情况不存在，但先用标题做廉价前置判断。
    if not html or "人机阅读验证" not in html:
        return None
    gate = parse_challenge_page(html, page_url)
    return gate if gate is not None and gate.kind == "reader" else None


def is_search_gate(html):
    return parse_search_gate(html) is not None


def is_reader_gate(html):
    return parse_reader_gate(html) is not None


def is_search_throttled(html):
    """是否为站点的「两次搜索的间隔时间不得少于 5 秒」错误页。"""
    return bool(html) and "两次搜索的间隔时间不得少于" in html


def search_attempts_lock_message(html):
    """若是「验证码尝试次数过多」临时锁定页，返回面向用户的提示；否则返回 None。"""
    if not html or "验证码尝试次数过多" not in html:
        return None
    m = re.search(r"验证码尝试次数过多[^<]{0,60}", html)
    detail = m.group(0).strip() if m else "验证码尝试次数过多，请稍后重试。"
    return (
        f"搜索验证码错误尝试次数过多，已被站点临时锁定：{detail} "
        "这不是「查无此书」；等待期间可直接输入小说编号（如 1667）并点击「搜索」载入卷列表，按书名选卷下载。"
    )
