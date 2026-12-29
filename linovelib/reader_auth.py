"""人机阅读验证：用可见 Edge 窗口完成图片验证码，保存阅读通行 cookie。

站点在短时间大量读取章节后，会对章节页 /novel/{id}/{cid}.html 返回 HTTP 200 的
「人机阅读验证」页（图片验证码）。纯 requests 下载器没有浏览器会话，会把它当成
空页反复重试并最终让整章失败。

验证流程（实测 2026-12-29）：
  1. 可见 Edge 打开被拦的章节 URL，页面显示 4 位图片验证码 + challenge 令牌；
  2. 用户输入验证码并点击「继续阅读」，表单 POST 回同一 URL；
  3. 通过后站点种下 cookie `jieqiReaderVerified=...`（HttpOnly，有效期 24 小时），
     并直接返回当前章节正文页；
  4. 该 cookie 与 User-Agent 绑定：requests 必须同时带上验证时的 UA 与 cookie，
     否则章节页仍返回验证码页（实测换回 Chrome/120 UA 即被拦）。

本模块负责第 1-3 步（可见浏览器 + 轮询等待）并把 {ua, cookie, expires} 原子写入
`_tmp_dl/browser_session/reader_session.json`，供 Fetcher 的 requests 请求复用。
"""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

from .paths import CACHE_DIR
from .search_gate import READER_VERIFIED_COOKIE, parse_reader_gate

READER_STATE_PATH = CACHE_DIR / "browser_session" / "reader_session.json"


class ReaderVerificationRequired(Exception):
    """人机阅读验证未完成（窗口被关闭/超时/无法打开），或验证后 cookie 仍未生效。"""


