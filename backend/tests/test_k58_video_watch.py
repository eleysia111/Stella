"""K58 (D28 §0, §2, §3, §6, §10.1): the viewing session's client side. Fake upstream only
(``httpx.MockTransport``); the only real program run is the pinned local ffmpeg, on a synthetic
clip generated for this test suite. BV numbers and cookies are made up."""
from __future__ import annotations

import os
import shutil
import socket
import struct
import subprocess
import sys
import threading
import time
from pathlib import Path

import httpx
import pytest

from app import bilibili_video as video
from app.bilibili import FetchFailed, ReadOnlyViolation, Unavailable, WATCH_GAP_SECONDS, check_request
from app.surfing import SettingsInvalid, apply_patch, normalize
from test_k50_bilibili import BV, Upstream, service

FIXTURE = Path(__file__).parent / "fixtures" / "video" / "dash-160x90-8s.mp4"
CDN = "https://cn-test-01.bilivideo.com/upgcxcode/00/00/2/2-1-30016.m4s?deadline=1&e=made-up"
BACKUP = "https://xy1x2x3x4xy.mcdn.bilivideo.cn/upgcxcode/2-1-30016.m4s?e=made-up"
AUDIO = "https://cn-test-01.bilivideo.com/upgcxcode/00/00/2/2-1-30216.m4s?e=made-up"
SPRITE = "https://i0.hdslb.com/bfs/videoshot/2-1.jpg"


def _boxes(data: bytes) -> list[tuple[str, int, int]]:
    found, position = [], 0
    while position < len(data):
        size, kind = struct.unpack_from(">I4s", data, position)
        found.append((kind.decode(), position, size))
        position += size
    return found


def _ranges():
    data = FIXTURE.read_bytes()
    sidx = next(box for box in _boxes(data) if box[0] == "sidx")
    return data, (0, sidx[1] - 1), (sidx[1], sidx[1] + sidx[2] - 1)


class VideoUpstream(Upstream):
    """K50's fake upstream plus playurl, danmaku, videoshot and a CDN that honours Range."""

    def __init__(self, *, stream: bytes | None = None, index_range=None, init_range=None):
        super().__init__()
        data, init, index = _ranges()
        self.stream = stream if stream is not None else data
        self.init = init_range or init
        self.index = index_range or index
        self.danmaku = (b'<?xml version="1.0" encoding="UTF-8"?><i><d p="1.0,1,25,1">first</d>'
                        b'<d p="1.5,1,25,1">second</d><d p="7.2,1,25,1">third</d></i>')
        self.cdn_status = 206

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path, host = request.url.path, request.url.host
        if host.endswith((".bilivideo.com", ".bilivideo.cn")):
            self.requests.append(request)
            if self.cdn_status != 206:
                return httpx.Response(self.cdn_status, text="no")
            first, last = (int(part) for part in request.headers["range"][6:].split("-"))
            return httpx.Response(206, content=self.stream[first:last + 1])
        if host == "i0.hdslb.com" and path.endswith(".jpg"):
            self.requests.append(request)
            return httpx.Response(200, content=b"\xff\xd8sprite")
        if path.endswith("/dm/list.so"):
            self.requests.append(request)
            return httpx.Response(200, content=self.danmaku)
        if path.endswith("/player/wbi/playurl"):
            self.requests.append(request)
            segment = {"Initialization": f"{self.init[0]}-{self.init[1]}",
                       "indexRange": f"{self.index[0]}-{self.index[1]}"}
            dash = {"video": [
                {"id": 32, "codecid": 7, "bandwidth": 300000, "baseUrl": CDN.replace("30016", "30032"),
                 "SegmentBase": segment},
                {"id": 16, "codecid": 12, "bandwidth": 150000, "baseUrl": CDN.replace("30016", "30016h"),
                 "SegmentBase": segment},
                {"id": 16, "codecid": 7, "bandwidth": 200000, "baseUrl": CDN, "backupUrl": [BACKUP],
                 "SegmentBase": segment}],
                "audio": [{"id": 30280, "bandwidth": 190000, "baseUrl": AUDIO.replace("30216", "30280")},
                          {"id": 30216, "bandwidth": 64000, "baseUrl": AUDIO}]}
            return httpx.Response(200, json={"code": 0, "data": {"dash": dash, "timelength": 8000}})
        if path.endswith("/player/videoshot"):
            self.requests.append(request)
            return httpx.Response(200, json={"code": 0, "data": {
                "image": ["//i0.hdslb.com/bfs/videoshot/2-1.jpg"], "index": [0, 3, 6],
                "img_x_len": 10, "img_y_len": 10, "img_x_size": 160, "img_y_size": 90}})
        return super().__call__(request)


