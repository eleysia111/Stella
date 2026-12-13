"""Desktop D26 (K39): natural closure of a private chat — continue, linger, or close.

The chat model ends every private reply with exactly one control marker::

    [closure:continue]  [closure:linger:<reason>]  [closure:close:<reason>]

and always writes the sentence it *would* send before it. Core decides (§3): the guards
G1–G6 turn a ``close`` (or ``linger``) back into ``continue`` when the other person asked
something, shared something, is confiding, or the chat restarted after a long gap; only
their name (without a question, a request or anything new) lowers ``close`` to ``linger``.

Nothing here calls a model. The appraisal used by G4 is the one ``runtime.handle_turn``
already computed for this turn.
"""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Iterable, Sequence

from .timezone import get_timezone

REASONS = ("goodnight", "goodbye", "busy", "sleep", "ack_after_linger")
RESULTS = ("continue", "linger", "close")
STATES = {"linger": "linger", "close": "closed"}

_MARKER = re.compile(r"\[closure:([a-z_]+)(?::([a-z_]+))?\]", re.IGNORECASE)
_ANY_MARKER = re.compile(r"\[closure:[^\]\n]{0,64}\]", re.IGNORECASE)
# WeChat emoticon codes such as [微笑] / [Smile]; never more than a few characters.
_WECHAT_EMOTICON = re.compile(r"\[[^\[\]\s]{1,8}\]")
_URL = re.compile(r"https?://", re.IGNORECASE)

QUESTION_ENDINGS = ("吗", "呢", "么", "嘛")
QUESTION_WORDS = ("怎么", "为什么", "什么", "哪", "几", "能不能", "可不可以", "要不要")
HELP_WORDS = ("帮我", "帮忙", "你能", "你可以", "拜托")
CONFIDE_WORDS = ("难过", "伤心", "委屈", "烦", "好累", "崩溃", "想哭", "哭了", "压力", "焦虑", "害怕",
                 "不开心", "郁闷", "失眠")
# §3.1: fixed; a change here is a contract change.
ACK_WORDS = frozenset(word.casefold() for word in (
    "嗯", "嗯嗯", "嗯呢", "嗯哼", "哦", "哦哦", "噢", "好", "好的", "好哒", "好滴", "好嘛", "好呀", "行", "ok",
    "okk", "OK", "么么", "么么哒", "晚安", "晚安安", "安", "拜拜", "拜", "88", "再见", "明天见", "知道啦", "收到"))
SHARE_TEXT_LIMIT = 30
CONFIDE_VALENCE = -0.4
NIGHT_LEAD_MINUTES = 3 * 60
MIN_NIGHT_HOLD = timedelta(hours=4)

RULE = (
    "【聊天收尾】私聊里每次回复的最末尾，必须追加恰好一个收尾标记："
    "[closure:continue]（正常聊下去）、[closure:linger:原因]（只简短收个尾，比如回一句晚安）、"
    "[closure:close:原因]（这条不用回了，安静结束）。原因只能是 goodnight（互道晚安）、goodbye（再见、拜拜）、"
    "busy（对方去忙、先撤）、sleep（对方去睡）、ack_after_linger（已经收过尾，对方这次只回了附和）。"
    "不论给哪个标记，标记前面都要写出你如果回复会说的那句话。"
    "对方在提问、请你帮忙、叫你、分享新东西或者在倾诉时，一律用 [closure:continue]。"
    "拿不准就用 [closure:continue]。")


@dataclass(frozen=True)
class Marker:
    result: str = "continue"
    reason: str = ""


@dataclass(frozen=True)
class Verdict:
    result: str
    reason: str
    guard: str = ""          # the guard that changed the model's result, if any
    model_result: str = "continue"


def strip_markers(text: str) -> str:
    """The text with every closure marker removed (never sent, never in history)."""
    return _ANY_MARKER.sub("", text or "").strip()


def parse(output: str) -> tuple[str, Marker]:
    """``(text without markers, marker)``; only the last marker counts, anything invalid is continue."""
    matches = list(_MARKER.finditer(output or ""))
    marker = Marker()
    if matches:
        last = matches[-1]
        result, reason = last.group(1).casefold(), (last.group(2) or "").casefold()
        if result == "continue" and not reason:
            marker = Marker()
        elif result in {"linger", "close"} and reason in REASONS:
            marker = Marker(result, reason)
    return strip_markers(output), marker


def _plain(text: str) -> str:
    """Lower case, no punctuation, whitespace, emoji or WeChat emoticon codes (§3.1)."""
    text = _WECHAT_EMOTICON.sub("", text or "").casefold()
    kept = []
    for char in text:
        category = unicodedata.category(char)
        if category[0] in {"P", "Z", "C", "S"} or char in "️‍":
            continue
        kept.append(char)
    return "".join(kept)


def is_ack(text: str) -> bool:
    plain = _plain(text)
    return bool(plain) and len(plain) <= 4 and plain in ACK_WORDS


def asks_question(text: str) -> bool:
    """G1. A whole-turn ack word (「嗯呢」「好嘛」「么么」) is never a question."""
    if is_ack(text):
        return False
    if "?" in text or "？" in text:
        return True
    plain = _plain(text)
    if plain.endswith(QUESTION_ENDINGS):
        return True
    return any(word in plain for word in QUESTION_WORDS)


def asks_help(text: str) -> bool:
    return any(word in (text or "") for word in HELP_WORDS)


def names_her(text: str, names: Iterable[str]) -> bool:
    folded = (text or "").casefold()
    return any(name.strip() and name.strip().casefold() in folded for name in names)


