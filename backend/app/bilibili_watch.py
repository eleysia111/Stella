"""D28 §1.2, §3, §4 (K59): she watches one Bilibili video herself.

Requests go through the viewing's ``WatchSession`` (10 s before the first, 1.5 s between the
rest, CDN requests counted but not spaced). What comes back is handed to Core's thought call as
``attempts``, best first:

* ``native`` (§4.2): the whole video with its sound, when the video input test passed for the
  active provider, the switch is on, today's native limit is not used up, the video is ≤ 5
  minutes and ≤ 20 MB; muxed by ffmpeg (copy, else one re-encode);
* ``frames`` (§3): a storyboard of 8 / 12 frames; without a stream, a decoder or decodable
  frames, the videoshot preview sheets instead (C fallback, §7);
* ``text_only``: title, description, subtitle, danmaku summary and hot comments.

A native viewing downloads the whole video stream, so its storyboard is cut from that file and
falling back to it costs no more Bilibili requests (§4.2 step 5). Nothing of the video is kept:
the temporary folder is removed before this returns; the images stay in memory only.
"""

from __future__ import annotations

import base64
import logging
import time
from pathlib import Path
from typing import Any

from app import bilibili_video as video
from app.bilibili import EXCERPT_MAX_CHARS, FetchFailed, ReadOnlyViolation, Skipped, Unavailable

logger = logging.getLogger("stella_desktop_api")

# D28 §11 (K69): the fetch window (``fetch_seconds``) and the model limit
# (``model_timeout_seconds``) come from the §11.7 settings; once she starts watching (frames),
# only this safety net stops her.
WATCH_CAP_SECONDS = 600.0
TEXT_MODEL_SECONDS = 30.0
DESCRIPTION_CHARS = 300
REPLIES_CHARS = 400


def _band(size: int) -> str:
    return "under_1mb" if size < 1024 * 1024 else "1_to_5mb" if size <= 5 * 1024 * 1024 else "over_5mb"


def _texts(
    title: str, description: str, subtitle: str, danmaku: str, replies: list[str], *, partial: str
) -> tuple[str, str]:
    """``(excerpt, context)``: the pool keeps ≤ 600 characters (§5); the model gets more (§4.1)."""
    comment = "\n".join(replies)[:REPLIES_CHARS]
    excerpt = "\n".join(
        part for part in (description.strip()[:300], danmaku[:100], comment[:100], subtitle[:100]) if part
    )
    parts = [
        f"简介：{description.strip()[:DESCRIPTION_CHARS]}" if description.strip() else "",
        partial or "",
        f"字幕：{subtitle[:2000]}" if subtitle else "",
        f"弹幕：\n{danmaku}" if danmaku else "",
        f"热评：\n{comment}" if comment else "",
    ]
    return excerpt[:EXCERPT_MAX_CHARS], "\n".join(part for part in parts if part)


def _native_plan(
    service, role_id: str, settings: dict[str, Any], duration: float, streams: tuple[Any, Any], limit: int
) -> str | None:
    """``None``: go native. Otherwise the §8 ``video_native_fallback`` reason."""
    if not settings.get("native_video"):
        return "off"
    if not service.hooks["native_ready"]():
        return "not_ready"
    if duration > video.NATIVE_MAX_SECONDS:
        return "too_long"
    picked, sound = streams
    if picked is None:
        return "no_stream"
    if video.estimated_bytes(picked, sound, duration) > limit:
        return "too_large"
    if not service.take_native(role_id, int(settings.get("native_video_daily_limit", 3))):
        return "daily_limit"
    return None


