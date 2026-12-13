"""Lightweight live test of K48/K53 link reading and the K22a emoji fetch, with the current code.

Uses a fresh temp data dir (no stale link cache, anonymous Bilibili). Reads only; sends nothing.
Usage: python -I backend/tools/live_media_check.py <inbox_copy.sqlite3>
"""
import json
import os
import sqlite3
import sys
import tempfile
import time
from pathlib import Path

# The backend this script sits in: a worktree tests its own code, not master's.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.bilibili import BilibiliService  # noqa: E402
from app.link_fetch import make_link_reader  # noqa: E402
from stella.media.wechat_emoji import EmojiFetcher, parse_emoji_xml, size_band  # noqa: E402

sys.stdout.reconfigure(encoding="utf-8")  # a GBK console garbles the titles otherwise
mode = os.environ.get("HTTPS_PROXY") and "port proxy env SET" or "port proxy env UNSET"
print(f"=== {mode}")

with tempfile.TemporaryDirectory() as tmp:
    bili = BilibiliService(tmp, encrypt=lambda s: s, decrypt=lambda s: s)
    read = make_link_reader(tmp, bilibili=bili.read_link, bilibili_short=bili.expand_short)
    for url in ("https://bili2233.cn/vucQQ0W", "https://example.com/", "http://192.168.1.1/"):
        started = time.monotonic()
        result = read(url)
        text = (result.get("text") or "")[:80].replace("\n", " ")
        print(f"link {url} -> {result.get('status')} ({time.monotonic() - started:.1f}s) "
              f"title={result.get('title', '')[:40]!r} text={text!r}")

    rows = sqlite3.connect(f"file:{sys.argv[1]}?mode=ro", uri=True).execute(
        "select payload from conversation_inbox").fetchall()
    # K57: every sticker in the copy, largest declared first; only md5 prefixes and size bands are printed
    # (never the CDN address, aeskey, wxid or file name).
    refs = {}
    for (payload,) in rows:
        if "<emoji" not in payload:
            continue
        try:
            ref = parse_emoji_xml(json.loads(payload)["text"])
        except Exception:
            continue
        if ref is not None:
            refs[ref.md5] = ref
    print(f"stickers in copy: {len(refs)}, bands: "
          f"{sorted(size_band(ref.length) or 'unknown' for ref in refs.values())}")
    fetcher = EmojiFetcher(os.path.join(tmp, "emoji"))
    for ref in sorted(refs.values(), key=lambda item: -item.length)[:3]:
        started = time.monotonic()
        try:
            picture = fetcher.fetch(ref)
            print(f"emoji {ref.md5[:8]} declared={size_band(ref.length)} -> ok source={picture.source} "
                  f"frames={len(picture.frames)} animated={picture.animated} ({time.monotonic() - started:.1f}s)")
        except Exception as exc:  # report the reason code only
            print(f"emoji {ref.md5[:8]} declared={size_band(ref.length)} -> {getattr(exc, 'reason', type(exc).__name__)} "
                  f"({int((time.monotonic() - started) * 1000)} ms)")
    if refs:
        ref = max(refs.values(), key=lambda item: item.length)
        big = ref.__class__(**{**ref.__dict__, "length": 25 * 1024 * 1024, "md5": "f" * 32})
        started = time.monotonic()
        try:
            fetcher.fetch(big)
        except Exception as exc:
            print(f"emoji declared 25 MB -> {getattr(exc, 'reason', exc)} in "
                  f"{int((time.monotonic() - started) * 1000)} ms")
