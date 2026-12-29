"""main 的退出码必须如实反映失败：章节下载失败 / 某卷 EPUB 合成失败时不能再返回 0。"""

import importlib
from pathlib import Path

from linovelib.reader_auth import ReaderVerificationRequired
from linovelib.models import Chapter, Novel, Volume


class _FakeFetcher:
    def __init__(self, **kwargs):
        pass

    def get_html(self, url, **kwargs):
        return "<html/>"


def _vol(title, chapter_ids):
    return Volume(title=title,
                  chapters=[Chapter(id=cid, url=f"u{cid}", title=f"第{cid}章") for cid in chapter_ids])


def _wire(monkeypatch, app, tmp_path, novel, vols, download, build, output_root):
    monkeypatch.setattr(app, "Fetcher", _FakeFetcher)
    monkeypatch.setattr(app, "fetch_novel", lambda nid, fetcher: novel)
    monkeypatch.setattr(app, "parse_catalog", lambda html, nid: vols)
    monkeypatch.setattr(app, "download_chapter", download)
    monkeypatch.setattr(app, "build_epub", build)
    monkeypatch.setattr(app, "NOVEL_DIR", output_root)
    monkeypatch.setattr(app, "CACHE_DIR", tmp_path / "cache")


def test_main_returns_nonzero_when_a_chapter_fails(monkeypatch, tmp_path):
    app = importlib.import_module("main")
    novel = Novel(id="99", title="测试书", author="测试作者")
    vols = [_vol("测试书 1", ["1", "2"])]
    built = []

    def download(ch, nid, fetcher, tmpdir):
        if ch.id == "2":
            raise RuntimeError("模拟网络失败")
        ch.html = "<p>正文</p>"

    def build(sub, out, cover):
        built.append(out)
        return out

    _wire(monkeypatch, app, tmp_path, novel, vols, download, build, tmp_path / "downloads")
    events = []
    rc = app.main(["--novel", "99", "--vol", "all", "--delay", "0"], observer=events.append)
    assert built, "已完成的那一卷仍应生成（部分成品有价值）"
    assert rc == 1, "有章节失败时退出码必须非 0，否则启动器会误报「本次下载完成」"
    assert events[-1].kind == "finished"
    assert events[-1].message == "下载结束，1 章失败。"


def test_main_returns_nonzero_when_one_of_two_volumes_fails_to_build_epub(monkeypatch, tmp_path):
    app = importlib.import_module("main")
    novel = Novel(id="99", title="测试书", author="测试作者")
    vols = [_vol("测试书 1", ["1"]), _vol("测试书 2", ["2"])]
    built = []

    def download(ch, nid, fetcher, tmpdir):
        ch.html = "<p>正文</p>"

    def build(sub, out, cover):
        if "第2卷" in Path(out).name:
            raise RuntimeError("模拟磁盘写满")
        built.append(out)
        return out

    _wire(monkeypatch, app, tmp_path, novel, vols, download, build, tmp_path / "downloads")
    events = []
    rc = app.main(["--novel", "99", "--vol", "all", "--delay", "0"], observer=events.append)
    assert len(built) == 1
    assert rc == 1
    assert events[-1].kind == "finished"
    assert "EPUB 生成失败" in events[-1].message


def test_main_stops_immediately_when_reader_verification_is_aborted(monkeypatch, tmp_path):
    app = importlib.import_module("main")
    novel = Novel(id="99", title="测试书", author="测试作者")
    vols = [_vol("测试书 1", ["1", "2", "3"])]
    attempted = []
    built = []

    def download(ch, nid, fetcher, tmpdir):
        attempted.append(ch.id)
        raise ReaderVerificationRequired("验证窗口已关闭，验证未完成；请重新下载。")

    def build(sub, out, cover):
        built.append(out)
        return out

    _wire(monkeypatch, app, tmp_path, novel, vols, download, build, tmp_path / "downloads")
    events = []
    rc = app.main(["--novel", "99", "--vol", "all", "--delay", "0"], observer=events.append)
    assert rc == 1
    assert attempted == ["1"], "验证已放弃时不应逐章重复弹窗/失败"
    assert built == [], "被验证打断的卷没有完成，不应生成残缺 EPUB"
    assert events[-1].kind == "finished"
    assert events[-1].message == "下载已停止：人机阅读验证未完成。"
