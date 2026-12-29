"""Exercise real download/packaging code with network-free local inputs."""
import io
from pathlib import Path

import pytest
from ebooklib import epub
from PIL import Image

import main
from comic import cli as comic_cli
from comic.models import Comic, Volume, Chapter


FIXTURES = Path(__file__).parent / "fixtures"


def jpeg(color, size=(80, 120)):
    data = io.BytesIO()
    Image.new("RGB", size, color).save(data, format="JPEG")
    return data.getvalue()


def test_novel_cli_local_fixture_to_readable_epub(monkeypatch, tmp_path):
    image = jpeg("red")

    class LocalFetcher:
        retries = 1

        def __init__(self, **kwargs):
            pass

        def get_html(self, url, **kwargs):
            if url.endswith("/3095.html"):
                name = "novel_page.html"
            elif url.endswith("/catalog"):
                name = "catalog_page.html"
            elif "/vol_" in url:
                name = "volume_page.html"
            elif url.endswith("_2.html"):
                name = "chapter_page2.html"
            elif url.endswith(".html") and "/novel/3095/" in url:
                name = "chapter_page.html"
            else:
                raise AssertionError("Unexpected fixture URL: " + url)
            html = (FIXTURES / name).read_text(encoding="utf-8")
            if url.endswith("/154932.html"):
                html = html.replace("</body>", '<a href="154932_2.html">下一页</a></body>')
            return html

        def get_bytes(self, url):
            return image

        def is_valid_image(self, data):
            return data == image

    monkeypatch.setattr(main, "Fetcher", LocalFetcher)
    monkeypatch.setattr(main, "CACHE_DIR", tmp_path / "cache")
    events = []
    out = tmp_path / "local-novel.epub"
    assert main.main(["--novel", "3095", "--volumes", "1", "--out", str(out), "--delay", "0"],
                     observer=events.append) == 0
    assert sum(e.kind == "chapter_finished" for e in events) == 2
    assert any(e.kind == "epub_written" and Path(e.output_path) == out for e in events)
    assert events[-1].kind == "finished"
    book = epub.read_epub(str(out))
    assert book.get_metadata("DC", "title")[0][0] == "败北女角太多了！"
    items = {item.file_name: item for item in book.get_items()}
    assert "第一段文字。" in items["vol1_ch1.xhtml"].get_content().decode("utf-8")
    assert "第二页内容。" in items["vol1_ch2.xhtml"].get_content().decode("utf-8")
    assert any(name.startswith("images/") for name in items)
    print("ARTIFACT_EPUB:", out)


def test_comic_cli_local_fixture_to_ordered_pdf(monkeypatch, tmp_path):
    # PyMuPDF is an optional independent reader, not a downloader dependency.
    fitz = pytest.importorskip("fitz")
    pages = [jpeg("red"), jpeg("blue", (120, 80))]
    closed = []

    class LocalComicFetcher:
        def __init__(self, **kwargs):
            pass

        def get_catalog(self, comic_id):
            return Comic(comic_id, "Local Comic", "Fixture", volumes=[
                Volume(1, "Volume 1", [Chapter(10, "Chapter 1", "fixture://chapter/10")])])

        def fetch_chapter_images(self, comic_id, chapter, progress):
            progress(2, 2)
            return pages, True

        def close(self):
            closed.append(True)

    monkeypatch.setattr(comic_cli, "ComicFetcher", LocalComicFetcher)
    events = []
    assert comic_cli.main(["--comic", "42", "--vol", "1", "--out", str(tmp_path), "--delay", "0"],
                          observer=events.append) == 0
    out = tmp_path / "Local Comic" / "Local Comic 第01卷.pdf"
    assert closed == [True]
    assert any(e.kind == "pdf_written" and Path(e.output_path) == out for e in events)
    assert events[-1].kind == "finished"
    with fitz.open(out) as document:
        assert document.page_count == 2
        first, second = document[0], document[1]
        assert first.rect.height > first.rect.width
        assert second.rect.width > second.rect.height
        for page, expected in [(first, "red"), (second, "blue")]:
            pixmap = page.get_pixmap(colorspace=fitz.csRGB)
            x, y = pixmap.width // 2, pixmap.height // 2
            pixel = pixmap.pixel(x, y)
            if expected == "red":
                assert pixel[0] > 220 and pixel[2] < 30
            else:
                assert pixel[2] > 220 and pixel[0] < 30
    print("ARTIFACT_PDF:", out)
