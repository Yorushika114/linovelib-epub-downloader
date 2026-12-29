"""本地图片验证码识别（ddddocr / onnxruntime，离线 CPU 推理）。

linovelib 的两类验证码（搜索验证 / 人机阅读验证）都是 122x44 的 4 位彩色扭曲字符
（字符集 [A-Za-z0-9]），同一套模型即可识别。ddddocr 是可选依赖：未安装或模型加载
失败时 solve_captcha 返回 None，由上层自动退回「弹出可见 Edge 窗口手动输入」。

用法：
    from linovelib.captcha_solver import solve_captcha, is_available
    code = solve_captcha(png_bytes)     # -> "9642" 或 None（非 4 位字母数字/识别不可用）
"""

from __future__ import annotations

import threading

# 站点输入框 pattern="[A-Za-z0-9]{4}"；把识别范围限制在这 62 个字符，避免模型吐出
# 「一」「〇」等形近汉字（实测未限制时出现过 "一183"）。
ALLOWED_CHARS = "0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ"
_ALLOWED_SET = set(ALLOWED_CHARS)
CODE_LENGTH = 4

_LOCK = threading.Lock()
_OCR = None
_UNAVAILABLE_REASON = None


def normalize_code(raw):
    """把模型输出规整为合法验证码；不是恰好 4 位字母数字时返回 None。"""
    if not isinstance(raw, str):
        return None
    s = "".join(ch for ch in raw.strip() if not ch.isspace())
    if len(s) != CODE_LENGTH or any(ch not in _ALLOWED_SET for ch in s):
        return None
    return s


def _get_ocr():
    """懒加载并复用同一个 ddddocr 实例（模型 ~76MB，初始化一次约 1-2 秒）。"""
    global _OCR, _UNAVAILABLE_REASON
    with _LOCK:
        if _OCR is not None:
            return _OCR
        if _UNAVAILABLE_REASON is not None:
            raise RuntimeError(_UNAVAILABLE_REASON)
        try:
            import ddddocr  # 可选依赖
            ocr = ddddocr.DdddOcr(show_ad=False)
            try:
                ocr.set_ranges(ALLOWED_CHARS)
            except Exception:
                # 旧版 ddddocr 没有 set_ranges：仍可用，只是由 normalize_code 过滤非法字符。
                pass
            _OCR = ocr
            return ocr
        except Exception as exc:
            _UNAVAILABLE_REASON = f"{type(exc).__name__}: {exc}"
            raise RuntimeError(_UNAVAILABLE_REASON) from exc


def is_available():
    try:
        _get_ocr()
        return True
    except Exception:
        return False


def solve_captcha(image_bytes):
    """识别 PNG/JPEG 验证码图片；返回 4 位字母数字字符串，识别不可用/结果非法返回 None。"""
    if not image_bytes:
        return None
    try:
        ocr = _get_ocr()
    except Exception:
        return None
    try:
        with _LOCK:
            raw = ocr.classification(image_bytes)
    except Exception:
        return None
    return normalize_code(raw)