def viewing(tmp_path, upstream=None):
    value, upstream, clock = service(tmp_path, upstream or VideoUpstream())
    clock.now = 3600 * 500_000.0
    return value, upstream, clock


# ---- D28 §0: budget and pacing -------------------------------------------------------------
def test_inside_a_viewing_requests_are_one_and_a_half_seconds_apart_after_the_first(tmp_path):
    value, _upstream, clock = viewing(tmp_path)
    clock.now += 100
    value._get("popular", kind="browse")          # an earlier, unrelated request
    session = value.session("browse")
    clock.slept.clear()
    view = session.view(BV)
    session.playurl(BV, view["cid"])
    session.danmaku(view["cid"])
    # buvid, then view: the first API request of the session keeps the 10 s gap.
    assert clock.slept[0] >= 10
    assert all(abs(gap - WATCH_GAP_SECONDS) < 1e-9 for gap in clock.slept[-3:])


def test_cdn_requests_count_in_the_hour_but_take_no_gap(tmp_path):
    value, upstream, clock = viewing(tmp_path)
    session = value.session("browse")
    view = session.view(BV)
    session.playurl(BV, view["cid"])
    used, slept = value.remaining(), list(clock.slept)
    session.media("video_segment", CDN, (0, 99), video.CHUNK_BYTES)
    assert value.remaining() == used - 1 and clock.slept == slept


# ---- D28 §2: the CDN only from playurl, never with a cookie -------------------------------
def test_a_cdn_address_is_refused_unless_playurl_just_handed_it_out(tmp_path):
    value, upstream, _clock = viewing(tmp_path)
    session = value.session("browse")
    with pytest.raises(ReadOnlyViolation):
        session.media("video_segment", CDN, (0, 99), 100)
    with pytest.raises(ReadOnlyViolation):
        check_request("GET", CDN)                  # no registry: never
    view = session.view(BV)
    session.playurl(BV, view["cid"])
    session.media("video_segment", BACKUP, (0, 99), 100)        # backups are handed out too
    with pytest.raises(ReadOnlyViolation):          # same host, another file
        session.media("video_segment", CDN.replace("e=made-up", "e=other"), (0, 99), 100)
    with pytest.raises(ReadOnlyViolation):          # a lookalike host
        value._fetch_bytes("video_segment", "https://bilivideo.com.example.test/x.m4s", kind="browse",
                           deadline=None, max_bytes=100, byte_range=(0, 1), cdn=True)


def test_cdn_and_sprite_requests_carry_no_cookie_only_agent_referer_and_range(tmp_path):
    value, upstream, _clock = viewing(tmp_path)
    value.credentials.save({"SESSDATA": "made-up-secret", "bili_jct": "made-up"})
    value._state["login_state"] = "logged_in"
    session = value.session("browse")
    view = session.view(BV)
    session.playurl(BV, view["cid"])
    session.media("video_segment", CDN, (0, 99), 100)
    shot = session.videoshot(BV)
    session.media("videoshot_image", shot["image"][0], None, video.CHUNK_BYTES)
    cdn = [request for request in upstream.requests if request.url.host != "api.bilibili.com"]
    assert len(cdn) == 2
    for request in cdn:
        assert "cookie" not in request.headers
        assert request.headers["referer"] == "https://www.bilibili.com/"
        assert request.headers["user-agent"].startswith("Mozilla/5.0")
    assert cdn[0].headers["range"] == "bytes=0-99"


def test_412_from_the_cdn_pauses_the_source(tmp_path):
    upstream = VideoUpstream()
    value, upstream, _clock = viewing(tmp_path, upstream)
    session = value.session("browse")
    view = session.view(BV)
    session.playurl(BV, view["cid"])
    upstream.cdn_status = 412
    with pytest.raises(FetchFailed):
        session.media("video_segment", CDN, (0, 99), 100)
    with pytest.raises(Unavailable) as paused:
        value.session("browse").view(BV)
    assert paused.value.reason_code == "PAUSED"


def test_a_body_over_the_limit_stops_while_reading(tmp_path):
    upstream = VideoUpstream()
    upstream.danmaku = b"<i>" + b"x" * (video.DANMAKU_MAX_BYTES + 10) + b"</i>"
    value, upstream, _clock = viewing(tmp_path, upstream)
    with pytest.raises(FetchFailed) as failed:
        value.session("browse").danmaku(2)
    assert failed.value.status == "too_large"


