"""bilinovel 备用源（桌面版章节下线/权限页）的回归测试，全部离线。"""

import gc
import weakref

import pytest

from linovelib import fetcher as fetcher_mod
from linovelib.fetcher import Fetcher, is_chapter_unavailable, to_bilinovel_url
from linovelib.downloader import iter_page_urls
from linovelib.cli import (build_parsed_args, choose_volumes_by_numbers,
                           parse_volume_number_spec, volume_title_number)
from linovelib.models import Volume


def test_detects_no_readable_chapter_markers_and_maps_domain():
    for marker in ("沒有可閱讀的章節", "没有可阅读的章节", "內容可能審核未通過", "内容可能审核未通过"):
        assert is_chapter_unavailable(f"<div class='TextContent'>{marker}</div>")
    assert not is_chapter_unavailable("<div id='TextContent'><p>正常正文</p></div>")
    assert not is_chapter_unavailable("")

    assert to_bilinovel_url("https://www.linovelib.com/novel/1667/346119.html") == \
        "https://www.bilinovel.com/novel/1667/346119.html"
    assert to_bilinovel_url("https://w.linovelib.com/novel/1667/346119.html") == \
        "https://www.bilinovel.com/novel/1667/346119.html"
    assert to_bilinovel_url("https://www.bilinovel.com/novel/1667/346119.html") == \
        "https://www.bilinovel.com/novel/1667/346119.html"


def test_bilinovel_page_urls_follow_only_same_chapter_pages(monkeypatch):
    pages = {
        "https://www.bilinovel.com/novel/1667/346119.html":
            "<script>var ReadParams={url_next:'/novel/1667/346119_2.html'}</script>",
        "https://www.bilinovel.com/novel/1667/346119_2.html":
            "<script>var ReadParams={url_next:'/novel/1667/346120.html'}</script>",
    }
    f = Fetcher(delay=0, retries=1, timeout=5)
    monkeypatch.setattr(f, "_fetch_bilinovel_html", lambda url, use_cache=True: pages[url])
    urls = f.bilinovel_page_urls("https://www.linovelib.com/novel/1667/346119.html")
    assert urls == [
        "https://www.bilinovel.com/novel/1667/346119.html",
        "https://www.bilinovel.com/novel/1667/346119_2.html",
    ]


def test_iter_page_urls_switches_to_bilinovel_on_desktop_permission_page():
    class FakeFetcher:
        def __init__(self):
            self.fallback_base = None

        def get_html(self, url):
            return "<div class='TextContent'>o(～￣▽￣)～ 沒有可閱讀的章節 內容可能審核未通過或需要足夠的權限</div>"

        def bilinovel_page_urls(self, base_url):
            self.fallback_base = base_url
            return [
                "https://www.bilinovel.com/novel/1667/346119.html",
                "https://www.bilinovel.com/novel/1667/346119_2.html",
            ]

    f = FakeFetcher()
    urls = iter_page_urls("https://www.linovelib.com/novel/1667/346119.html", f)
    assert urls == [
        "https://www.bilinovel.com/novel/1667/346119.html",
        "https://www.bilinovel.com/novel/1667/346119_2.html",
    ]
    assert f.fallback_base == "https://www.linovelib.com/novel/1667/346119.html"


def test_desktop_unavailable_page_fails_fast_without_retry_storm(monkeypatch):
    f = Fetcher(delay=0, retries=8, timeout=5)
    calls = []

    def fake_get_html(url, **kw):
        calls.append(url)
        return "<div id='TextContent'><center>沒有可閱讀的章節 內容可能審核未通過</center></div>"

    monkeypatch.setattr(f, "get_html", fake_get_html)
    with pytest.raises(RuntimeError) as ei:
        f.get_page_body("https://www.linovelib.com/novel/1667/346119.html")
    assert "沒有可閱讀的章節" in str(ei.value)
    assert len(calls) == 1, "确定性权限页不应再重试 8 次（会白等几分钟）"


