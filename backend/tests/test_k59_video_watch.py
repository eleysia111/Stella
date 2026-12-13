"""D28 K59: fake upstream, real local ffmpeg; no live Bilibili/provider requests."""

import io
import json
import logging
import random
from contextlib import closing
import sqlite3
import time
import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace

import httpx
import pytest

from app import (
    bilibili_watch as watch,
    bilibili_video as video,
    video_input_test as probe,
)
from app import person_scope
from app.bilibili import Unavailable
from app.role_ai import ProviderSnapshot
from app.runtime_logs import RuntimeLogBuffer
from stella.surfing import watched_migration
from stella.surfing.pool import ThoughtPool
from test_k58_video_watch import BV, VideoUpstream, viewing
from test_wechat_channel import env  # noqa: F401


class Upstream(VideoUpstream):
    def __init__(self, *, duration=8, audio=False, no_stream=False, hevc=False):
        super().__init__()
        self.duration, self.audio, self.no_stream, self.hevc = (
            duration,
            audio,
            no_stream,
            hevc,
        )

    def __call__(self, request):
        response = super().__call__(request)
        if request.url.path.endswith("/web-interface/view"):
            body = response.json()
            body["data"]["duration"] = self.duration
            return httpx.Response(200, json=body)
        if request.url.path.endswith("/player/wbi/playurl"):
            body = response.json()
            if self.no_stream:
                body["data"]["dash"]["video"] = []
            if self.hevc:
                body["data"]["dash"]["video"] = [
                    r for r in body["data"]["dash"]["video"] if r["codecid"] == 12
                ]
            if not self.audio:
                body["data"]["dash"]["audio"] = []
            return httpx.Response(200, json=body)
        if request.url.host == "i0.hdslb.com" and request.url.path.endswith(".jpg"):
            from PIL import Image

            out = io.BytesIO()
            Image.new("RGB", (1600, 900), "green").save(out, "JPEG")
            return httpx.Response(200, content=out.getvalue())
        return response


def setup_watch(tmp_path, **kwargs):
    service, upstream, clock = viewing(tmp_path, Upstream(**kwargs))
    service.hooks.update(native_ready=lambda: True)
    return service, upstream, clock


def events(caplog, name):
    return [r for r in caplog.records if str(r.msg).split()[0] == name]


