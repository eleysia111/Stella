"""Deterministic appraisal for confirmed inbound events.

The model may later provide a richer appraisal candidate, but the runtime must
never depend on a model to keep the affect and relationship ledgers moving.
This small classifier is deliberately conservative: neutral messages produce
near-zero signals, while explicit social and affective language produces a
bounded, auditable signal.
"""

from __future__ import annotations

import re
from typing import Mapping, Sequence

from .models import Appraisal
from ..memory.models import utc_now


_POSITIVE = (
    "谢谢", "感谢", "喜欢", "开心", "高兴", "太好了", "棒", "赞", "想你",
    "爱你", "可爱", "哈哈", "好耶", "成功", "顺利", "放心", "辛苦",
    "thank", "love", "like", "happy", "great", "good", "nice", "haha",
)
_NEGATIVE = (
    "讨厌", "生气", "难过", "伤心", "害怕", "担心", "失望", "失败", "糟糕",
    "痛苦", "烦", "不开心", "别这样", "对不起", "抱歉", "恨",
    "hate", "sad", "angry", "afraid", "worry", "fail", "bad", "sorry",
)
_SOCIAL_POSITIVE = ("谢谢", "感谢", "辛苦", "想你", "爱你", "信任", "陪我", "帮我")
_SOCIAL_NEGATIVE = ("滚", "闭嘴", "别理我", "不信你", "骗我", "讨厌你", "恨你")
_GOAL_NEGATIVE = ("失败", "不行", "错误", "坏了", "丢失", "超时", "无法", "失败了")


class AppraisalEngine:
    """Produce a bounded appraisal from an already confirmed event."""

    def evaluate(
        self,
        event_id: str,
        text: str,
        *,
        occurred_at: str | None = None,
        content_kinds: Sequence[str] = (),
        metadata: Mapping[str, object] | None = None,
    ) -> Appraisal:
        if not isinstance(event_id, str) or not event_id.strip():
            raise ValueError("event_id must be non-empty")
        if not isinstance(text, str):
            raise ValueError("text must be a string")
        normalized = text.casefold().strip()
        positive = _count_hits(normalized, _POSITIVE)
        negative = _count_hits(normalized, _NEGATIVE)
        social_positive = _count_hits(normalized, _SOCIAL_POSITIVE)
        social_negative = _count_hits(normalized, _SOCIAL_NEGATIVE)
        goal_negative = _count_hits(normalized, _GOAL_NEGATIVE)
        direction = max(-1.0, min(1.0, (positive - negative) / max(1.0, positive + negative)))
        social = max(-1.0, min(1.0, (social_positive - social_negative) / max(1.0, social_positive + social_negative)))
        has_media = any(str(kind) in {"image", "sticker", "file"} for kind in content_kinds)
        question = "?" in text or "？" in text
        novelty = 0.35 if has_media else 0.2 if question else 0.1
        relevance = 0.65 if text.strip() else 0.25
        if metadata and metadata.get("conversation_kind") == "group":
            relevance = min(relevance, 0.55)
        arousal = min(1.0, 0.15 + 0.12 * (positive + negative) + (0.15 if "!" in text or "！" in text else 0.0))
        return Appraisal(
            event_id=event_id.strip(),
            valence=direction,
            arousal=arousal,
            novelty=novelty,
            relevance=relevance,
            goal_impact=max(-1.0, -0.45 * min(1.0, goal_negative / 2.0)),
            social_cue=social,
            confidence=0.72 if positive or negative or has_media else 0.5,
            occurred_at=occurred_at or utc_now(),
            source_event_ids=(event_id.strip(),),
        )


def _count_hits(text: str, terms: Sequence[str]) -> int:
    return sum(len(re.findall(re.escape(term.casefold()), text)) for term in terms)


__all__ = ["AppraisalEngine"]