def shares_something(text: str, attachment_kinds: Sequence[str]) -> bool:
    """G3: photo, file or link, or more than 30 characters; stickers and emoji never count."""
    if any(kind in {"image", "file", "video", "document"} for kind in attachment_kinds):
        return True
    if _URL.search(text or ""):
        return True
    return len(_plain(text)) > SHARE_TEXT_LIMIT


def confides(text: str, valence: float | None) -> bool:
    if any(word in (text or "") for word in CONFIDE_WORDS):
        return True
    return valence is not None and valence <= CONFIDE_VALENCE


def judge(marker: Marker, *, enabled: bool, text: str, attachment_kinds: Sequence[str] = (),
          names: Iterable[str] = (), valence: float | None = None, last_reply_at: datetime | None = None,
          now: datetime, gap_hours: float = 6.0, record_active: bool = False) -> Verdict:
    """Apply §3 in its order: G6 → G5 → G1 / G3 / G4 → G2 (name only lowers close to linger)."""
    if marker.result == "continue":
        return Verdict("continue", "", model_result="continue")
    if not enabled:
        return Verdict("continue", "", "G6", marker.result)
    if marker.reason == "ack_after_linger" and not record_active:
        return Verdict("continue", "", model_result=marker.result)
    if last_reply_at is not None and now - last_reply_at > timedelta(hours=gap_hours):
        return Verdict("continue", "", "G5", marker.result)
    if marker.result == "linger":
        return Verdict("linger", marker.reason, model_result="linger")
    names = tuple(names)
    question, share, confiding = asks_question(text), shares_something(text, attachment_kinds), confides(text, valence)
    for guard, hit in (("G1", question), ("G3", share), ("G4", confiding)):
        if hit:
            return Verdict("continue", "", guard, "close")
    if asks_help(text):
        return Verdict("continue", "", "G2", "close")
    if names_her(text, names):
        return Verdict("linger", marker.reason, "G2", "close")
    return Verdict("close", marker.reason, model_result="close")


def base_reason(reason: str, previous: dict | None) -> str:
    """``ack_after_linger`` keeps the reason of the closure it acknowledges."""
    if reason == "ack_after_linger" and previous:
        return str(previous.get("base_reason") or previous.get("reason") or "goodnight")
    return reason


def summary(reason: str, decided_at: datetime, *, now: datetime, timezone_name: str = "Asia/Shanghai") -> str:
    """§4.1 fixed template, e.g. 「昨晚 23:40 双方道了晚安」."""
    zone = get_timezone(timezone_name)
    local, today = decided_at.astimezone(zone), now.astimezone(zone).date()
    days = (today - local.date()).days
    evening = local.hour >= 18 or local.hour < 5
    if days <= 0:
        when = "今晚" if evening and local.hour >= 18 else "今天"
    elif days == 1:
        when = "昨晚" if evening else "昨天"
    else:
        when = f"{local.month}月{local.day}日"
    stamp = f"{when} {local:%H:%M}"
    text = {"goodnight": "双方道了晚安", "sleep": "对方去睡了", "goodbye": "双方道了别", "busy": "对方去忙了"}
    return f"{stamp} {text.get(reason, '双方道了晚安')}"


def is_night(moment: datetime, *, quiet_start_minute: int, quiet_end_minute: int,
             timezone_name: str = "Asia/Shanghai") -> bool:
    """§5: from three hours before quiet hours start until quiet hours end (default 20:00–07:00)."""
    local = moment.astimezone(get_timezone(timezone_name))
    minute = local.hour * 60 + local.minute
    start = (quiet_start_minute - NIGHT_LEAD_MINUTES) % 1440
    end = quiet_end_minute % 1440
    if start == end:
        return False
    return start <= minute < end if start < end else minute >= start or minute < end


def hold_until(reason: str, decided_at: datetime, *, quiet_start_minute: int, quiet_end_minute: int,
               busy_hours: float = 3.0, timezone_name: str = "Asia/Shanghai") -> datetime:
    """§5: how long proactive messages to this person wait after a closure decided at ``decided_at``."""
    busy = decided_at + timedelta(hours=busy_hours)
    if reason not in {"goodnight", "sleep"} or not is_night(
            decided_at, quiet_start_minute=quiet_start_minute, quiet_end_minute=quiet_end_minute,
            timezone_name=timezone_name):
        return busy
    zone = get_timezone(timezone_name)
    local = decided_at.astimezone(zone)
    end = local.replace(hour=(quiet_end_minute // 60) % 24, minute=quiet_end_minute % 60, second=0, microsecond=0)
    if end <= local:
        end += timedelta(days=1)
    return max(end.astimezone(timezone.utc), decided_at + MIN_NIGHT_HOLD)


def state_line(record: dict, *, now: datetime) -> str:
    """The sentence that tells her the chat is already wound down (§2.1)."""
    text = str(record.get("summary") or "")
    if record.get("state") == "closed":
        return f"【当前聊天状态】这段聊天已经收尾，你没有再回：{text}。对方如果只是附和，可以继续不回。"
    return f"【当前聊天状态】你刚才已经简短收了尾：{text}。对方如果只是附和，可以不回。"


def parse_time(value: object) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def active(record: dict | None, *, now: datetime, gap_hours: float) -> bool:
    """A closure record counts for ``ack_after_linger`` and the prompt for ``gap_hours`` (§4)."""
    decided = parse_time((record or {}).get("decided_at"))
    return decided is not None and now - decided <= timedelta(hours=gap_hours)


__all__ = ["ACK_WORDS", "REASONS", "RULE", "Marker", "Verdict", "active", "base_reason", "hold_until", "is_ack",
           "is_night", "judge", "parse", "parse_time", "state_line", "strip_markers", "summary"]
