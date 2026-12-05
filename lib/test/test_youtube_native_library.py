"""Native YouTube integration: metadata, route, and visibility contracts."""
import asyncio
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from parsehub.parsers.parser import youtube
from parsehub.provider_api.youtube_video import SabrSource, SelectedStreams, YoutubeVideo
from parsehub.types import VideoFile
from parsehub.utils.helpers import SecretCookie

VIDEO = '3JDi959eXcY'
WATCH = 'https://www.youtube.com/watch?v=' + VIDEO


def test_runtime_parser_has_no_sabr_download_method():
    assert not hasattr(youtube.YtbVideoParseResult, '_download_via_sabr')


@pytest.mark.parametrize('live', [False, True])
def test_routes_both_video_modes_to_the_library(monkeypatch, tmp_path, live):
    # A stale metadata cache can still carry the legacy field; that cannot
    # select the removed backend in either mode.
    value = YoutubeVideo(video_id=VIDEO,title='fixture',duration=0 if live else 20,is_live=live,
                         sabr=SabrSource('https://unused.invalid','unused',()))
    result = youtube.YtbVideoParseResult(info=value,
        selected=SelectedStreams(WATCH,None,1920,1080,value.duration),cookie='LOGIN_INFO=fixture-only')
    dest = tmp_path/'video.mp4'
    native = AsyncMock(return_value=VideoFile(path=str(dest),width=1920,height=1080,duration=15 if live else 20))
    monkeypatch.setattr(youtube,'download_standard_video',native,raising=False)
    if hasattr(youtube.YtbVideoParseResult,'_download_via_sabr'):
        monkeypatch.setattr(youtube.YtbVideoParseResult,'_download_via_sabr',
                            AsyncMock(side_effect=AssertionError('legacy download selected')))
    got = asyncio.run(result._do_download(output_dir=tmp_path, proxy='http://127.0.0.1:8080'))
    assert Path(got.media.path) == dest
    native.assert_awaited_once_with(VIDEO,output_dir=tmp_path,expected_duration=value.duration,
        live_seconds=15 if live else 0,cookie='LOGIN_INFO=fixture-only',proxy='http://127.0.0.1:8080')


def test_parser_uses_library_metadata_and_does_not_publish_signed_urls(monkeypatch):
    native=AsyncMock(return_value={'id':VIDEO,'title':'native fixture','description':'published description',
        'channel':'author','channel_id':'UCfixture','live_status':'is_live','width':1280,'height':720})
    monkeypatch.setattr(youtube,'probe_standard_video',native,raising=False)
    if hasattr(youtube,'fetch_video'):
        monkeypatch.setattr(youtube,'fetch_video',AsyncMock(side_effect=AssertionError('legacy parser selected')))
    parser=youtube.YtbParse(proxy=None,cookie=SecretCookie('LOGIN_INFO=fixture-only'))
    result=asyncio.run(parser.parse(WATCH))
    assert result.info.is_live and result.title=='native fixture' and result.selected.video_url==WATCH
    native.assert_awaited_once_with(VIDEO,cookie='LOGIN_INFO=fixture-only',proxy=None)