# ---- §3.2: which streams ---------------------------------------------------------------------
def test_the_lowest_tier_avc_first_and_the_lowest_audio():
    upstream = VideoUpstream()
    request = httpx.Request("GET", "https://api.bilibili.com/x/player/wbi/playurl")
    data = upstream(request).json()["data"]
    chosen, audio = video.pick_streams(data)
    assert chosen.codecid == 7 and chosen.urls == (CDN, BACKUP)
    assert audio.urls == (AUDIO,)
    only_hevc = {"dash": {"video": [row for row in data["dash"]["video"] if row["codecid"] == 12]}}
    assert video.pick_streams(only_hevc)[0].codecid == 12
    assert video.pick_streams({}) == (None, None)


# ---- §3.4: sidx --------------------------------------------------------------------------------
def test_sidx_maps_moments_to_byte_ranges():
    data, _init, index = _ranges()
    segments = video.parse_sidx(data[:index[1] + 1], index[0])
    assert len(segments) == 4 and segments[0].first == index[1] + 1
    assert all(data[segment.first + 4:segment.first + 8] == b"moof" for segment in segments)
    assert all(later.first == earlier.last + 1 for earlier, later in zip(segments, segments[1:]))
    chosen = video.segments_for(segments, video.wanted_moments(8, 8))
    assert chosen == segments


@pytest.mark.parametrize("damage", ["kind", "count", "reference", "truncated"])
def test_a_broken_sidx_is_refused(damage):
    data, _init, index = _ranges()
    head = bytearray(data[:index[1] + 1])
    start = index[0]
    count_at = start + (38 if head[start + 8] == 1 else 30)       # sidx version 1 / 0
    if damage == "kind":
        head[start + 4:start + 8] = b"free"
    elif damage == "count":
        head[count_at:count_at + 2] = b"\xff\xff"
    elif damage == "reference":
        head[count_at + 2] |= 0x80
    else:
        head = head[:start + 20]
    with pytest.raises(video.IndexError_):
        video.parse_sidx(bytes(head), start)


def test_only_the_wanted_segments_are_downloaded_and_each_decodes(tmp_path):
    value, upstream, _clock = viewing(tmp_path)
    session = value.session("browse")
    view = session.view(BV)
    stream, _audio = video.pick_streams(session.playurl(BV, view["cid"]))
    with video.VideoTemp() as folder:
        found = video.download_for_moments(session, stream, [1.0, 7.0], folder)
        ffmpeg = video.Ffmpeg()
        for _start, path in found.files:
            png = ffmpeg.run([*video.input_args(path, folder), "-frames:v", "1", "-f", "image2pipe",
                              "-c:v", "png", "pipe:1"], timeout=30)
            assert png.startswith(b"\x89PNG")
    ranges = [request.headers["range"] for request in upstream.requests if "range" in request.headers]
    assert len(ranges) == 3 and ranges[0].startswith("bytes=0-")       # head, then two segments
    assert found.contiguous is False and len(found.files) == 2


def test_an_unreadable_index_downloads_from_the_start_and_says_so(tmp_path, caplog):
    data = FIXTURE.read_bytes()
    _data, init, index = _ranges()
    broken = bytearray(data)
    broken[index[0] + 4:index[0] + 8] = b"free"
    value, upstream, _clock = viewing(tmp_path, VideoUpstream(stream=bytes(broken)))
    session = value.session("browse")
    view = session.view(BV)
    stream, _audio = video.pick_streams(session.playurl(BV, view["cid"]))
    with caplog.at_level("INFO", logger="stella_desktop_api"):
        with video.VideoTemp() as folder:
            found = video.download_for_moments(session, stream, [1.0, 7.0], folder)
            assert found.contiguous and found.files[0][1].read_bytes() == bytes(broken)
    assert any(record.getMessage() == "video_index_fallback reason=bad_index" for record in caplog.records)


def test_the_from_the_start_fallback_stops_at_twelve_megabytes(tmp_path, monkeypatch):
    monkeypatch.setattr(video, "STORYBOARD_MAX_BYTES", 300)
    monkeypatch.setattr(video, "CHUNK_BYTES", 100)
    value, upstream, _clock = viewing(tmp_path, VideoUpstream(stream=b"\0" * 1000, index_range=(0, 0)))
    session = value.session("browse")
    view = session.view(BV)
    stream, _audio = video.pick_streams(session.playurl(BV, view["cid"]))
    with video.VideoTemp() as folder:
        found = video.download_for_moments(session, stream, [1.0], folder)
    assert found.bytes == 300 and found.contiguous


# ---- §3.6: danmaku is outside input ---------------------------------------------------------
def test_danmaku_is_parsed_with_its_seconds():
    assert video.parse_danmaku(VideoUpstream().danmaku) == [(1.0, "first"), (1.5, "second"), (7.2, "third")]