def test_bilinovel_page_body_returns_ordered_text_and_images(monkeypatch):
    f = Fetcher(delay=0, retries=1, timeout=5)

    def fake_fetch(url, use_cache=True):
        return "<html><body><div id='acontent'><p>滑索。</p></div></body></html>"

    monkeypatch.setattr(f, "_fetch_bilinovel_html", fake_fetch)
    monkeypatch.setattr(f, "_render_bilinovel_html", lambda html: (
        "第1章", ["滑索。", "顺序正确的第二段。"],
        ["https://img3.readpai.com/1/1667/346118/331786.jpg"]))
    title, paras, imgs = f.get_page_body("https://www.bilinovel.com/novel/1667/346119.html")
    assert title == "第1章"
    assert paras == ["滑索。", "顺序正确的第二段。"]
    assert imgs == ["https://img3.readpai.com/1/1667/346118/331786.jpg"]


def _sao_like_volumes():
    """复刻站点真实目录：15 本正卷后插入 3 本特典/短篇，再续 16..29 卷（共 32 项）。"""
    book = "刀剑神域 Sword Art Online"
    titles = [f"{book} {n} 正卷" for n in range(1, 16)]
    titles += [f"{book} BD特典", f"{book} 官方同人志 Material Edition", f"{book} 短篇"]
    titles += [f"{book} {n} Unital Ring" for n in range(16, 30)]
    return [Volume(title=t) for t in titles]


def test_volume_numbers_select_by_printed_number_not_catalog_index():
    vols = _sao_like_volumes()
    assert len(vols) == 32
    # 位置号 29 是实际第 26 卷（老 --volumes 29 的坑）
    assert "26 " in vols[28].title
    picked = choose_volumes_by_numbers(vols, [29], "刀剑神域 Sword Art Online")
    assert len(picked) == 1 and picked[0].title.endswith("29 Unital Ring")
    assert picked[0].title != vols[28].title
    # 第16~18位置是特典/同人志/短篇，按数字 16 应拿到真正的第 16 卷
    picked16 = choose_volumes_by_numbers(vols, [16], "刀剑神域 Sword Art Online")
    assert picked16[0].title.endswith("16 Unital Ring")


def test_volume_title_number_handles_common_label_styles():
    assert volume_title_number(Volume(title="败北女角太多了！ 第8.5卷"), "败北女角太多了！") == "8.5"
    assert volume_title_number(Volume(title="某书 第29卷"), "某书") == "29"
    assert volume_title_number(Volume(title="某书 SSS短篇集"), "某书") is None


def test_volume_numbers_cli_flag_and_missing_number_error():
    args = build_parsed_args(["--novel", "1667", "--volume-numbers", "29"])
    assert args.volume_numbers == "29"
    with pytest.raises(ValueError) as ei:
        choose_volumes_by_numbers(_sao_like_volumes(), [99], "刀剑神域 Sword Art Online")
    assert "未找到" in str(ei.value)


def test_volume_numbers_spec_accepts_decimal_and_integer_ranges():
    assert parse_volume_number_spec("8.5") == ["8.5"]
    assert parse_volume_number_spec("1-3,8.5,29") == ["1", "2", "3", "8.5", "29"]
    assert parse_volume_number_spec("5-3") == ["3", "4", "5"]
    assert parse_volume_number_spec("") == []
    with pytest.raises(ValueError):
        parse_volume_number_spec("abc")


def test_volume_numbers_select_decimal_volume_by_title():
    vols = [Volume(title="某书 8 正卷"), Volume(title="某书 8.5 短篇集"),
            Volume(title="某书 9 正卷")]
    picked = choose_volumes_by_numbers(vols, ["8.5"], "某书")
    assert [v.title for v in picked] == ["某书 8.5 短篇集"]


def test_fetcher_order_browser_finalizer_releases_resources_on_gc():
    """finalize 只持有弱引用：Fetcher 被回收时关闭页面/上下文/浏览器与 Playwright 驱动。"""
    class Dummy:
        closed = False
        stopped = False

        def close(self):
            self.closed = True

        def stop(self):
            self.stopped = True

    page, context, browser, pw = Dummy(), Dummy(), Dummy(), Dummy()
    f = Fetcher(delay=0)
    f._order_page, f._order_context, f._order_browser, f._order_pw = page, context, browser, pw
    f._order_finalizer = weakref.finalize(
        f, Fetcher._close_order_resources, page, context, browser, pw)
    ref = weakref.ref(f)
    del f
    gc.collect()
    assert ref() is None, "Fetcher 不应被 finalize 强引用而无法回收"
    assert page.closed and context.closed and browser.closed and pw.stopped