def load_reader_session(path=None):
    """返回仍有效的阅读通行会话 {"ua", "cookie", "expires"}；无效/过期返回 None。"""
    p = Path(path) if path is not None else READER_STATE_PATH
    try:
        if not p.is_file():
            return None
        data = json.loads(p.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return None
        ua = (data.get("ua") or "").strip()
        cookie = (data.get("cookie") or "").strip()
        if not ua or not cookie:
            return None
        exp = data.get("expires")
        if exp is not None:
            exp = float(exp)
            if exp > 0 and exp <= time.time() + 5:
                return None
        return {"ua": ua, "cookie": cookie, "expires": exp}
    except Exception:
        return None


def save_reader_session(session, path=None):
    """原子写入会话文件（失败返回 False，不影响正在进行的请求）。"""
    p = Path(path) if path is not None else READER_STATE_PATH
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_name(f"{p.name}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(session, ensure_ascii=False), encoding="utf-8")
        os.replace(str(tmp), str(p))
        return True
    except Exception:
        return False


def reader_cookie_header(session):
    return f"{READER_VERIFIED_COOKIE}={session['cookie']}"


def _auto_solve_reader_session(url, state_path=None, channel="msedge", attempts=6):
    """无头 Edge + 本地 OCR 自动完成「人机阅读验证」，成功返回会话；失败返回 None（不抛错）。

    无头上下文的 UA 是 HeadlessChrome/159…Edg/159，与站点 cookie 绑定；保存时连同该 UA
    一起写入会话文件，后续纯 requests 请求带同一 UA + cookie 即可继续阅读（实测有效）。
    每次失败/识别非法不退出：点「换一张」刷新图片再识别，最多 attempts 次。
    """
    attempts = max(1, int(attempts))
    try:
        from playwright.sync_api import sync_playwright
        from .captcha_solver import solve_captcha
    except Exception:
        return None
    pw = None
    browser = None
    try:
        try:
            pw = sync_playwright().start()
            browser = pw.chromium.launch(channel=channel, headless=True, args=["--disable-gpu"])
            context = browser.new_context(
                locale="zh-CN", viewport={"width": 1280, "height": 900},
                ignore_https_errors=True)
            page = context.new_page()
            page.set_default_timeout(45000)
            page.goto(url, wait_until="domcontentloaded", timeout=45000)
            page.wait_for_timeout(1000)
        except Exception:
            return None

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
                html = page.content()
                if parse_reader_gate(html) is None:
                    # 首发没有出现验证页（站点这次没拦）或已离开：自动流程拿不到新 cookie，
                    # 交回上层/手动流程处理。
                    return None
                if need_refresh:
                    try:
                        page.click("#refresh-code", timeout=2000)
                        page.wait_for_timeout(600)
                    except Exception:
                        need_reload = True
                        continue
                    need_refresh = False
                png = page.locator("#search-captcha").screenshot(timeout=3000)
            except Exception:
                if attempt == attempts - 1:
                    break
                need_reload = True
                continue
            code = solve_captcha(png)
            if not code:
                if attempt == attempts - 1:
                    break
                try:
                    page.click("#refresh-code", timeout=2000)
                    page.wait_for_timeout(600)
                except Exception:
                    need_reload = True
                continue
            print(f"[人机阅读验证] 本地 OCR 第 {attempt + 1}/{attempts} 次：{code}",
                  file=sys.stderr, flush=True)
            try:
                page.fill("#search_code", code, timeout=3000)
                page.click("button[type=submit]", timeout=3000)
            except Exception:
                need_reload = True
                continue
            # 轮询等待结果：验证页消失且正文容器出现=成功；明确报「验证码错误」则立刻进下一轮。
            deadline = time.time() + 8.0
            solved_html = None
            while time.time() < deadline:
                try:
                    page.wait_for_timeout(350)
                    current = page.content()
                except Exception:
                    continue
                if "验证码错误或已过期" in current:
                    break
                if parse_reader_gate(current) is None and "TextContent" in current:
                    solved_html = current
                    break
            if solved_html is None:
                need_refresh = True
                continue
            cookie_value = None
            cookie_expires = None
            try:
                for c in context.cookies():
                    if c.get("name") == READER_VERIFIED_COOKIE and c.get("value"):
                        cookie_value = c["value"]
                        cookie_expires = c.get("expires")
                        break
            except Exception:
                pass
            if not cookie_value:
                return None
            try:
                ua = page.evaluate("() => navigator.userAgent")
            except Exception:
                ua = None
            if not ua:
                return None
            session = {
                "ua": str(ua),
                "cookie": cookie_value,
                "expires": float(cookie_expires) if cookie_expires else None,
                "saved_at": time.time(),
            }
            save_reader_session(session, state_path)
            return session
        return None
    except Exception:
        return None
    finally:
        try:
            if browser is not None:
                browser.close()
        except Exception:
            pass
        try:
            if pw is not None:
                pw.stop()
        except Exception:
            pass


def obtain_reader_verification(url, timeout=180.0, state_path=None, channel="msedge",
                               auto_solve=True, auto_attempts=6):
    """完成「人机阅读验证」并保存/返回通行会话。

    默认先尝试无头 Edge + 本地 ddddocr 自动识别（不弹窗；通常 1-3 次内通过），
    自动识别不可用或全部失败后，再打开可见 Edge 窗口让用户手动输入。

    成功返回 {"ua", "cookie", "expires"}；无法开窗、用户关窗、超时或最终没拿到
    `jieqiReaderVerified` cookie 时抛 ReaderVerificationRequired（带可行动提示）。
    """
    if auto_solve:
        try:
            auto = _auto_solve_reader_session(url, state_path=state_path, channel=channel,
                                              attempts=auto_attempts)
        except Exception:
            auto = None
        if auto is not None:
            return auto
        print("[人机阅读验证] 自动识别未通过或不可用，切换为可见窗口手动输入…",
              file=sys.stderr, flush=True)
    try:
        from playwright.sync_api import sync_playwright
    except Exception as exc:  # pragma: no cover - 依赖缺失时给出明确原因
        raise ReaderVerificationRequired(
            f"站点要求人机阅读验证，但未安装 playwright（{exc}），无法打开验证窗口。"
            "请执行：pip install -r requirements.txt") from exc

    pw = None
    browser = None
    try:
        pw = sync_playwright().start()
        try:
            browser = pw.chromium.launch(channel=channel, headless=False)
            # 验证页是 max-width:460px 的单栏表单，用紧凑视口 + DSF=1 开窗：
            # Windows 高缩放（本机实测 200%）下，1280 CSS px 的视口会被放大到
            # 2560 物理像素，验证码图片和提交按钮被裁到屏幕右侧之外；520x760 的
            # 小窗在 100%~200% 缩放下都能完整显示输入框、验证码图片和按钮。
            context = browser.new_context(
                locale="zh-CN", viewport={"width": 520, "height": 760},
                device_scale_factor=1, ignore_https_errors=True)
            page = context.new_page()
            page.set_default_timeout(45000)
            page.goto(url, wait_until="domcontentloaded", timeout=45000)
        except Exception as exc:
            raise ReaderVerificationRequired(
                "站点要求人机阅读验证，但无法打开可见的 Edge 浏览器窗口"
                f"（{type(exc).__name__}: {str(exc)[:200]}）。"
                "请确认本机有图形桌面并已安装 Edge，然后重新下载。") from exc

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
            page.locator("#search_code").focus(timeout=1500)
        except Exception:
            pass

        announced = False
        deadline = time.time() + float(timeout)
        html = ""
        while time.time() < deadline:
            try:
                if page.is_closed():
                    raise ReaderVerificationRequired(
                        "人机阅读验证窗口已关闭，验证未完成；请重新下载（或稍后再试）。")
                html = page.content()
            except ReaderVerificationRequired:
                raise
            except Exception as exc:
                try:
                    closed = page.is_closed()
                except Exception:
                    closed = True
                if closed:
                    raise ReaderVerificationRequired(
                        "人机阅读验证窗口已关闭或浏览器已退出，验证未完成；请重新下载。") from exc
                time.sleep(0.3)
                continue
            if parse_reader_gate(html) is None:
                break
            if not announced:
                print(
                    "[人机阅读验证] 站点要求输入图片验证码后才能继续读取章节。\n"
                    "[人机阅读验证] 已打开 Edge 窗口，请在页面里输入验证码并点击「继续阅读」；"
                    f"自动继续（最多等待 {int(timeout)} 秒）。",
                    file=sys.stderr, flush=True,
                )
                announced = True
            try:
                page.wait_for_timeout(500)
            except Exception:
                time.sleep(0.5)
        else:
            raise ReaderVerificationRequired(
                f"等待人机阅读验证超时（{int(timeout)} 秒），验证未完成；请重新下载。")

        # 页面刚跳回正文时 DOM/cookie 可能还差一拍。
        try:
            page.wait_for_timeout(600)
            html = page.content()
        except Exception:
            pass

        cookie_value = None
        cookie_expires = None
        try:
            for c in context.cookies():
                if c.get("name") == READER_VERIFIED_COOKIE and c.get("value"):
                    cookie_value = c["value"]
                    cookie_expires = c.get("expires")
                    break
        except Exception:
            pass
        if not cookie_value:
            raise ReaderVerificationRequired(
                "已离开人机阅读验证页，但没有拿到阅读通行 cookie（可能验证码未通过或站点限流）；"
                "请稍后重新下载。")
        try:
            ua = page.evaluate("() => navigator.userAgent")
        except Exception:
            ua = None
        if not ua:
            raise ReaderVerificationRequired("无法读取验证浏览器的 User-Agent，验证未完成；请重试。")
        session = {
            "ua": str(ua),
            "cookie": cookie_value,
            "expires": float(cookie_expires) if cookie_expires else None,
            "saved_at": time.time(),
        }
        save_reader_session(session, state_path)
        return session
    finally:
        try:
            if browser is not None:
                browser.close()
        except Exception:
            pass
        try:
            if pw is not None:
                pw.stop()
        except Exception:
            pass
