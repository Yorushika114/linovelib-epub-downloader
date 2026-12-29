"""bilinovel 备用源（桌面版章节下线/权限页）的回归测试，全部离线。"""

import pytest

from linovelib import fetcher as fetcher_mod
from linovelib.fetcher import Fetcher, is_chapter_unavailable, to_bilinovel_url
from linovelib.downloader import iter_page_urls
from linovelib.cli import (build_parsed_args, choose_volumes_by_numbers,
                           volume_title_number)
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