@pytest.mark.parametrize(
    "seconds,minutes,frames,count,partial",
    # D28 §11.7: only the first ``max_minutes``; automatic count 8 (≤ 5 min watched) / 12.
    [(300, 10, 0, 8, False), (301, 10, 0, 12, False), (600, 10, 0, 12, False), (1800, 10, 0, 12, True),
     (1801, 30, 0, 12, True), (1799, 30, 0, 12, False), (3600, 5, 0, 8, True), (120, 10, 16, 16, False), (120, 10, 4, 4, False)],
)
def test_frame_plan_and_grid(seconds, minutes, frames, count, partial):
    from PIL import Image

    moments, limited = video.frame_plan(seconds, minutes, frames)
    assert len(moments) == count and limited == partial
    assert moments == sorted(moments) and max(moments) < min(seconds, minutes * 60)
    image = Image.open(
        io.BytesIO(video.storyboard([(s, Image.new("RGB", (256, 144), "red")) for s in moments]))
    )
    assert image.size == (1024, 144 * (count // 4)) and image.format == "JPEG"
    assert image.getpixel((0, 0))[0] < 40  # timestamp background is painted


def test_danmaku_density_samples_phrases_and_safety():
    items = [(1, "repeat")] * 5 + [(17, "second")] * 4 + [(31, "third")] * 3 + [(46, "quiet")]
    summary = video.danmaku_summary(items)
    assert all(s in summary for s in ["00:00", "00:15", "00:30", "刷得最多："])
    assert "quiet" not in summary and len(summary) <= 400
    assert len(video.danmaku_summary([(i, "长" * 100) for i in range(500)])) <= 400
    for body in [
        b"<!DOCTYPE i><i/>",
        b'<!ENTITY x "x"><i/>',
        b"x" * (video.DANMAKU_MAX_BYTES + 1),
        b"<i>",
    ]:
        assert video.parse_danmaku(body) == []
    assert video.parse_danmaku(b'<i><d p="inf">bad</d><d p="nan">bad</d></i>') == []


def test_storyboard_real_decoder_metadata_order_budget_and_cleanup(tmp_path, caplog, monkeypatch):
    monkeypatch.setattr(video, "_temp_root", lambda: tmp_path)
    service, upstream, _ = setup_watch(tmp_path)
    with caplog.at_level(logging.INFO):
        result = watch.watch(service, BV, role_id="r", settings={})
        assert [a.watched for a in result["attempts"]] == ["frames", "text_only"]
        assert not events(caplog, "video_watch_finished")
        result["report"]("frames", "ok")
    (finished,) = events(caplog, "video_watch_finished")
    assert finished.mode == "storyboard" and finished.frames == 8 and finished.audio == "无"
    assert "热评" in result["context"] and "弹幕" in result["context"] and len(result["excerpt"]) <= 600
    paths = upstream.paths()
    assert (
        paths.index("/x/player/wbi/playurl")
        < paths.index("/x/v1/dm/list.so")
        < paths.index("/x/v2/reply/main")
    )
    assert service.remaining() == 60 - len(upstream.requests)
    assert not list(tmp_path.glob("stella-video-*"))
    assert all(r.method == "GET" for r in upstream.requests)
    assert not any("30216" in str(r.url) for r in upstream.requests)


@pytest.mark.parametrize("missing", [False, True])
def test_no_stream_or_decoder_uses_videoshot(tmp_path, caplog, missing):
    service, upstream, _ = setup_watch(tmp_path, no_stream=not missing)

    def decoder():
        raise video.FfmpegMissing()

    with caplog.at_level(logging.INFO):
        result = watch.watch(
            service,
            BV,
            role_id="r",
            settings={},
            ffmpeg_factory=decoder if missing else video.Ffmpeg,
        )
        result["report"]("frames", "ok")
    assert events(caplog, "video_watch_finished")[-1].mode == "videoshot"
    assert events(caplog, "video_frames_fallback")[-1].reason == (
        "decoder_missing" if missing else "no_stream"
    )
    assert not any(r.url.host.endswith(".bilivideo.com") for r in upstream.requests)


@pytest.mark.parametrize("setting", ["disabled", "unsupported"])
def test_no_media_download_when_disabled_or_model_has_no_vision(tmp_path, setting, caplog):
    service, upstream, _ = setup_watch(tmp_path)
    if setting == "unsupported":
        service.hooks["vision"] = lambda: "unsupported"
    with caplog.at_level(logging.INFO):
        result = watch.watch(service, BV, role_id="r", settings={"watch_frames": setting != "disabled"})
        result["report"]("text_only", "ok")
    assert [a.watched for a in result["attempts"]] == ["text_only"]
    assert not any(r.url.host.endswith(".bilivideo.com") for r in upstream.requests)
    assert not any(r.url.path.endswith("/videoshot") for r in upstream.requests)
    if setting == "disabled":
        assert not any(r.url.path.endswith("/playurl") for r in upstream.requests)
        assert events(caplog, "video_watch_failed")[-1].reason == "disabled"


@pytest.mark.parametrize("reason", ["not_ready", "daily_limit", "too_long", "too_large"])
def test_native_preconditions(tmp_path, caplog, reason, monkeypatch):
    service, upstream, _ = setup_watch(tmp_path, duration=301 if reason == "too_long" else 8)
    if reason == "not_ready":
        service.hooks["native_ready"] = lambda: False
    if reason == "too_large":
        monkeypatch.setattr(video, "estimated_bytes", lambda *a: video.NATIVE_MAX_BYTES + 1)
    with caplog.at_level(logging.INFO):
        result = watch.watch(
            service,
            BV,
            role_id="r",
            settings={
                "native_video": True,
                "native_video_daily_limit": 0 if reason == "daily_limit" else 3,
            },
        )
    assert result["attempts"][0].watched == "frames"
    assert events(caplog, "video_native_fallback")[0].reason == reason


@pytest.mark.parametrize("outcome", ["payload_too_large", "timeout", "model_rejected"])
def test_native_is_lazy_fallback_local_only_and_reports_actual_outcome(
    tmp_path, monkeypatch, caplog, outcome
):
    monkeypatch.setattr(video, "_temp_root", lambda: tmp_path)
    service, upstream, _ = setup_watch(tmp_path)
    rejected = []
    service.hooks["model_rejected"] = lambda: rejected.append(1)
    with caplog.at_level(logging.INFO):
        result = watch.watch(service, BV, role_id="r", settings={"native_video": True})
        assert [a.watched for a in result["attempts"]] == [
            "native",
            "frames",
            "text_only",
        ]
        native, fallback, _ = result["attempts"]
        assert native.timeout == 240 and native.blocks[0]["image_url"]["url"].startswith(
            "data:video/mp4;base64,"
        )
        assert fallback.blocks == () and not events(caplog, "video_watch_finished")
        count = len(upstream.requests)
        result["report"]("native", outcome)
        board = fallback.prepare()
        assert board.watched == "frames" and board.timeout == 240  # D28 §11.7 model_timeout_seconds
        result["report"]("frames", "ok")
    assert len(upstream.requests) == count and rejected == ([1] if outcome == "model_rejected" else [])
    assert events(caplog, "video_watch_finished")[-1].mode == "storyboard"
    assert not list(tmp_path.glob("stella-video-*"))
    assert service._state["native"]["r"]["count"] == 1


@pytest.mark.parametrize(
    "hevc,copy_fail,audio",
    [(False, False, False), (False, True, True), (True, False, True)],
)
def test_native_mux_copy_reencode_and_audio(tmp_path, monkeypatch, hevc, copy_fail, audio):
    service, upstream, _ = setup_watch(tmp_path, hevc=hevc, audio=audio)
    session = service.session("browse")
    info = session.view(BV)
    streams = video.pick_streams(session.playurl(BV, info["cid"]))
    calls = []

    def mux(ffmpeg, picture, sound, folder, *, copy, timeout):
        calls.append((copy, sound is not None, timeout))
        if copy and copy_fail:
            raise video.FfmpegFailed("exit")
        out = folder / "out.mp4"
        out.write_bytes(b"video")
        return out

    monkeypatch.setattr(video, "mux", mux)
    with video.VideoTemp(tmp_path) as folder:
        body, whole, reason, has_audio = watch._native(
            session, streams, folder, lambda: object(), time.monotonic() + 60
        )
    assert body == b"video" and reason is None and has_audio == audio
    assert [c[0] for c in calls] == ([False] if hevc else [True, False] if copy_fail else [True])
    assert all(0 < c[2] <= 60 for c in calls)
    for request in upstream.requests:
        if request.url.host.endswith(".bilivideo.com"):
            assert "cookie" not in request.headers


def test_reencode_failure_retains_local_stream(tmp_path, monkeypatch):
    service, upstream, _ = setup_watch(tmp_path, hevc=True)
    session = service.session("browse")
    info = session.view(BV)
    streams = video.pick_streams(session.playurl(BV, info["cid"]))

    def broken(*a, **kw):
        raise video.FfmpegFailed("timeout")

    monkeypatch.setattr(video, "mux", broken)
    with video.VideoTemp(tmp_path) as folder:
        body, whole, reason, _ = watch._native(
            session, streams, folder, lambda: object(), time.monotonic() + 60
        )
        assert body is None and whole.exists() and reason == "reencode_failed"


def test_actual_native_download_limit_and_ranges(tmp_path, monkeypatch):
    monkeypatch.setattr(video, "CHUNK_BYTES", 4)
    stream = video.Stream(("https://cdn.test/v",), 7, 1, None, None)
    calls = []

    class Session:
        media_total = None

        def media(self, label, url, span, size):
            calls.append((span, size))
            return b"x" * size

    with pytest.raises(video.TooLarge):
        video.download_whole(Session(), stream, tmp_path / "v", label="video_segment", budget=[10])
    assert calls == [((0, 3), 4), ((4, 7), 4), ((8, 9), 2)]
    assert (tmp_path / "v").stat().st_size == 10


def test_native_daily_limit_persists_per_role_and_shanghai_day(tmp_path):
    service, upstream, clock = setup_watch(tmp_path)
    clock.now = datetime(2026, 12, 11, 15, 59, tzinfo=timezone.utc).timestamp()
    assert service.take_native("r", 1) and not service.take_native("r", 1)
    assert service.take_native("other", 1)
    again, _, _ = viewing(tmp_path, upstream)
    again._clock = clock
    assert not again.take_native("r", 1)
    clock.now += 60
    assert again.take_native("r", 1)


@pytest.mark.parametrize("reason", ["PAUSED", "BUDGET_EXHAUSTED", "BUSY"])
def test_request_unavailable_is_safe_and_diagnosed(tmp_path, caplog, reason, monkeypatch):
    service, _, _ = setup_watch(tmp_path)

    def fail(*a, **kw):
        raise Unavailable(reason)

    monkeypatch.setattr(service, "_take", fail)
    with caplog.at_level(logging.INFO), pytest.raises(Unavailable):
        watch.watch(service, BV, role_id="r", settings={})
    assert (
        events(caplog, "video_watch_failed")[-1].reason
        == {"PAUSED": "paused", "BUDGET_EXHAUSTED": "budget", "BUSY": "timeout"}[reason]
    )


@pytest.mark.parametrize(
    "text,finish,expected",
    [
        ("红、绿、蓝", "stop", ("passed", None)),
        ("RED green BLUE", "length", ("passed", None)),
        ("蓝绿红", "stop", ("failed", "wrong_order")),
        ("黄红绿蓝", "stop", ("failed", "wrong_order")),
        ("红绿蓝黄", "length", ("passed", None)),
        ("红绿", "length", ("inconclusive", "truncated")),
        ("", "length", ("inconclusive", "truncated")),
        ("", "stop", ("failed", "no_answer")),
        ("红绿", "stop", ("failed", "no_answer")),
        ("黄红绿", "length", ("failed", "wrong_order")),
    ],
)
def test_probe_judgement(text, finish, expected):
    assert probe.judge(text, finish, ["红", "绿", "蓝"]) == expected


def desktop():
    value = {
        "active_provider_id": "p",
        "providers": [{"id": "p", "selected_model": "m", "endpoint": "https://provider.test/v1"}],
    }
    return SimpleNamespace(settings=lambda: value), value


@pytest.fixture
def fresh_probe(monkeypatch):
    monkeypatch.setattr(probe, "_RUNNING", {"busy": False, "started": 0.0})


def fake_clip(colors, folder):
    out = folder / "test.mp4"
    out.write_bytes(b"video")
    return out


@pytest.mark.parametrize(
    "kind,status,reason",
    [
        ("ok", "passed", None),
        ("400", "failed", "rejected"),
        ("500", "inconclusive", "http_error"),
        ("timeout", "inconclusive", "timeout"),
        ("connect", "inconclusive", "http_error"),
        ("bad", "inconclusive", "http_error"),
    ],
)
def test_probe_transport_result_and_secret_free_state(tmp_path, fresh_probe, kind, status, reason):
    desk, _ = desktop()
    colors = []
    requests = []

    def clip(order, folder):
        colors.extend(order)
        return fake_clip(order, folder)

    def handler(request):
        requests.append(request)
        if kind == "timeout":
            raise httpx.ReadTimeout("secret")
        if kind == "connect":
            raise httpx.ConnectError("secret")
        if kind in ("400", "500"):
            return httpx.Response(int(kind), text="secret")
        if kind == "bad":
            return httpx.Response(200, content=b"bad")
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": "、".join(colors)}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 189, "completion_tokens": 8},
            },
        )

    result = probe.run(
        desk,
        tmp_path,
        snapshot=ProviderSnapshot("p", "m", "https://provider.test/v1/chat/completions", "test-secret"),
        transport=httpx.MockTransport(handler),
        make_clip=clip,
        clock=lambda: 1000,
    )
    assert (result["status"], result["reason"]) == (status, reason)
    assert len(requests) == 1
    body = json.loads(requests[0].content)
    assert body["max_tokens"] == 1024 and len(body["messages"]) == 1
    assert body["messages"][0]["content"][1]["image_url"]["url"].startswith("data:video/mp4;base64,")
    assert "test-secret" not in (tmp_path / probe.STATE_NAME).read_text(encoding="utf-8")
    assert result["valid"] and len(set(colors)) == 3