def _native(
    session, streams, folder: Path, ffmpeg_factory, deadline: float, limit: int = video.NATIVE_MAX_BYTES
) -> tuple[bytes | None, Path | None, str | None, bool]:
    """Download both streams whole and mux. ``(mp4 bytes, video stream file, fallback reason,
    has audio)``; the stream file is kept for the storyboard even when muxing fails. ``limit``
    is ``max_download_mb``, never above the 20 MB of a request body (§11.7)."""
    picked, sound = streams
    budget = [limit]
    stream_file = folder / "video.m4s"
    try:
        video.download_whole(session, picked, stream_file, label="video_segment", budget=budget)
    except ReadOnlyViolation:
        return None, None, "download_failed", False
    except (video.TooLarge, FetchFailed) as exc:
        reason = "too_large" if isinstance(exc, video.TooLarge) else exc.status
        if reason not in ("too_large", "timeout"):
            reason = "download_failed"
        partial = stream_file if stream_file.exists() and stream_file.stat().st_size else None
        return None, partial, reason, False
    audio_file = None
    if sound is not None:
        audio_file = folder / "audio.m4s"
        try:
            video.download_whole(session, sound, audio_file, label="audio_segment", budget=budget)
        except ReadOnlyViolation:
            return None, stream_file, "download_failed", False
        except video.TooLarge:
            return None, stream_file, "too_large", False
        except FetchFailed as exc:
            reason = exc.status if exc.status in ("timeout", "too_large") else "download_failed"
            return None, stream_file, reason, False
        except Unavailable as exc:
            return None, stream_file, "timeout" if exc.reason_code == "BUSY" else "download_failed", False
    try:
        ffmpeg = ffmpeg_factory()
    except video.FfmpegMissing:
        return None, stream_file, "decoder_missing", audio_file is not None
    hevc_only = picked.codecid != 7
    left = deadline - time.monotonic()
    out = None
    if not hevc_only and left > 1:
        try:
            out = video.mux(ffmpeg, stream_file, audio_file, folder, copy=True, timeout=min(left, 30.0))
        except video.FfmpegFailed:
            out = None
    if out is None:
        left = min(deadline - time.monotonic(), video.REENCODE_SECONDS)
        if left <= 1:
            return None, stream_file, "reencode_failed" if hevc_only else "mux_failed", audio_file is not None
        try:
            out = video.mux(ffmpeg, stream_file, audio_file, folder, copy=False, timeout=left)
        except video.FfmpegFailed:
            return None, stream_file, "reencode_failed", audio_file is not None
    if time.monotonic() >= deadline:
        return None, stream_file, "timeout", audio_file is not None
    if out.stat().st_size > video.NATIVE_MAX_BYTES:
        return None, stream_file, "too_large", audio_file is not None
    return out.read_bytes(), stream_file, None, audio_file is not None


def _frames(
    session,
    bvid: str,
    stream,
    whole: Path | None,
    moments: list[float],
    folder: Path,
    ffmpeg_factory,
    *,
    fetch_over,
    max_bytes: int,
    allow_network: bool = True,
    on_downloaded=None,
) -> tuple[bytes | None, str, str | None, int]:
    """``(storyboard JPEG, mode, fallback reason, frames)``; mode ``storyboard`` or ``videoshot``.
    Downloading counts against the fetch window (``fetch_over()``, §11.1); once downloaded, the frames have no overall
    limit but the safety net (§11.2). ``on_downloaded(downloaded)`` marks the start of watching."""
    reason = None
    if stream is None:
        reason = "no_stream"
    else:
        try:
            ffmpeg = ffmpeg_factory()
        except video.FfmpegMissing:
            ffmpeg, reason = None, "decoder_missing"
        if ffmpeg is not None:
            try:
                if whole is None and not allow_network:
                    return None, "", "download_failed", 0
                if whole is not None:
                    downloaded = video.Downloaded([(0.0, whole)], True, 0.0, whole.stat().st_size)
                else:
                    downloaded = video.download_for_moments(session, stream, moments, folder, max_bytes)
                if on_downloaded is not None:
                    on_downloaded(downloaded)
                frames = video.extract_frames(ffmpeg, downloaded, moments, folder,
                                              deadline=time.monotonic() + WATCH_CAP_SECONDS)
                if frames:
                    return video.storyboard(frames), "storyboard", None, len(frames)
                reason = "decode_failed"
            except ReadOnlyViolation:
                reason = "download_failed"
            except FetchFailed as exc:
                status = getattr(exc, "status", "") or str(exc)
                reason = ("too_large" if status == "too_large" or str(exc) == "too_large"
                          else "network_slow" if status == "timeout" else "download_failed")
    if fetch_over():
        return None, "", "network_slow", 0
    if not allow_network:
        return None, "", reason, 0
    logger.info("video_frames_fallback reason=%s", reason, extra={"reason": reason})
    try:
        shot = session.videoshot(bvid)
        tiles = video.videoshot_tiles(shot, moments)
        sheets = {}
        numbers = sorted({tile[1] for tile in tiles})
        # §7 budgets the videoshot lookup plus at most two sprites.
        for number in dict.fromkeys(numbers[:1] + numbers[-1:]):
            sheets[number] = session.media("videoshot_image", shot["image"][number], None, video.CHUNK_BYTES)
        frames = video.crop_tiles(sheets, tiles)
        if frames:
            return video.storyboard(frames), "videoshot", reason, len(frames)
    except FetchFailed as exc:
        if getattr(exc, "status", "") == "timeout":
            reason = "network_slow"
    except (Skipped, ReadOnlyViolation, KeyError, IndexError, ValueError):
        pass
    return None, "", reason, 0


