"""Offline regressions for truthful comic completion status."""
import io

import pytest
from PIL import Image

from comic import cli
from comic import fetcher as fetcher_module
from comic.models import Chapter, Comic, Volume
import launcher


@pytest.fixture
def comic_source(monkeypatch):
    data = io.BytesIO()
    Image.new('RGB', (20, 30), 'red').save(data, 'JPEG')
    mode = {'value': 'failed'}

    class Source:
        def __init__(self, **kwargs):
            pass

        def get_catalog(self, cid):
            return Comic(cid, 'Failure fixture', volumes=[Volume(1, 'v1', [
                Chapter(1, 'c1', 'fixture://1'), Chapter(2, 'c2', 'fixture://2')])])

        def fetch_chapter_images(self, cid, chapter, progress):
            if mode['value'] == 'empty':
                return [], True
            if mode['value'] == 'partial' and chapter.id == 1:
                return [data.getvalue()], True
            raise RuntimeError('FIXTURE_CHAPTER_FAILED')

        def close(self):
            pass

    monkeypatch.setattr(cli, 'ComicFetcher', Source)
    monkeypatch.setattr(fetcher_module, 'ComicFetcher', Source)
    return mode


@pytest.mark.parametrize('scenario', ['failed', 'empty', 'partial'])
def test_comic_cli_reports_incomplete_download(comic_source, tmp_path, scenario, capsys):
    comic_source['value'] = scenario
    events = []
    code = cli.main(['--comic', '42', '--vol', '1', '--out', str(tmp_path), '--delay', '0'], observer=events.append)
    assert code == 1
    assert not any(event.kind == 'finished' for event in events)
    assert events[-1].kind == 'worker_failed'
    missing = 1 if scenario == 'partial' else 2
    assert f'缺失 {missing} 章' in events[-1].message
    assert len(list(tmp_path.rglob('*.pdf'))) == (1 if scenario == 'partial' else 0)
    assert '全部完成。' not in capsys.readouterr().out


def test_interactive_comic_does_not_announce_failed_download_as_complete(comic_source, monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(cli, 'MANGA_DIR', tmp_path)
    answers = iter(['2', '42', '1', 'b', 'q'])
    monkeypatch.setattr('builtins.input', lambda _: next(answers))
    assert launcher._menu() == 0
    output = capsys.readouterr().out
    assert '本次漫画下载完成。' not in output
    assert '缺失 2 章' in output


@pytest.mark.parametrize('second', [None, b'invalid-image'])
def test_comic_decoder_rejects_missing_or_undecodable_pages(monkeypatch, second):
    source = fetcher_module.ComicFetcher.__new__(fetcher_module.ComicFetcher)
    monkeypatch.setattr(source, '_blob_decode', lambda data: b'jpeg-page' if data == b'valid-image' else None)
    captured = {'fixture://page-1': b'valid-image'}
    if second is not None:
        captured['fixture://page-2'] = second
    with pytest.raises(fetcher_module.ComicError, match='缺失或解码失败 1 张'):
        source._decode_many(captured, ['fixture://page-1', 'fixture://page-2'])