def test_probe_real_clip_color_order_and_temp_cleanup(tmp_path, fresh_probe, monkeypatch):
    from PIL import Image

    monkeypatch.setattr(video, "_temp_root", lambda: tmp_path)
    with video.VideoTemp() as folder:
        ffmpeg = video.Ffmpeg()
        clip = video.color_clip(ffmpeg, ["红", "绿", "蓝"], folder)
        frames = video.extract_frames(
            ffmpeg,
            video.Downloaded([(0, clip)], True, 3, clip.stat().st_size),
            [0.5, 1.5, 2.5],
            folder,
            deadline=time.monotonic() + 20,
        )
        assert len(frames) == 3
        for channel, (_, body) in enumerate(frames):
            rgb = Image.open(io.BytesIO(body)).getpixel((100, 50))
            assert rgb[channel] > max(v for i, v in enumerate(rgb) if i != channel) * 2
    assert not folder.exists()


def test_probe_concurrency_gap_and_distinct_colors(tmp_path, fresh_probe):
    desk, _ = desktop()
    seen = []

    def clip(colors, folder):
        seen.append(colors)
        with pytest.raises(probe.Running):
            probe.run(desk, tmp_path, snapshot=None)
        return fake_clip(colors, folder)

    transport = httpx.MockTransport(lambda r: httpx.Response(400))
    snapshot = ProviderSnapshot("p", "m", "https://provider.test/v1/chat/completions", "")
    for now in [1000, 1060]:
        probe.run(
            desk,
            tmp_path,
            snapshot=snapshot,
            clock=lambda: now,
            transport=transport,
            make_clip=clip,
            rng=random.Random(1),
        )
    assert seen[0] != seen[1]
    with pytest.raises(probe.TooSoon) as exc:
        probe.run(desk, tmp_path, snapshot=snapshot, clock=lambda: 1061)
    assert exc.value.retry_at == probe._iso(1120)