def watch(
    service, bvid: str, *, role_id: str, settings: dict[str, Any], ffmpeg_factory=video.Ffmpeg,
    wechat: bool = False, preview=None, cancelled=None,
) -> dict[str, Any] | None:
    """Prepare bounded model attempts. Native fallback extracts locally only when needed.

    D28 §11 (K69): two phases. Fetching (``playurl``, danmaku, comments, subtitle, the video)
    has ``fetch_seconds`` from here; watching (frames) starts once the video is downloaded and
    has only the safety net. WeChat gets ``watch_started`` (monotonic), ``fetch_failed`` and
    ``model_timeout_seconds`` so Core can time and word the second message."""
    from app.surfing import _watch
    from stella.surfing.thoughts import Attempt

    config = _watch((settings or {}).get("watch"))
    started = time.monotonic()
    fetch_end = started + config["fetch_seconds"]
    model_seconds = float(config["model_timeout_seconds"])
    max_bytes = config["max_download_mb"] * 1024 * 1024
    native_bytes = min(max_bytes, video.NATIVE_MAX_BYTES)
    trigger = "wechat_link" if wechat else "surfing"
    if wechat:
        settings = {**settings, "native_video": False}
    session = service.session("wechat_watch" if wechat else "browse",
                              deadline=service._clock() + config["fetch_seconds"])
    session.cancelled = cancelled

    def fetch_over() -> bool:
        # The session's own deadline is on the service clock; either one ending is the window.
        return time.monotonic() >= fetch_end or (session.deadline is not None and service._clock() >= session.deadline)

    failed_reason = None
    board_mode, frames_count, audio = "storyboard", 0, False
    replies, subtitle, danmaku = [], "", ""
    attempts = []
    watching: dict[str, Any] = {"started": None, "cut": False}

    def elapsed() -> int:
        return int((time.monotonic() - started) * 1000)

    def progress(step: str, **extra: Any) -> None:
        logger.info("video_watch_progress step=%s", step,
                    extra={"trigger": trigger, "step": step, "elapsed_ms": elapsed(), **extra})

    def phase() -> str:
        return "fetch" if watching["started"] is None else "watch"

    def failure(reason):
        nonlocal failed_reason
        failed_reason = "decode_failed" if reason == "decoder_missing" else reason

    def unavailable(exc):
        return (
            "paused"
            if exc.reason_code == "PAUSED"
            else "budget"
            if exc.reason_code == "BUDGET_EXHAUSTED"
            else "network_slow"
            if fetch_over()
            else "timeout"
        )

    try:
        view = preview or session.view(bvid)
    except (Unavailable, FetchFailed, Skipped) as exc:
        if isinstance(exc, Unavailable):
            reason = unavailable(exc)
        elif isinstance(exc, Skipped):
            reason = "not_visible"
        else:
            reason = {"timeout": "network_slow", "risk_control": "paused"}.get(exc.status, "download_failed")
        logger.warning(
            "video_watch_failed trigger=%s reason=%s",
            trigger,
            reason,
            extra={"trigger": trigger, "reason": reason, "phase": "fetch", "elapsed_ms": elapsed()},
        )
        raise
    title = str(view.get("title") or "")[:200]
    if not title:
        raise FetchFailed("invalid_response")
    duration = float(view.get("duration") or 0)
    cid, description = view.get("cid"), str(view.get("desc") or "")
    moments, limited = video.frame_plan(duration, config["max_minutes"], config["frame_count"])
    vision = service.hooks["vision"]()
    streams = (None, None)
    plan = "off"
    if settings.get("watch_frames", True) is False:
        failure("disabled")
    elif vision != "unsupported" or settings.get("native_video"):
        try:
            streams = video.pick_streams(session.playurl(bvid, cid, config["max_height"]), config["max_height"])
            progress("playurl")
            plan = _native_plan(service, role_id, settings, duration, streams, native_bytes)
            if plan is None:
                # Keep the preview-sheet fallback available without downloading the native stream.
                try:
                    decoder = ffmpeg_factory()
                except video.FfmpegMissing:
                    plan = "decoder_missing"
        except (FetchFailed, Skipped):
            plan = "no_stream" if settings.get("native_video") else "off"
        except Unavailable as exc:
            failure(unavailable(exc))
    if plan not in (None, "off"):
        logger.info("video_native_fallback reason=%s", plan, extra={"reason": plan})
    logger.info(
        "video_watch_started",
        extra={
            "trigger": trigger,
            "mode": "native" if plan is None else "storyboard",
            "duration_band": video.duration_band(duration),
        },
    )

    # Keep metadata requests in this viewing's pacing/budget. A missing optional source does
    # not discard the others, nor does it prevent already-downloaded media being used.
    for name, read in (
        ("danmaku", lambda: video.danmaku_summary(video.parse_danmaku(session.danmaku(cid)))),
        ("replies", lambda: session.hot_replies(view.get("aid"))),
        ("subtitle", lambda: session.subtitle(bvid, cid)),
    ):
        try:
            result = read()
            if name == "danmaku":
                danmaku = result
            elif name == "replies":
                replies = result
            else:
                subtitle = result
        except (FetchFailed, Skipped, ReadOnlyViolation):
            pass
        except Unavailable as exc:
            failure(unavailable(exc))
            break
    fallback_deadline = [fetch_end + model_seconds]

    def downloaded(found) -> None:
        if watching["started"] is None:
            watching["started"] = time.monotonic()
        height = video.QUALITY_HEIGHTS.get(getattr(streams[0], "quality", 0), 0)
        progress("download", bytes=int(found.bytes), height=height)
        if found.contiguous and found.covered and moments and found.covered < moments[-1]:
            watching["cut"] = True

    def frame_attempt(board):
        progress("frames", frames=frames_count)
        deadline = time.monotonic() + model_seconds
        fallback_deadline[0] = deadline
        return Attempt(
            "frames",
            (
                {
                    "type": "image_url",
                    "image_url": {"url": "data:image/jpeg;base64," + base64.b64encode(board).decode("ascii")},
                },
            ),
            model_seconds,
            deadline=deadline,
        )

    if failed_reason is None and settings.get("watch_frames", True):
        with video.VideoTemp() as folder:
            whole = None
            if plan is None:
                try:
                    body, whole, reason, audio = _native(
                        session, streams, folder, lambda: decoder, fetch_end, native_bytes
                    )
                except Unavailable as exc:
                    body, reason = None, unavailable(exc)
                    failure(reason)
                if body is not None:
                    watching["started"] = time.monotonic()
                    progress("download", bytes=session.bytes,
                             height=video.QUALITY_HEIGHTS.get(getattr(streams[0], "quality", 0), 0))
                    attempts.append(
                        Attempt(
                            "native",
                            (
                                {
                                    "type": "image_url",
                                    "image_url": {
                                        "url": "data:video/mp4;base64,"
                                        + base64.b64encode(body).decode("ascii")
                                    },
                                },
                            ),
                            model_seconds,
                            deadline=time.monotonic() + model_seconds,
                        )
                    )
                else:
                    native_reason = reason if reason not in ("paused", "budget") else "download_failed"
                    logger.info(
                        "video_native_fallback reason=%s", native_reason, extra={"reason": native_reason}
                    )
            if vision == "unsupported":
                logger.info(
                    "video_frames_skipped reason=model_no_vision", extra={"reason": "model_no_vision"}
                )
            elif attempts:
                # Only local bytes survive preparation. The folder is removed on every exit,
                # including duplicate pool entries or model rate limiting (no leaked generator).
                local_video = whole.read_bytes()

                def prepare_frames():
                    nonlocal frames_count, board_mode
                    with video.VideoTemp() as local_folder:
                        path = local_folder / "video.mp4"
                        path.write_bytes(local_video)
                        board, board_mode, reason, frames_count = _frames(
                            session,
                            bvid,
                            streams[0],
                            path,
                            moments,
                            local_folder,
                            ffmpeg_factory,
                            fetch_over=lambda: False,
                            max_bytes=max_bytes,
                            allow_network=False,
                        )
                    if board is None:
                        failure(reason or "decode_failed")
                        raise ValueError("video_decode_failed")
                    return frame_attempt(board)

                attempts.append(Attempt("frames", prepare=prepare_frames))
            else:
                # A preparation failure can reuse a downloaded stream; never redownload it.
                try:
                    board, board_mode, reason, frames_count = _frames(
                        session,
                        bvid,
                        streams[0],
                        whole,
                        moments,
                        folder,
                        ffmpeg_factory,
                        fetch_over=(lambda: False) if whole is not None else fetch_over,
                        max_bytes=max_bytes,
                        allow_network=plan is not None,
                        on_downloaded=downloaded,
                    )
                    if board is not None:
                        attempts.append(frame_attempt(board))
                    else:
                        failure(failed_reason or reason or "decode_failed")
                except Unavailable as exc:
                    failure(unavailable(exc))
    elif vision == "unsupported":
        logger.info("video_frames_skipped reason=model_no_vision", extra={"reason": "model_no_vision"})

    partial = ""
    if limited:
        partial = f"（这个视频很长，你只看了开头 {config['max_minutes']} 分钟。）"
    elif watching["cut"]:
        partial = "（视频没下载全，你只看了前面一段。）"
    excerpt, context = _texts(title, description, subtitle, danmaku, replies, partial=partial)

    def prepare_text():
        return Attempt("text_only", (), TEXT_MODEL_SECONDS, deadline=time.monotonic() + TEXT_MODEL_SECONDS)

    attempts.append(Attempt("text_only", prepare=prepare_text))
    finished = False

    def report(watched: str, outcome: str) -> None:
        nonlocal finished
        if watched == "native":
            if outcome == "model_rejected":
                service.hooks["model_rejected"]()
            else:
                service.hooks.get("native_reset", lambda: None)()
            if outcome != "ok":
                reason = (
                    outcome
                    if outcome in ("model_rejected", "payload_too_large", "timeout", "empty")
                    else "download_failed"
                )
                logger.info("video_native_fallback reason=%s", reason, extra={"reason": reason})
        if watched == "frames" and outcome != "ok":
            failure("timeout" if outcome == "timeout" else failed_reason or "decode_failed")
            if outcome == "model_rejected":
                logger.info(
                    "video_frames_skipped reason=model_no_vision", extra={"reason": "model_no_vision"}
                )
        if not finished and outcome == "ok" and watched != "text_only":
            finished = True
            progress("model")
            logger.info(
                "video_watch_finished",
                extra={
                    "trigger": trigger,
                    "mode": "native" if watched == "native" else board_mode,
                    "frames": 0 if watched == "native" else frames_count,
                    "audio": "有" if watched == "native" and audio else "无",
                    "danmaku": "有" if danmaku else "无",
                    "subtitle": "有" if subtitle else "无",
                    "elapsed_ms": elapsed(),
                    "bytes_band": _band(session.bytes),
                },
            )
        elif not finished and watched == "text_only" and (failed_reason or outcome != "ok"):
            finished = True
            logger.warning(
                "video_watch_failed",
                extra={
                    "trigger": trigger,
                    "reason": "timeout" if outcome == "timeout" else failed_reason or "decode_failed",
                    "phase": phase(),
                    "elapsed_ms": elapsed(),
                },
            )

    return {
        "title": title,
        "description": description[:DESCRIPTION_CHARS],
        "excerpt": excerpt,
        "context": context,
        "attempts": tuple(attempts),
        "report": report,
        # §11: for Core's WeChat second message.
        "watch_started": watching["started"],
        "fetch_failed": None if any(a.watched in ("native", "frames") for a in attempts) else failed_reason,
        "model_timeout_seconds": model_seconds,
    }


__all__ = ["watch"]
