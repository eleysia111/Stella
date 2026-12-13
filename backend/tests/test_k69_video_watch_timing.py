"""D28 §11 (K69): fetch window, watching without a total limit, the §11.7 settings.

Fake upstream and clock, real local ffmpeg; no live Bilibili or provider requests."""

import logging
from dataclasses import replace

import pytest

from app import bilibili_video as video
from app import bilibili_watch as watch
from app import surfing
from test_k58_video_watch import BV, VideoUpstream, viewing
from test_k59_video_watch import events, setup_watch
from test_wechat_channel import env  # noqa: F401 (fixture)


# ---- §11.7 settings ---------------------------------------------------------------------------
def test_watch_settings_default_partial_update_and_bounds():
    assert surfing.normalize({})["sources"]["bilibili"]["watch"] == surfing.WATCH_DEFAULTS
    value = surfing.apply_patch({}, {"sources": {"bilibili": {"watch": {"max_height": 480, "frame_count": 16}}}})
    value = surfing.apply_patch(value, {"sources": {"bilibili": {"watch": {"fetch_seconds": 300}}}})
    assert value["sources"]["bilibili"]["watch"] == {**surfing.WATCH_DEFAULTS, "max_height": 480,
                                                     "frame_count": 16, "fetch_seconds": 300}
    for key, bad in (("max_height", 1080), ("max_height", "360"), ("max_download_mb", 11), ("max_download_mb", 201),
                     ("fetch_seconds", 29), ("max_minutes", 61), ("frame_count", 3), ("frame_count", 17),
                     ("model_timeout_seconds", 59), ("frame_count", True), ("other", 1)):
        with pytest.raises(surfing.SettingsInvalid) as invalid:
            surfing.apply_patch({}, {"sources": {"bilibili": {"watch": {key: bad}}}})
        assert invalid.value.field == f"sources.bilibili.watch.{key}"
    with pytest.raises(surfing.SettingsInvalid):
        surfing.apply_patch({}, {"sources": {"bilibili": {"watch": 5}}})
    # A stored value out of range falls back to its default; the others stay.
    stored = {"sources": {"bilibili": {"watch": {"max_download_mb": 999, "max_minutes": 30}}}}
    assert surfing.normalize(stored)["sources"]["bilibili"]["watch"] == {**surfing.WATCH_DEFAULTS, "max_minutes": 30}


def test_patch_route_rejects_a_bad_watch_value(env):
    response = env.patch("/roles/shiroha/surfing", json={"sources": {"bilibili": {"watch": {"max_download_mb": 500}}}})
    assert response.status_code == 422
    assert "sources.bilibili.watch.max_download_mb" in response.text


# ---- §11.7 quality ------------------------------------------------------------------------------
def _dash(*qualities):
    return {"dash": {"video": [{"id": q, "codecid": 7, "bandwidth": q * 1000, "baseUrl": f"https://a.bilivideo.com/{q}"}
                               for q in qualities]}}


@pytest.mark.parametrize("height,qualities,chosen", [
    (360, (16, 32, 64), 16), (480, (16, 32, 64), 32), (720, (16, 32, 64), 64),
    (720, (16, 32), 32), (360, (32, 64), 32),          # nothing at or below → the lowest tier
])
def test_the_highest_tier_not_above_max_height(height, qualities, chosen):
    picked, _audio = video.pick_streams(_dash(*qualities), height)
    assert picked.quality == chosen


# ---- §11.4 download limit -----------------------------------------------------------------------
def test_from_the_start_obeys_max_bytes_and_estimates_what_it_covered(tmp_path, monkeypatch):
    monkeypatch.setattr(video, "CHUNK_BYTES", 100)
    upstream = VideoUpstream(stream=b"\0" * 1000, index_range=(0, 0))
    value, _upstream, _clock = viewing(tmp_path, upstream)
    session = value.session("browse")
    view = session.view(BV)
    stream, _audio = video.pick_streams(session.playurl(BV, view["cid"]))
    stream = replace(stream, bandwidth=800)                 # 100 bytes a second
    with video.VideoTemp() as folder:
        cut = video.download_for_moments(session, stream, [1.0], folder, max_bytes=300)
    assert cut.contiguous and cut.bytes == 300 and cut.covered == pytest.approx(3.0)
    upstream.stream = b"\0" * 250
    with video.VideoTemp() as folder:
        whole = video.download_for_moments(session, stream, [1.0], folder, max_bytes=300)
    assert whole.bytes == 250 and whole.covered == 0.0             # the stream ended: all of it