def seed_probe(data):
    probe._write(
        data,
        {
            "status": "passed",
            "reason": None,
            "provider_id": "p",
            "model": "m",
            "endpoint_host": "provider.test",
            "tested_at": "2026-12-11T00:00:00+00:00",
            "elapsed_ms": 1,
            "usage": {},
        },
    )


@pytest.mark.parametrize(
    "field,new,reason",
    [
        ("active_provider_id", "other", "provider_changed"),
        ("selected_model", "other", "model_changed"),
        ("endpoint", "https://other.test/v1", "endpoint_changed"),
    ],
)
def test_probe_binding_invalidation_once(tmp_path, caplog, field, new, reason):
    desk, value = desktop()
    seed_probe(tmp_path)
    assert probe.ready(desk, tmp_path)
    (value if field == "active_provider_id" else value["providers"][0])[field] = new
    with caplog.at_level(logging.INFO):
        assert not probe.ready(desk, tmp_path) and not probe.ready(desk, tmp_path)
    assert [r.reason for r in events(caplog, "video_input_test_invalidated")] == [reason]


def test_only_consecutive_same_day_rejections_void_probe(tmp_path, caplog):
    desk, _ = desktop()
    seed_probe(tmp_path)
    assert not probe.note_model_rejected(tmp_path, clock=lambda: 1000)
    probe.reset_rejections(tmp_path)
    assert not probe.note_model_rejected(tmp_path, clock=lambda: 1000)
    with caplog.at_level(logging.INFO):
        assert probe.note_model_rejected(tmp_path, clock=lambda: 1000)
        assert not probe.ready(desk, tmp_path)
    assert len(events(caplog, "video_input_test_invalidated")) == 1
    seed_probe(tmp_path)
    assert not probe.note_model_rejected(tmp_path, clock=lambda: 1000)
    assert not probe.note_model_rejected(tmp_path, clock=lambda: 1000 + 86400)


