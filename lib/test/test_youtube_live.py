"""Historical player-response live-status fixture parsing."""

from parsehub.provider_api.youtube_video import _is_live


def _player(**details) -> dict:  # noqa: ANN003 - 拼测试数据
    return {"videoDetails": details}


def test_videodetails_is_live():
    assert _is_live(_player(videoId="x", isLive=True)) is True


def test_live_content_with_zero_length():
    """isLiveContent 且 lengthSeconds=0 —— 正在直播"""
    assert _is_live(_player(videoId="x", isLiveContent=True, lengthSeconds="0")) is True


def test_live_now_in_microformat():
    data = {
        "videoDetails": {"videoId": "x", "lengthSeconds": "0"},
        "microformat": {"playerMicroformatRenderer": {"liveBroadcastDetails": {"isLiveNow": True}}},
    }
    assert _is_live(data) is True


def test_finished_broadcast_is_not_live():
    """下播后的录播: 有 liveBroadcastDetails 但 lengthSeconds > 0"""
    data = {
        "videoDetails": {"videoId": "x", "lengthSeconds": "7200"},
        "microformat": {"playerMicroformatRenderer": {"liveBroadcastDetails": {"isLiveNow": False}}},
    }
    assert _is_live(data) is False


def test_normal_video_is_not_live():
    assert _is_live(_player(videoId="x", lengthSeconds="213")) is False
    assert _is_live({}) is False