@pytest.mark.parametrize("body", [
    b'<?xml version="1.0"?><!DOCTYPE i [<!ENTITY a "x">]><i><d p="1,1">&a;</d></i>',
    b'<?xml version="1.0"?><!doctype i><i/>',
    b'<!ENTITY x SYSTEM "file:///C:/Windows/win.ini"><i/>',
    b"<i><d p='1,1'>unclosed</i>",
    b"",
])
def test_unsafe_or_broken_danmaku_is_just_no_danmaku(body):
    assert video.parse_danmaku(body) == []


def test_oversized_danmaku_is_no_danmaku():
    assert video.parse_danmaku(b"<i>" + b" " * video.DANMAKU_MAX_BYTES + b"</i>") == []


# ---- §3.9: temporary files -----------------------------------------------------------------
def test_the_folder_is_removed_after_use(tmp_path):
    with video.VideoTemp(tmp_path) as folder:
        (folder / "segment.mp4").write_bytes(b"x")
        assert folder.name.startswith("stella-video-")
    assert not folder.exists()


def test_startup_cleanup_removes_only_our_own_folders(tmp_path):
    ours = tmp_path / "stella-video-0123456789abcdef"
    ours.mkdir()
    (ours / "segment.mp4").write_bytes(b"x")
    same_prefix_file = tmp_path / "stella-video-notes.txt"
    same_prefix_file.write_text("keep")
    other = tmp_path / "other-video-0001"
    other.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "precious.txt").write_text("keep")
    junction = tmp_path / "stella-video-junction"
    if os.name == "nt":
        subprocess.run(["cmd", "/c", "mklink", "/J", str(junction), str(outside)], check=True, capture_output=True)
    else:
        junction.symlink_to(outside, target_is_directory=True)
    finished = subprocess.Popen([sys.executable, "-c", "pass"])
    finished.wait()
    crashed = tmp_path / f"stella-video-{finished.pid}-{'a' * 16}"
    crashed.mkdir()
    running = tmp_path / f"stella-video-{os.getpid()}-{'b' * 16}"          # a viewing in progress
    running.mkdir()
    assert video.cleanup_stale(tmp_path) == 0
    assert not ours.exists() and not crashed.exists()
    assert running.is_dir()
    assert same_prefix_file.read_text() == "keep" and other.is_dir()
    assert (outside / "precious.txt").read_text() == "keep" and junction.exists()
    junction.rmdir() if os.name == "nt" else junction.unlink()


# ---- §7 / §10.1: ffmpeg ------------------------------------------------------------------------
def test_development_uses_the_pinned_wheel_never_path_or_env(tmp_path, monkeypatch):
    monkeypatch.setenv("IMAGEIO_FFMPEG_EXE", str(tmp_path / "evil.exe"))
    monkeypatch.setenv("PATH", str(tmp_path))
    found = video.locate()
    assert found is not None and found.name == "ffmpeg-win-x86_64-v9.0.2.exe" and "evil" not in str(found)


def _frozen_at(monkeypatch, folder: Path) -> None:
    monkeypatch.setattr(video.sys, "frozen", True, raising=False)
    monkeypatch.setattr(video.sys, "executable", str(folder / "stella-backend.exe"))


def test_packaged_ffmpeg_missing_means_decoder_missing_and_no_wheel_fallback(tmp_path, monkeypatch):
    _frozen_at(monkeypatch, tmp_path)
    assert video.candidates() == [tmp_path / "ffmpeg.exe"]       # the venv wheel is not a fallback here
    assert video.locate() is None
    with pytest.raises(video.FfmpegMissing):
        video.Ffmpeg()


def test_packaged_ffmpeg_with_the_wrong_hash_is_not_used(tmp_path, monkeypatch):
    _frozen_at(monkeypatch, tmp_path)
    with (tmp_path / "ffmpeg.exe").open("wb") as handle:
        handle.truncate(video.FFMPEG_SIZE)      # right size, wrong bytes
    assert video.locate() is None
    (tmp_path / "ffmpeg.exe").write_bytes(b"MZ tiny")                 # wrong size
    assert video.locate() is None


def test_packaged_ffmpeg_beside_the_sidecar_is_found_and_hashed_once(tmp_path, monkeypatch):
    development = video.locate()
    _frozen_at(monkeypatch, tmp_path)
    try:
        os.link(development, tmp_path / "ffmpeg.exe")
    except OSError:
        shutil.copyfile(development, tmp_path / "ffmpeg.exe")
    hashed = []
    real = video.hashlib.sha256
    monkeypatch.setattr(video.hashlib, "sha256", lambda *args: hashed.append(1) or real(*args))
    video._verified.clear()
    assert video.locate() == tmp_path / "ffmpeg.exe"
    assert video.locate() == tmp_path / "ffmpeg.exe"
    assert len(hashed) == 1                       # checked on first use, then cached
    assert video.Ffmpeg().run(["-version"], timeout=20).startswith(b"ffmpeg version 9.0.2")