def test_routes_and_settings_gate(env, monkeypatch):
    path = "/surfing/video-input-test"
    assert env.get(path).json()["data"] == {"status": "untested"}
    settings = "/roles/shiroha/surfing"
    body = {"sources": {"bilibili": {"native_video": True}}}
    invalid = env.patch(settings, json=body)
    assert invalid.status_code == 422
    assert "视频输入测试" in invalid.json()["error"]["details"]["detail"]
    monkeypatch.setattr(probe, "ready", lambda *a: True)
    result = env.patch(settings, json=body).json()["data"]["sources"]["bilibili"]
    assert result["native_video"] and result["native_video_ready"]
    monkeypatch.setattr(probe, "ready", lambda *a: False)
    result = env.get(settings).json()["data"]["sources"]["bilibili"]
    assert result["native_video"] and not result["native_video_ready"]
    for patch in [
        {"native_video_ready": True},
        {"native_video": 1},
        {"native_video_daily_limit": -1},
        {"native_video_daily_limit": 11},
        {"native_video_daily_limit": True},
    ]:
        assert env.patch(settings, json={"sources": {"bilibili": patch}}).status_code == 422
    for limit in [0, 10]:
        assert (
            env.patch(
                settings,
                json={"sources": {"bilibili": {"native_video_daily_limit": limit}}},
            ).status_code
            == 200
        )
    from app import role_ai

    monkeypatch.setattr(role_ai, "_provider_snapshot", lambda *a: object())

    def running(*a, **kw):
        raise probe.Running()

    monkeypatch.setattr(probe, "run", running)
    assert env.post(path).json()["error"]["code"] == "VIDEO_INPUT_TEST_RUNNING"

    def soon(*a, **kw):
        raise probe.TooSoon(probe._iso(1120))

    monkeypatch.setattr(probe, "run", soon)
    response = env.post(path)
    assert response.status_code == 429
    assert response.json()["error"]["details"]["retry_at"] == probe._iso(1120)
    assert response.json()["error"]["code"] == "VIDEO_INPUT_TEST_TOO_SOON"
    monkeypatch.setattr(probe, "run", lambda *a, **kw: {"status": "passed", "valid": True})
    assert env.post(path).json()["data"] == {"status": "passed", "valid": True}


