"""K57: a sticker over 20 MB is ``too_large`` and its diagnostic carries a size band only."""
from __future__ import annotations

import json
import logging

from app.runtime_logs import RuntimeLogBuffer
from stella.media import wechat_emoji


def _entry(caplog, **kwargs):
    with caplog.at_level(logging.WARNING, logger="stella.media.wechat_emoji"):
        wechat_emoji.log_emoji_miss("dfe0a598", "too_large", 0, **kwargs)
    record = caplog.records[-1]
    buffer = RuntimeLogBuffer()
    buffer.append_record(record)
    (entry,) = buffer.snapshot()
    return entry


def test_the_size_band_reaches_the_diagnostics_and_the_number_does_not(caplog):
    entry = _entry(caplog, declared_bytes=25 * 1024 * 1024)
    assert entry["message"] == "stella_emoji_fetch_failed"
    assert entry["detail"]["reason"] == "too_large"
    assert entry["detail"]["declared_bytes"] == "over_20mb"
    assert str(25 * 1024 * 1024) not in json.dumps(entry)


def test_no_band_when_the_message_declared_no_size(caplog):
    entry = _entry(caplog)
    assert "declared_bytes" not in entry["detail"] and entry["detail"]["reason"] == "too_large"


def test_only_the_three_bands_pass(caplog):
    with caplog.at_level(logging.WARNING, logger="stella.media.wechat_emoji"):
        logging.getLogger("stella.media.wechat_emoji").warning(
            "stella_emoji_fetch_failed md5_prefix=%s reason=%s", "dfe0a598", "too_large",
            extra={"md5_prefix": "dfe0a598", "reason": "too_large", "declared_bytes": "26214400"})
    buffer = RuntimeLogBuffer()
    buffer.append_record(caplog.records[-1])
    (entry,) = buffer.snapshot()
    assert "declared_bytes" not in entry["detail"]
    assert wechat_emoji.MAX_BYTES == 20 * 1024 * 1024 and "too_large" in wechat_emoji.REASONS