# ---- §11.1 / §11.2 the two phases ----------------------------------------------------------------
def test_wechat_watch_reports_phases_and_progress(tmp_path, caplog):
    service, _upstream, _clock = setup_watch(tmp_path)
    with caplog.at_level(logging.INFO):
        result = watch.watch(service, BV, role_id="r", settings={}, wechat=True)
        result["report"]("frames", "ok")
    frames = result["attempts"][0]
    assert frames.watched == "frames" and frames.timeout == 240
    assert result["watch_started"] is not None and result["fetch_failed"] is None
    assert result["model_timeout_seconds"] == 240
    steps = [r.step for r in events(caplog, "video_watch_progress")]
    assert steps == ["playurl", "download", "frames", "model"]
    download = events(caplog, "video_watch_progress")[1]
    assert download.bytes > 0 and download.height == 360 and download.elapsed_ms >= 0


def _slow_cdn(upstream, clock, *, after: int, seconds: float):
    """Every CDN request after the first ``after`` moves the service clock past the window."""
    original = upstream.__call__
    count = [0]

    class Slow(type(upstream)):
        def __call__(self, request):
            if request.url.host.endswith(".bilivideo.com"):
                count[0] += 1
                if count[0] > after:
                    clock.now += seconds
            return original(request)
    upstream.__class__ = Slow


def test_nothing_downloaded_in_the_fetch_window_is_network_slow(tmp_path, caplog):
    service, upstream, clock = setup_watch(tmp_path)
    _slow_cdn(upstream, clock, after=0, seconds=500)
    with caplog.at_level(logging.INFO):
        result = watch.watch(service, BV, role_id="r", settings={}, wechat=True)
        result["report"]("text_only", "ok")
    assert [a.watched for a in result["attempts"]] == ["text_only"]
    assert result["fetch_failed"] == "network_slow" and result["watch_started"] is None
    failed = events(caplog, "video_watch_failed")[-1]
    assert failed.reason == "network_slow" and failed.phase == "fetch" and failed.elapsed_ms >= 0


def test_what_arrived_before_the_window_ended_is_watched(tmp_path, caplog):
    service, upstream, clock = setup_watch(tmp_path)
    _slow_cdn(upstream, clock, after=2, seconds=500)          # the index head and one segment arrive
    with caplog.at_level(logging.INFO):
        result = watch.watch(service, BV, role_id="r", settings={}, wechat=True)
    assert result["attempts"][0].watched == "frames"
    assert result["watch_started"] is not None and result["fetch_failed"] is None


def test_settings_reach_the_viewing(tmp_path):
    service, upstream, _clock = setup_watch(tmp_path)
    settings = {"watch": {"frame_count": 4, "model_timeout_seconds": 90, "max_height": 480}}
    result = watch.watch(service, BV, role_id="r", settings=settings, wechat=True)
    assert result["attempts"][0].timeout == 90 and result["model_timeout_seconds"] == 90
    playurl = next(r for r in upstream.requests if r.url.path.endswith("/playurl"))
    assert playurl.url.params["qn"] == "32"


def test_watch_wechat_passes_the_roles_settings_and_no_cutoff(tmp_path, monkeypatch):
    service, _upstream, _clock = setup_watch(tmp_path)
    seen = {}
    service._settings = lambda role_id: {"sources": {"bilibili": {"watch": {"fetch_seconds": 300}}}}
    service.wechat_watch_guard = lambda role_id: None

    def fake(service_, bvid, **kwargs):
        seen.update(kwargs, bvid=bvid)
        return {"attempts": ()}

    monkeypatch.setattr(watch, "watch", fake)
    service.watch_wechat({"bvid": BV}, "r", None)
    assert seen["wechat"] is True and seen["settings"] == {"watch": {"fetch_seconds": 300}}
    assert "frames_deadline" not in seen


def test_progress_and_phase_reach_the_diagnostics_log():
    """D28 §11.5: the new event and its fields survive redaction; nothing else does."""
    from app.runtime_logs import _safe_detail, _SAFE_EVENT_NAMES

    assert "video_watch_progress" in _SAFE_EVENT_NAMES
    record = logging.LogRecord("stella_desktop_api", logging.INFO, __file__, 1, "video_watch_progress", None, None)
    record.__dict__.update(step="download", elapsed_ms=31000, bytes=15728640, height=360, phase="fetch",
                           url="https://www.bilibili.com/video/BV1")
    detail = _safe_detail(record, "video_watch_progress")
    assert detail == {"step": "download", "elapsed_ms": 31000, "bytes": 15728640, "height": 360, "phase": "fetch"}
    record.__dict__.update(phase="somewhere")
    assert "phase" not in _safe_detail(record, "video_watch_progress")