@pytest.mark.parametrize("watched", ["native", "frames", "text_only"])
def test_watched_field_in_thought_list(env, watched):
    pool = ThoughtPool(env.service.runtime.store)
    pool.add(
        role_id="shiroha",
        source="bilibili",
        url="https://example.test/a",
        title="t",
        excerpt="private",
        thought="x",
        from_entity_id=None,
        now=datetime.now(timezone.utc),
        watched=watched,
    )
    row = env.get("/roles/shiroha/surfing/thoughts").json()["data"]["items"][0]
    assert row["watched"] == watched and "excerpt" not in row


def test_diagnostics_allow_only_contract_values():
    buffer = RuntimeLogBuffer()
    record = logging.LogRecord(
        "stella_desktop_api",
        logging.INFO,
        __file__,
        1,
        "video_watch_finished",
        (),
        None,
    )
    record.__dict__.update(
        trigger="surfing",
        mode="videoshot",
        frames=8,
        audio="无",
        danmaku="有",
        subtitle="无",
        elapsed_ms=1,
        title="secret-title",
        bvid=BV,
        key="secret-key",
    )
    buffer.append_record(record)
    detail = buffer.snapshot()[0]["detail"]
    assert detail["audio"] == "无" and detail["danmaku"] == "有" and detail["mode"] == "videoshot"
    assert "secret" not in str(detail) and BV not in str(detail)
    record.mode = "secret"
    record.audio = "secret"
    buffer.append_record(record)
    assert "mode" not in buffer.snapshot()[-1]["detail"] and "audio" not in buffer.snapshot()[-1]["detail"]