def test_finding_ffmpeg_is_not_part_of_startup():
    source = (Path(video.__file__).parents[1] / "app" / "main.py").read_text(encoding="utf-8")
    assert "locate(" not in source and "Ffmpeg(" not in source


def test_every_input_is_whitelisted_and_forced_to_mp4(tmp_path):
    with video.VideoTemp(tmp_path) as folder:
        path = folder / "segment.mp4"
        arguments = video.input_args(path, folder)
        assert arguments == ["-protocol_whitelist", "file", "-f", "mp4", "-i", str(path)]
        video.check_command([*arguments, *video.input_args(folder / "audio.mp4", folder), "-c", "copy", "out.mp4"])
        with pytest.raises(ValueError):
            video.input_args(tmp_path / "elsewhere.mp4", folder)
        with pytest.raises(ValueError):
            video.input_args(Path("segment.mp4"), folder)
    for bad in (["-i", "x.mp4"], ["-f", "mp4", "-i", "x.mp4"], ["-protocol_whitelist", "file,http", "-f", "mp4", "-i", "x"],
                ["-protocol_whitelist", "file", "-i", "x.mp4"]):
        with pytest.raises(ValueError):
            video.check_command(bad)
    with pytest.raises(ValueError):
        video.Ffmpeg().run(["-i", "x.mp4", "-f", "null", "-"], timeout=5)


@pytest.mark.parametrize("playlist", ["m3u8", "ffconcat"])
def test_a_playlist_dressed_as_mp4_fails_without_touching_the_network_or_other_files(playlist):
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    listener.settimeout(0.2)
    port = listener.getsockname()[1]
    outside = Path(os.environ.get("SystemRoot", "C:/Windows")) / "win.ini"
    with video.VideoTemp() as folder:
        disguised = folder / "segment.mp4"
        if playlist == "m3u8":
            disguised.write_text(f"#EXTM3U\n#EXT-X-TARGETDURATION:1\n#EXTINF:1,\nhttp://127.0.0.1:{port}/x.ts\n"
                                 "#EXT-X-ENDLIST\n")
        else:
            disguised.write_text(f"ffconcat version 1.0\nfile {outside.as_posix()}\nfile http://127.0.0.1:{port}/x\n")
        with pytest.raises(video.FfmpegFailed) as failed:
            video.Ffmpeg().run([*video.input_args(disguised, folder), "-f", "null", "-"], timeout=20)
        assert failed.value.reason == "exit"
    with pytest.raises(socket.timeout):
        listener.accept()                         # nobody connected
    listener.close()


def test_a_stuck_ffmpeg_is_killed_on_timeout_with_no_window(tmp_path, monkeypatch):
    started = []
    real = subprocess.Popen

    def spy(*args, **kwargs):
        started.append(kwargs.get("creationflags"))
        process = real(*args, **kwargs)
        started.append(process)
        return process
    monkeypatch.setattr(video.subprocess, "Popen", spy)
    with video.VideoTemp() as folder:
        clip = folder / "clip.mp4"
        shutil.copyfile(FIXTURE, clip)
        moment = time.monotonic()
        with pytest.raises(video.FfmpegFailed) as failed:
            video.Ffmpeg().run(["-stream_loop", "-1", "-re", *video.input_args(clip, folder), "-f", "null", "-"],
                               timeout=1.5)
        assert failed.value.reason == "timeout" and time.monotonic() - moment < 15
    flags, process = started[:2]                 # later entries: taskkill
    if os.name == "nt":
        assert flags & video.CREATE_NO_WINDOW
    assert process.poll() is not None


# ---- §6 / §10.3: watch_frames ----------------------------------------------------------------
def test_watch_frames_is_on_by_default_and_only_a_boolean_is_accepted():
    assert normalize({})["sources"]["bilibili"]["watch_frames"] is True
    off = apply_patch({}, {"sources": {"bilibili": {"watch_frames": False}}})
    assert off["sources"]["bilibili"]["watch_frames"] is False and off["enabled"] is False
    with pytest.raises(SettingsInvalid) as refused:
        apply_patch({}, {"sources": {"bilibili": {"watch_frames": "yes"}}})
    assert refused.value.field == "sources.bilibili.watch_frames"
