"""Maintenance regressions: exercise failures without contacting third-party sites."""

import io
import json
import sys

import pytest

import wpf_bridge


def test_novel_resolve_reports_search_failure_as_json(monkeypatch):
    output = io.StringIO()
    monkeypatch.setattr(sys, "__stdout__", output)

    def fail_search(*args, **kwargs):
        raise RuntimeError("搜索服务连接失败")

    monkeypatch.setattr(wpf_bridge, "resolve_hits_json", fail_search)
    assert wpf_bridge.run_resolve("测试书名") == 1
    assert json.loads(output.getvalue()) == {
        "kind": "search_error", "message": "搜索服务连接失败"
    }


def test_epub_output_creates_missing_parent_directories(tmp_path, monkeypatch):
    from ebooklib import epub
    import linovelib.epub_builder as builder
    from linovelib.models import Novel, Volume, Chapter

    monkeypatch.setattr(builder, "CACHE_DIR", tmp_path / "cache")
    novel = Novel(id="maintenance", title="测试书", author="测试", volumes=[
        Volume(title="第一卷", chapters=[Chapter(id="1", url="fixture://1", title="序", html="<p>正文</p>")])])
    output = tmp_path / "new" / "nested" / "book.epub"
    builder.build_epub(novel, output)
    book = epub.read_epub(str(output))
    assert "正文" in book.get_item_with_href("vol1_ch1.xhtml").get_content().decode("utf-8")


@pytest.mark.parametrize("comic", [False, True], ids=["novel", "comic"])
@pytest.mark.parametrize("outcome", ["failure", "empty", "hits"])
def test_resolve_protocol_preserves_results_and_cleanup(monkeypatch, capsys, comic, outcome):
    import linovelib.render as novel_render
    import comic.fetcher as comic_fetcher

    output = io.StringIO()
    monkeypatch.setattr(sys, "__stdout__", output)
    closed = []

    class Resource:
        def __init__(self, **kwargs):
            pass

        def close(self):
            closed.append(True)
            raise RuntimeError("cleanup must not mask the search result")

    monkeypatch.setattr(novel_render, "RenderFetcher", Resource)
    monkeypatch.setattr(comic_fetcher, "ComicFetcher", Resource)
    hits = [{"kind": "search_hit", "id": "42", "title": "测试", "exact": True}]

    def search(*args, **kwargs):
        print("fixture diagnostic")
        if outcome == "failure":
            raise RuntimeError("搜索服务连接失败")
        return hits if outcome == "hits" else []

    monkeypatch.setattr(wpf_bridge, "comic_resolve_hits_json" if comic else "resolve_hits_json", search)
    code = (wpf_bridge.run_comic_resolve if comic else wpf_bridge.run_resolve)("测试")
    rows = [json.loads(line) for line in output.getvalue().splitlines()]
    assert closed == [True]
    assert "fixture diagnostic" in capsys.readouterr().err
    if outcome == "failure":
        assert code == 1
        assert rows == [{"kind": "search_error", "message": "搜索服务连接失败"}]
    else:
        assert code == 0
        expected_hits = hits if outcome == "hits" else []
        assert rows == expected_hits + [{"kind": "search_done", "total": len(expected_hits)}]