@pytest.mark.parametrize("backup_fails", [False, True])
def test_startup_upgrades_a_k49_database_or_blocks_access(tmp_path, backup_fails):
    from fastapi.testclient import TestClient
    from app.main import create_app
    from app.sidecar_runtime import build_service
    from test_wechat_channel import API_KEY, _KEY

    service = build_service(tmp_path)
    asyncio.run(service.start())
    runtime = service.runtime
    try:
        person_scope._run_thought_pool_migration(runtime)
        with runtime.store.transaction() as tx:
            tx.execute("ALTER TABLE thought_pool DROP COLUMN watched")
            tx.execute(
                "DELETE FROM role_scope_contract_migrations WHERE version=?",
                (watched_migration.VERSION,),
            )
            tx.execute(
                "INSERT INTO thought_pool VALUES ('r','old','bilibili',NULL,'u','t','e','x','pending','[]','a','b')"
            )
        target = tmp_path / person_scope.UPGRADE_BACKUP_DIR / watched_migration.BACKUP_NAME
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.is_file():
            target.unlink()
        if backup_fails:
            target.write_bytes(b"incomplete")
        app = create_app(
            stella_service=service,
            api_key=API_KEY,
            desktop_encryption_key=_KEY,
            channel_autostart=False,
        )
        with TestClient(app, base_url="http://127.0.0.1", headers={"X-API-Key": API_KEY}) as client:
            state = client.get("/api/v1/system/state").json()["data"]["data_upgrade"]
            if backup_fails:
                assert state["state"] == "failed" and state["migration"] == watched_migration.VERSION
                assert client.get("/api/v1/memory?role_id=shiroha").status_code == 503
                assert not watched_migration.has_column(runtime.store._ensure_open())
            else:
                assert state["state"] == "ok"
                assert watched_migration.ready(runtime.store)
                with closing(sqlite3.connect(target)) as snapshot:
                    assert snapshot.execute("SELECT thought_id FROM thought_pool").fetchone() == ("old",)
                    assert not watched_migration.has_column(snapshot)
                assert ThoughtPool(runtime.store).listing("r")[0].watched is None
    finally:
        runtime.close()


def test_missing_native_decoder_uses_preview_before_any_stream_download(tmp_path, caplog):
    service, upstream, _ = setup_watch(tmp_path)

    def missing():
        raise video.FfmpegMissing()

    with caplog.at_level(logging.INFO):
        found = watch.watch(service, BV, role_id="r", settings={"native_video": True}, ffmpeg_factory=missing)
        assert found["attempts"][0].watched == "frames"
        found["report"]("frames", "ok")
    assert events(caplog, "video_native_fallback")[0].reason == "decoder_missing"
    assert events(caplog, "video_watch_finished")[0].mode == "videoshot"
    assert not any(r.url.host.endswith(".bilivideo.com") for r in upstream.requests)


def test_probe_missing_decoder_sends_no_model_request(tmp_path, fresh_probe):
    desk, _ = desktop()

    def missing(colors, folder):
        raise video.FfmpegMissing()

    result = probe.run(
        desk,
        tmp_path,
        snapshot=ProviderSnapshot("p", "m", "https://provider.test", ""),
        make_clip=missing,
        transport=httpx.MockTransport(lambda _: pytest.fail("unexpected request")),
    )
    assert (result["status"], result["reason"]) == ("failed", "decoder_missing")


def test_probe_discards_non_numeric_usage():
    answer, _, usage = probe._answer(
        {"choices": {}, "usage": {"prompt_tokens": "secret", "completion_tokens": False}}
    )
    assert answer == "" and usage == {"prompt_tokens": None, "completion_tokens": None}


def test_media_grants_belong_to_the_current_viewing(tmp_path):
    from app.bilibili import ReadOnlyViolation
    from test_k58_video_watch import CDN

    service, upstream, _ = setup_watch(tmp_path)
    service.credentials.save({"SESSDATA": "fake"})
    service._state["login_state"] = "logged_in"
    current = service.session("browse")
    current.playurl(BV, 123)
    current.danmaku(123)
    current.videoshot(BV)
    for request in upstream.requests:
        if request.url.path.endswith(("/playurl", "/list.so", "/videoshot")):
            assert "cookie" not in request.headers
    budget = service.remaining()
    with pytest.raises(ReadOnlyViolation):
        service.session("browse").media("video_segment", CDN, (0, 3), 4)
    with pytest.raises(ReadOnlyViolation):
        current.media("videoshot_image", CDN, None, 4)
    assert service.remaining() == budget
