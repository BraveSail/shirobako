"""Real pinned yt-dlp integration: replace upstream responses, not YoutubeDL."""
import pytest
from yt_dlp import YoutubeDL
from yt_dlp.extractor.youtube import YoutubeIE
from yt_dlp.version import __version__

from parsehub.provider_api.youtube_native import _probe

VIDEO = "3JDi959eXcY"


@pytest.mark.parametrize("live", [False, True])
def test_pinned_library_builds_metadata_without_formats(monkeypatch, live):
    assert __version__ == "2026.11.23", "Review private hook compatibility before updating yt-dlp"

    def no_network(*_args, **_kwargs):
        pytest.fail("offline integration attempted network access or media-format extraction")

    def initial(_ie, *_args, **_kwargs):
        details = {"videoId": VIDEO, "title": "real metadata fixture", "shortDescription": "complete body",
                   "isLive": live, "isLiveContent": live, "channelId": "UC" + "a" * 22,
                   "lengthSeconds": "20", "viewCount": "12"}
        response = {"videoDetails": details, "playabilityStatus": {"status": "OK"},
                    "microformat": {"playerMicroformatRenderer": {
                        "uploadDate": "2026-11-01", "ownerProfileUrl": "https://www.youtube.com/@fixture"}}}
        return None, {}, {}, False, [response], None

    monkeypatch.setattr(YoutubeDL, "urlopen", no_network)
    monkeypatch.setattr(YoutubeIE, "_initial_extract", initial)
    monkeypatch.setattr(YoutubeIE, "_extract_formats_and_subtitles", no_network)
    timing = {}
    result = _probe(VIDEO, None, None, timing=timing)
    assert result["id"] == VIDEO
    # yt-dlp adds a timestamp to active live titles in process_video_result.
    assert result["title"].startswith("real metadata fixture")
    assert result["description"] == "complete body" and result["view_count"] == 12
    assert result["live_status"] == ("is_live" if live else "not_live")
    assert result["duration"] == 20 and result["width"] is None and result["height"] is None
    assert timing["deferred"] == 1 and timing["ejs_ms"] == timing["manifest_ms"] == 0
