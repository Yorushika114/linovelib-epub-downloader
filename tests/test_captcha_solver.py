"""本地验证码识别模块（ddddocr）的纯函数回归测试，不访问网络。"""

import pytest

from linovelib import captcha_solver
from linovelib.captcha_solver import normalize_code, solve_captcha, is_available


@pytest.mark.parametrize("raw, expected", [
    ("9642", "9642"),
    (" 9 6 4 2 ", "9642"),
    ("aB3d", "aB3d"),
    ("一183", None),      # 实测 ddddocr 未限字符集时会吐出形近汉字
    ("123", None),        # 长度不足
    ("12345", None),      # 长度超出
    ("12/4", None),       # 非字母数字
    ("", None),
    (None, None),
])
def test_normalize_code_filters_non_alnum_and_wrong_length(raw, expected):
    assert normalize_code(raw) == expected


def test_solve_captcha_returns_none_for_empty_or_garbage_bytes():
    assert solve_captcha(b"") is None
    assert solve_captcha(b"not an image at all") is None


def test_is_available_reports_bool_and_does_not_raise_without_dependency(monkeypatch):
    assert isinstance(is_available(), bool)
    monkeypatch.setattr(captcha_solver, "_OCR", None)
    monkeypatch.setattr(captcha_solver, "_UNAVAILABLE_REASON", "simulated missing ddddocr")
    assert is_available() is False
    assert solve_captcha(b"anything") is None


def test_solve_captcha_uses_ocr_classification_and_normalizes(monkeypatch):
    class FakeOcr:
        def __init__(self):
            self.seen = []

        def classification(self, image_bytes):
            self.seen.append(image_bytes)
            return " 9 6 4 2 "

    fake = FakeOcr()
    monkeypatch.setattr(captcha_solver, "_OCR", fake)
    monkeypatch.setattr(captcha_solver, "_UNAVAILABLE_REASON", None)
    assert solve_captcha(b"png") == "9642"
    assert fake.seen == [b"png"]
