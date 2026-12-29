"""把弹出的验证码 Edge 窗口带到前台（Windows，best-effort）。

Playwright 的 page.bring_to_front() 在由后台子进程（WPF 桥接 / 计划任务）拉起浏览器时，
Windows 的前台锁定策略可能拒绝它，用户只看到任务栏多了一个 Edge 图标而不知道要填验证码。
这里按窗口标题（「搜索验证」/「人机阅读验证」）找到那个可见的 Edge 顶层窗口，
用 AttachThreadInput + Alt 键解锁的常见做法请求前台焦点。失败静默返回 False。
"""

from __future__ import annotations

import sys

CAPTCHA_TITLES = ("搜索验证", "人机阅读验证")


def find_captcha_windows(titles=CAPTCHA_TITLES):
    """返回所有可见、标题包含任一关键字的顶层窗口 [(hwnd, title)]（按 Z 序自上而下）。"""
    if sys.platform != "win32":
        return []
    try:
        import ctypes
        from ctypes import wintypes
    except Exception:
        return []
    try:
        user32 = ctypes.windll.user32
        found = []
        EnumProc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        user32.EnumWindows.argtypes = [EnumProc, wintypes.LPARAM]
        user32.EnumWindows.restype = wintypes.BOOL
        user32.IsWindowVisible.argtypes = [wintypes.HWND]
        user32.IsWindowVisible.restype = wintypes.BOOL
        user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
        user32.GetWindowTextLengthW.restype = ctypes.c_int
        user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
        user32.GetWindowTextW.restype = ctypes.c_int

        def _cb(hwnd, _lparam):
            try:
                if user32.IsWindowVisible(hwnd):
                    n = user32.GetWindowTextLengthW(hwnd)
                    if n > 0:
                        buf = ctypes.create_unicode_buffer(n + 1)
                        user32.GetWindowTextW(hwnd, buf, n + 1)
                        title = buf.value
                        if any(t in title for t in titles):
                            found.append((hwnd, title))
            except Exception:
                pass
            return True

        user32.EnumWindows(EnumProc(_cb), 0)
        return found
    except Exception:
        return []


def bring_captcha_window_to_front(titles=CAPTCHA_TITLES):
    """尝试把最新的验证码窗口置于前台；成功返回 True。"""
    if sys.platform != "win32":
        return False
    try:
        import ctypes
        from ctypes import wintypes
    except Exception:
        return False
    try:
        windows = find_captcha_windows(titles)
        if not windows:
            return False
        hwnd = windows[0][0]
        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
        user32.GetForegroundWindow.restype = wintypes.HWND
        user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.c_void_p]
        user32.GetWindowThreadProcessId.restype = wintypes.DWORD
        user32.AttachThreadInput.argtypes = [wintypes.DWORD, wintypes.DWORD, wintypes.BOOL]
        user32.AttachThreadInput.restype = wintypes.BOOL
        user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
        user32.ShowWindow.restype = wintypes.BOOL
        user32.SetForegroundWindow.argtypes = [wintypes.HWND]
        user32.SetForegroundWindow.restype = wintypes.BOOL
        user32.keybd_event.argtypes = [ctypes.c_ubyte, ctypes.c_ubyte, wintypes.DWORD, ctypes.c_void_p]
        user32.keybd_event.restype = None
        kernel32.GetCurrentThreadId.restype = wintypes.DWORD

        # 模拟一次 Alt 键按下，让本进程具备请求前台焦点的资格。
        user32.keybd_event(0x12, 0, 0, None)
        fg = user32.GetForegroundWindow()
        fg_tid = user32.GetWindowThreadProcessId(fg, None)
        cur_tid = kernel32.GetCurrentThreadId()
        attached = bool(user32.AttachThreadInput(cur_tid, fg_tid, True)) if fg_tid else False
        try:
            user32.ShowWindow(hwnd, 9)  # SW_RESTORE
            ok = bool(user32.SetForegroundWindow(hwnd))
        finally:
            if attached:
                user32.AttachThreadInput(cur_tid, fg_tid, False)
            user32.keybd_event(0x12, 0, 2, None)
        # Alt 键解锁有时会让 Edge 把焦点停在浏览器「…」菜单上；补一个 Esc 关掉它，
        # 调用方随后会用 Playwright 把焦点放回页面里的验证码输入框。
        user32.keybd_event(0x1B, 0, 0, None)
        user32.keybd_event(0x1B, 0, 2, None)
        return ok
    except Exception:
        return False
