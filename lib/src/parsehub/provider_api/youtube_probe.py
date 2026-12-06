"""Pinned yt-dlp hook: defer media formats, never metadata or session checks.

Keep this in the private worker. The two overridden hooks and the JS director
are private APIs of the exact version pinned in lib/pyproject.toml.
"""
from collections.abc import Callable, Iterator
from time import monotonic_ns
from typing import Any

from yt_dlp.extractor.youtube import YoutubeIE
from yt_dlp.version import __version__

SUPPORTED_VERSION = "2026.11.23"


def elapsed_ms(start: int) -> float:
    return (monotonic_ns() - start) / 1_000_000


class TimedYoutubeIE(YoutubeIE):
    def __init__(self, timing: dict[str, float], *, defer_formats: bool, log: Any):
        super().__init__()
        self.timing = timing
        self.defer_formats = defer_formats
        self.session_log = log
        self.deferred_id: str | None = None
        self.upcoming_id: str | None = None

    @classmethod
    def ie_key(cls) -> str:
        # Replace only this downloader's YouTube extractor; no global/plugin override.
        return "Youtube"

    def _measure(self, key: str, call: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        start = monotonic_ns()
        try:
            return call(*args, **kwargs)
        finally:
            self.timing[key] = self.timing.get(key, 0) + elapsed_ms(start)

    def _initial_extract(self, *args: Any, **kwargs: Any) -> Any:
        return self._measure("initial_ms", super()._initial_extract, *args, **kwargs)

    def _download_initial_webpage(self, *args: Any, **kwargs: Any) -> Any:
        return self._measure("webpage_ms", super()._download_initial_webpage, *args, **kwargs)

    def _download_initial_data(self, *args: Any, **kwargs: Any) -> Any:
        return self._measure("initial_data_ms", super()._download_initial_data, *args, **kwargs)

    def _extract_player_responses(self, *args: Any, **kwargs: Any) -> Any:
        return self._measure("player_ms", super()._extract_player_responses, *args, **kwargs)

    def _extract_m3u8_formats_and_subtitles(self, *args: Any, **kwargs: Any) -> Any:
        return self._measure("manifest_ms", super()._extract_m3u8_formats_and_subtitles, *args, **kwargs)

    def _extract_mpd_formats_and_subtitles(self, *args: Any, **kwargs: Any) -> Any:
        return self._measure("manifest_ms", super()._extract_mpd_formats_and_subtitles, *args, **kwargs)

    def _extract_formats_and_subtitles(
        self, video_id: str, player_responses: list[dict[str, Any]], player_url: str | None,
        live_status: str | None, duration: int | None,
    ) -> Iterator[dict[str, Any]]:
        start = monotonic_ns()
        self.timing.setdefault("ejs_ms", 0)
        self.timing.setdefault("manifest_ms", 0)
        self.timing.setdefault("deferred", 0)
        self.deferred_id = self.upcoming_id = None
        try:
            matching = [p for p in player_responses
                        if (p.get("videoDetails") or {}).get("videoId") == video_id
                        and (p.get("videoDetails") or {}).get("title")]
            drm = any((p.get("streamingData") or {}).get("licenseInfos") for p in player_responses)
            upcoming = (live_status == "is_upcoming" and not drm
                        and any((p.get("videoDetails") or {}).get("isUpcoming") is True
                                and (p.get("playabilityStatus") or {}).get("status") in ("LIVE_STREAM_OFFLINE", "OK")
                                for p in matching))
            if upcoming:
                self.upcoming_id = video_id
            playable = (not self.session_log.refused and not drm
                        and live_status in ("not_live", "was_live", "is_live")
                        and (live_status == "is_live" or (duration is not None and duration > 0))
                        and any((p.get("playabilityStatus") or {}).get("status") == "OK" for p in matching))
            # An explicitly scheduled, matching video has metadata but no playable media.
            if self.defer_formats and (upcoming or playable):
                self.deferred_id = video_id
                self.timing["deferred"] = 1
                # In 2026.11.23 the final item is the automatic-captions dict.
                # _real_extract still builds title, description, channel, dates, etc.
                yield {}
                return

            # Full probe fallback and native download: delegate without changing the
            # formats, clients or JS runtime. Count only the synchronous bulk solver.
            director = self._jsc_director
            solve = director.bulk_solve

            def timed_solve(*args: Any, **kwargs: Any) -> Any:
                solve_start = monotonic_ns()
                try:
                    return solve(*args, **kwargs)
                finally:
                    self.timing["ejs_ms"] += elapsed_ms(solve_start)

            director.bulk_solve = timed_solve
            try:
                yield from super()._extract_formats_and_subtitles(
                    video_id, player_responses, player_url, live_status, duration)
            finally:
                director.bulk_solve = solve
        finally:
            self.timing["formats_ms"] = self.timing.get("formats_ms", 0) + elapsed_ms(start)


def install_timed_extractor(
    ydl: Any, timing: dict[str, float], *, defer_formats: bool, log: Any,
) -> TimedYoutubeIE | None:
    # Falling back to stock yt-dlp on future versions is safer than guessing a private API.
    if __version__ != SUPPORTED_VERSION:
        return None
    ie = TimedYoutubeIE(timing, defer_formats=defer_formats, log=log)
    ydl.add_info_extractor(ie)
    return ie
