"""Decode two simultaneous light/sound cues before accepting a SABR live clip."""
import json
import subprocess
from pathlib import Path
from unittest.mock import Mock

import pytest

from parsehub.provider_api import youtube_native, youtube_sabr


def ffmpeg(*args):
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-xerror", *args], check=True, timeout=15)


def probe(path):
    return subprocess.check_output([
        "ffprobe", "-v", "error", "-show_packets", "-show_entries",
        "format=duration:stream=index,codec_type,codec_name,width,height,start_time:"
        "packet=stream_index,pts_time,duration_time",
        "-of", "json", path,
    ], timeout=10)


@pytest.mark.parametrize(("offset_ms", "rebased"), [(976, False), (-976, False), (0, False), (976, True)])
def test_live_sync(tmp_path, monkeypatch, offset_ms, rebased):
    monkeypatch.chdir(tmp_path)
    # Three 5.76s fragments of 144 frames or 270 AAC packets. Both cues are
    # at broadcast times 14s and 23s. Account for the AAC encoder's priming.
    audio_start = 10 + offset_ms / 1000
    audio_pts = audio_start + 1024 / 48000
    # Local media clocks can start at zero even with distinct SABR start times.
    video_clock, audio_clock = (0, 0) if rebased else (10, audio_start)
    flags = ["-movflags", "+delay_moov+default_base_moof+skip_trailer", "-frag_duration", "5760000"]
    ffmpeg("-f", "lavfi", "-i", "color=black:s=64x48:r=25,drawbox=c=white:t=fill:"
           "enable='between(t,4,4.2)+between(t,13,13.2)'", "-frames:v", "432", "-c:v", "libaom-av1",
           "-cpu-used", "8", "-threads", "2", "-g", "144", *flags, "-output_ts_offset", str(video_clock), "399.mp4")
    ffmpeg("-f", "lavfi", "-i", f"aevalsrc='sin(2*PI*800*t)*(between(t+{audio_pts},14,14.2)"
           f"+between(t+{audio_pts},23,23.2))':s=48000,atrim=end_sample={809 * 1024}", "-c:a", "aac",
           *flags, "-output_ts_offset", str(audio_clock + 1024 / 48000), "140.mp4")

    prepared = {
        "clientName": 2, "poToken": "YWJj",
        "id": "qs4j3lmp0tQ", "liveSeconds": 15, "version": "2.0", "config": "AA==", "ua": "fixture",
        "url": "https://r.googlevideo.com/videoplayback?source=yt_live_broadcast", "proxy": "http://proxy.invalid",
        "formats": [
            {"itag": 399, "mimeType": 'video/mp4; codecs="av01"', "height": 48, "startMs": 10000},
            {"itag": 140, "mimeType": 'audio/mp4; codecs="mp4a"', "audioQuality": "AUDIO_QUALITY_MEDIUM",
             "startMs": 10000 + offset_ms},
        ],
    }
    monkeypatch.setattr(youtube_sabr, "_prepare", Mock(return_value=(prepared, Mock(side_effect=AssertionError))))
    monkeypatch.setattr(youtube_sabr, "_HELPER", youtube_sabr._HELPER.parent / "fixtures/live.mjs")
    timing, diagnostics = {}, {}
    status = youtube_sabr.download_sabr({"id": prepared["id"], "live_seconds": 15}, diagnostics, timing)
    assert status == "ok", diagnostics
    assert timing["overlap_ms"] == 17280 - abs(offset_ms)
    for part, start in [("capture.f1.mp4.part", video_clock), ("capture.f2.m4a.part", audio_clock)]:
        assert float(json.loads(probe(part))["streams"][0]["start_time"]) == pytest.approx(start, abs=0.001)

    report = probe("capture.mp4")
    assert youtube_native._check_tracks(report, 15, live=True) == (64, 48, 15)
    streams = json.loads(report)["streams"]
    assert [track["codec_name"] for track in streams] == ["av1", "aac"]
    assert all(abs(float(track["start_time"])) < 0.001 for track in streams)
    ffmpeg("-i", "capture.mp4", "-map", "0:v", "-vf", "scale=1:1", "-pix_fmt", "gray",
           "-fps_mode", "passthrough", "-f", "rawvideo", "frames", "-map", "0:a", "-f", "u8", "samples")
    frames, samples = Path("frames").read_bytes(), Path("samples").read_bytes()
    assert len(frames) / 25 == pytest.approx(15, abs=0.05)
    assert len(samples) / 48000 == pytest.approx(15, abs=0.05)
    for window, cue in [(0, 14), (8, 23)]:
        flash = next(i for i in range(window * 25, len(frames)) if frames[i] > 192) / 25
        beep = next(i for i in range(window * 48000, len(samples)) if samples[i] > 192) / 48000
        print(f"{offset_ms=} {rebased=} {flash=:.6f} {beep=:.6f} delta_ms={(beep - flash) * 1000:.3f}")
        assert abs(flash - beep) <= 1 / 25
        assert flash == pytest.approx(cue - max(10, audio_start), abs=1 / 25)
