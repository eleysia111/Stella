from __future__ import annotations

import json
import hashlib
import re
import time
import urllib.error
import urllib.parse
import urllib.request

from stella.net import urlopen  # K52: never through a port proxy
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping, Protocol, Sequence


DEFAULT_BLOCKED_STICKER_TAGS = frozenset(
    {
        "adult",
        "nsfw",
        "sexual",
        "成人",
        "色情",
        "淫秽",
        "暴力",
        "血腥",
        "仇恨",
        "辱骂",
        "诈骗",
    }
)


@dataclass(frozen=True)
class StickerAsset:
    slug: str
    path: str = ""
    url: str = ""
    mime_type: str = "image/gif"
    name: str = ""
    description: str = ""
    tags: tuple[str, ...] = ()
    emotions: tuple[str, ...] = ()
    scenes: tuple[str, ...] = ()
    persona_tags: tuple[str, ...] = ()
    md5: str = ""
    total_len: int | None = None
    approved: bool = True
    enabled: bool = True
    metadata: Mapping[str, Any] = field(default_factory=dict)
    content: bytes = field(default=b"", repr=False, compare=False)

    def __post_init__(self) -> None:
        if not self.slug.strip():
            raise ValueError("sticker slug must be non-empty")
        if not self.path and not self.url:
            raise ValueError("sticker requires path or url")
        if not isinstance(self.content, bytes):
            raise ValueError("sticker content must be bytes")
        for name in ("tags", "emotions", "scenes", "persona_tags"):
            values = getattr(self, name)
            if isinstance(values, str):
                values = (values,)
            if not isinstance(values, (tuple, list)):
                raise ValueError(f"{name} must be a sequence")
            object.__setattr__(self, name, tuple(dict.fromkeys(str(item).strip().lower() for item in values if str(item).strip())))
        if not isinstance(self.approved, bool) or not isinstance(self.enabled, bool):
            raise ValueError("approved and enabled must be booleans")
        if self.total_len is not None and (type(self.total_len) is not int or self.total_len <= 0):
            raise ValueError("total_len must be a positive integer or None")
        if self.md5 and not re.fullmatch(r"[0-9a-fA-F]{32}", self.md5):
            raise ValueError("md5 must be a 32-character hexadecimal digest")
        object.__setattr__(self, "metadata", dict(self.metadata))

    @property
    def is_animated(self) -> bool:
        """Whether this asset is intended to be delivered as an animation."""
        explicit = self.metadata.get("animated")
        if explicit is not None:
            return bool(explicit)
        return self.mime_type.casefold() == "image/gif" or Path(self.path).suffix.casefold() == ".gif"

    @property
    def test_only(self) -> bool:
        """Whether this catalog entry is reserved for explicit test runs."""
        return bool(
            self.metadata.get("test_only")
            or str(self.metadata.get("lifecycle") or "").strip().casefold() in {"test", "candidate"}
        )

    @property
    def delivery_mode(self) -> str:
        value = str(self.metadata.get("delivery_mode") or "").strip().casefold()
        if value:
            return value
        return "native_emoji" if self.is_animated else "image"

    @property
    def searchable_text(self) -> str:
        return " ".join((self.slug, self.name, self.description, *self.tags, *self.emotions, *self.scenes)).lower()

    def model_record(self) -> dict[str, object]:
        return {
            "slug": self.slug,
            "name": self.name or self.slug,
            "kind": "animated_sticker" if self.is_animated else "sticker",
            "mime_type": self.mime_type,
            "delivery_mode": self.delivery_mode,
            "test_only": self.test_only,
            "tags": list(self.tags),
            "emotions": list(self.emotions),
            "scenes": list(self.scenes),
            "persona_tags": list(self.persona_tags),
            "description": self.description,
        }

    def with_file_digest(
        self,
        data: bytes,
        *,
        mime_type: str | None = None,
        metadata: Mapping[str, Any] | None = None,
    ) -> "StickerAsset":
        if not data:
            raise ValueError("sticker data must be non-empty")
        merged_metadata = dict(self.metadata)
        if metadata:
            merged_metadata.update(metadata)
        return StickerAsset(
            slug=self.slug,
            path=self.path,
            url=self.url,
            mime_type=mime_type or self.mime_type,
            name=self.name,
            description=self.description,
            tags=self.tags,
            emotions=self.emotions,
            scenes=self.scenes,
            persona_tags=self.persona_tags,
            md5=hashlib.md5(data).hexdigest(),
            total_len=len(data),
            approved=self.approved,
            enabled=self.enabled,
            metadata=merged_metadata,
            content=data,
        )


@dataclass(frozen=True)
class StickerPolicy:
    """Safety and character gates applied before a sticker reaches delivery."""

    blocked_tags: frozenset[str] = DEFAULT_BLOCKED_STICKER_TAGS
    preferred_tags: tuple[str, ...] = ()
    preferred_emotions: tuple[str, ...] = ()
    preferred_scenes: tuple[str, ...] = ()
    persona_id: str = ""
    allow_test_only: bool = False

    def __post_init__(self) -> None:
        object.__setattr__(self, "blocked_tags", frozenset(_normalise_values(self.blocked_tags)))
        for name in ("preferred_tags", "preferred_emotions", "preferred_scenes"):
            object.__setattr__(self, name, _normalise_values(getattr(self, name)))
        object.__setattr__(self, "persona_id", _normalise(self.persona_id))

    def allows(self, asset: StickerAsset) -> bool:
        if asset.test_only and not self.allow_test_only:
            return False
        labels = _asset_labels(asset)
        explicit_blocks = _metadata_values(asset.metadata, "blocked_tags", "risk_tags", "content_warnings", "ooc_tags")
        if (labels | explicit_blocks) & self.blocked_tags:
            return False
        return not (self.persona_id and asset.persona_tags and self.persona_id not in asset.persona_tags and "any" not in asset.persona_tags)

    def bonus(self, asset: StickerAsset) -> float:
        bonus = 0.08 * bool(set(asset.tags) & set(self.preferred_tags))
        bonus += 0.08 * bool(set(asset.emotions) & set(self.preferred_emotions))
        bonus += 0.08 * bool(set(asset.scenes) & set(self.preferred_scenes))
        return min(0.24, bonus)


@dataclass(frozen=True)
class StickerMatch:
    asset: StickerAsset
    score: float
    confidence: float
    reasons: tuple[str, ...] = ()


class StickerCatalog:
    """Local slug catalog; the model selects a slug, never an arbitrary path."""

    def __init__(self, assets: tuple[StickerAsset, ...] = ()) -> None:
        self._assets = {asset.slug: asset for asset in assets}

    @classmethod
    def from_json(cls, path: str | Path) -> "StickerCatalog":
        manifest_path = Path(path).expanduser().resolve()
        raw = json.loads(manifest_path.read_text(encoding="utf-8"))
        if isinstance(raw, list):
            rows = raw
        elif isinstance(raw, Mapping) and isinstance(raw.get("assets"), list):
            rows = raw["assets"]
        else:
            raise ValueError("sticker catalog must be a JSON list or an object with assets")
        assets: list[StickerAsset] = []
        for item in rows:
            if not isinstance(item, dict):
                continue
            values = dict(item)
            local_path = values.get("path")
            if isinstance(local_path, str) and local_path and not Path(local_path).expanduser().is_absolute() and not values.get("url"):
                values["path"] = str((manifest_path.parent / local_path).resolve())
            assets.append(StickerAsset(**values))
        return cls(assets)

    def resolve(self, slug: str, *, include_test_only: bool = False) -> StickerAsset | None:
        asset = self._assets.get(slug.strip())
        return asset if asset and asset.enabled and asset.approved and (include_test_only or not asset.test_only) else None

    def slugs(self, *, include_test_only: bool = False) -> tuple[str, ...]:
        return tuple(sorted(
            asset.slug for asset in self._assets.values()
            if asset.enabled and asset.approved and (include_test_only or not asset.test_only)
        ))

    def assets(self) -> tuple[StickerAsset, ...]:
        """Return immutable catalog contents for diagnostics and re-indexing."""
        return tuple(self._assets.values())

    def list_available(self, *, limit: int = 100, include_test_only: bool = False) -> tuple[dict[str, object], ...]:
        if type(limit) is not int or not 1 <= limit <= 500:
            raise ValueError("limit must be between 1 and 500")
        return tuple(
            asset.model_record()
            for asset in sorted(self._assets.values(), key=lambda item: item.slug)
            if asset.enabled and asset.approved and (include_test_only or not asset.test_only)
        )[:limit]

    def prompt_summary(self, *, limit: int = 80) -> str:
        """Return a bounded, path-free catalog summary for model selection."""
        records = self.list_available(limit=limit)
        remaining = max(0, limit - len(records))
        test_records = tuple(
            asset.model_record()
            for asset in sorted(self._assets.values(), key=lambda item: item.slug)
            if asset.enabled and asset.approved and asset.test_only
        )[:remaining]
        if not records and not test_records:
            return "(no local stickers configured)"
        def format_record(record: Mapping[str, object], *, test_only: bool = False) -> str:
            status = "; status=test_only_do_not_select" if test_only else ""
            return (
                f"- {record['slug']}: kind={record['kind']}; delivery={record['delivery_mode']}; "
                f"tags={','.join(record['tags']) or '-'}; "
                f"emotions={','.join(record['emotions']) or '-'}; "
                f"scenes={','.join(record['scenes']) or '-'}; "
                f"persona={','.join(record['persona_tags']) or 'any'}; "
                f"description={record['description'] or '-'}{status}"
            )

        sections: list[str] = []
        if records:
            sections.append("可自动发送的已审核表情：\n" + "\n".join(format_record(record) for record in records))
        if test_records:
            sections.append(
                "仅测试候选（只用于显式验收，模型不得选择）：\n"
                + "\n".join(format_record(record, test_only=True) for record in test_records)
            )
        return "\n".join(sections)

    def search(self, query: str, *, limit: int = 5) -> tuple[StickerAsset, ...]:
        return tuple(match.asset for match in self.search_ranked(query, limit=limit))

    def search_ranked(
        self,
        query: str,
        *,
        limit: int = 5,
        policy: StickerPolicy | None = None,
    ) -> tuple[StickerMatch, ...]:
        if not isinstance(query, str) or not query.strip():
            return ()
        if type(limit) is not int or not 1 <= limit <= 50:
            raise ValueError("limit must be between 1 and 50")
        policy = policy or StickerPolicy()
        query_text = _normalise(query)
        tokens = _tokens(query)
        scored: list[StickerMatch] = []
        for asset in self._assets.values():
            if not asset.enabled or not asset.approved or not policy.allows(asset):
                continue
            score, reasons = _score_asset(asset, query_text, tokens, policy)
            if score:
                confidence = min(1.0, score)
                scored.append(StickerMatch(asset, round(score, 4), round(confidence, 4), tuple(reasons)))
        scored.sort(key=lambda item: (item.score, item.confidence, item.asset.slug), reverse=True)
        return tuple(scored[:limit])


# [draw_sticker: 画面描述|情绪|场景] (desktop v1.1.6 D22) shares the one-directive rule:
# every directive is stripped from the text and only the first one is acted on.
_DIRECTIVE = re.compile(r"\[(?P<kind>sticker_query|sticker|draw_sticker)\s*[:：](?P<value>[^\]]{1,400})\]", re.IGNORECASE)
DRAW_PROMPT_MAX = 300


@dataclass(frozen=True)
class DrawRequest:
    """A picture the companion described herself; labels may be empty."""
    prompt: str
    emotion: str = ""
    scene: str = ""


@dataclass(frozen=True)
class StickerIntent:
    text: str
    slug: str | None = None
    query: str | None = None
    draw: DrawRequest | None = None


class StickerSearchProvider(Protocol):
    def search(self, query: str, *, limit: int = 5) -> Sequence[StickerAsset]: ...


class StickerResolver:
    """Fast local lookup with opt-in, cached remote search fallback."""

    def __init__(
        self,
        catalog: StickerCatalog,
        *,
        remote: StickerSearchProvider | None = None,
        remote_enabled: bool = False,
        cache_ttl_seconds: int = 86_400,
        policy: StickerPolicy | None = None,
        min_local_confidence: float = 0.55,
        diagnostic_sink: Callable[[str, str, dict[str, object]], None] | None = None,
    ) -> None:
        if not 0.0 <= float(min_local_confidence) <= 1.0:
            raise ValueError("min_local_confidence must be between 0 and 1")
        self.catalog = catalog
        self.remote = remote
        self.remote_enabled = remote_enabled
        self.cache_ttl_seconds = max(1, int(cache_ttl_seconds))
        self.policy = policy or StickerPolicy()
        self.min_local_confidence = float(min_local_confidence)
        self.diagnostic_sink = diagnostic_sink
        self._cache: dict[str, tuple[float, tuple[StickerAsset, ...]]] = {}
        self.last_resolution: dict[str, object] = {}

    def resolve(self, *, slug: str | None = None, query: str | None = None) -> StickerAsset | None:
        if slug:
            asset = self.catalog.resolve(slug, include_test_only=self.policy.allow_test_only)
            if asset is None or not self.policy.allows(asset):
                self.last_resolution = {"source": "local", "status": "rejected", "slug": slug}
                return None
            self.last_resolution = {"source": "local", "status": "accepted", "slug": asset.slug, "confidence": 1.0}
            return asset
        if not query:
            return None
        local = self.catalog.search_ranked(query, limit=1, policy=self.policy)
        if local and local[0].confidence >= self.min_local_confidence:
            match = local[0]
            self.last_resolution = {"source": "local", "status": "accepted", "slug": match.asset.slug, "confidence": match.confidence, "reasons": match.reasons}
            return match.asset
        self.last_resolution = {
            "source": "local",
            "status": "below_threshold" if local else "empty",
            "confidence": local[0].confidence if local else 0.0,
        }
        if not self.remote_enabled or self.remote is None:
            return None
        key = " ".join(query.lower().split())
        cached = self._cache.get(key)
        if cached and time.monotonic() - cached[0] < self.cache_ttl_seconds:
            return cached[1][0] if cached[1] else None
        try:
            remote_results = self.remote.search(query, limit=5)
        except Exception as exc:
            # A sticker lookup must never turn a normal text reply into a
            # failed turn. The caller can still deliver the generated text.
            self.last_resolution = {"source": "remote", "status": "failed", "error_type": type(exc).__name__}
            if self.diagnostic_sink is not None:
                self.diagnostic_sink("sticker_search_failed", key, {"error_type": type(exc).__name__})
            return None
        results = tuple(
            item
            for item in remote_results
            if item.enabled
            and item.approved
            and self.policy.allows(item)
            and urllib.parse.urlsplit(item.url).scheme in {"http", "https"}
        )
        self._cache[key] = (time.monotonic(), results)
        self.last_resolution = {"source": "remote", "status": "accepted" if results else "empty", "count": len(results)}
        return results[0] if results else None


class HttpStickerSearchProvider:
    """Adapter for a user-configured sticker search service.

    The service returns either a JSON list or ``{"data": [...]}``.  Stella
    never accepts a local path from the remote response; only http(s) image
    URLs are retained.  This keeps remote discovery separate from delivery.
    """

    def __init__(self, endpoint: str, *, api_key: str = "", timeout_seconds: float = 3.0) -> None:
        parsed = urllib.parse.urlsplit(endpoint.strip())
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise ValueError("sticker search endpoint must be an absolute http(s) URL")
        self.endpoint = endpoint.rstrip("?")
        self.api_key = api_key.strip()
        self.timeout_seconds = max(0.2, min(float(timeout_seconds), 15.0))

    def search(self, query: str, *, limit: int = 5) -> tuple[StickerAsset, ...]:
        params = urllib.parse.urlencode({"q": query, "limit": max(1, min(limit, 20))})
        url = f"{self.endpoint}{'&' if '?' in self.endpoint else '?'}{params}"
        headers = {"Accept": "application/json", "User-Agent": "Stella-StickerSearch/1.0"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        request = urllib.request.Request(url, headers=headers, method="GET")
        try:
            with urlopen(request, timeout=self.timeout_seconds) as response:
                payload = json.loads(response.read(2 * 1024 * 1024).decode("utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise RuntimeError("sticker_search_failed") from exc
        rows = payload.get("data", payload) if isinstance(payload, Mapping) else payload
        if not isinstance(rows, list):
            raise RuntimeError("sticker_search_response_invalid")
        assets: list[StickerAsset] = []
        for index, row in enumerate(rows[:20]):
            if not isinstance(row, Mapping):
                continue
            url_value = row.get("url") or row.get("image_url") or row.get("imageUrl")
            if not isinstance(url_value, str) or urllib.parse.urlsplit(url_value).scheme not in {"http", "https"}:
                continue
            slug = str(row.get("slug") or row.get("id") or f"remote-{index}")
            assets.append(
                StickerAsset(
                    slug=f"remote:{slug}",
                    url=url_value,
                    name=str(row.get("name") or slug),
                    description=str(row.get("description") or ""),
                    tags=_as_tags(row.get("tags")),
                    approved=False,
                    metadata={"source": "remote_candidate", "review_required": True},
                )
            )
        return tuple(assets)


def parse_sticker_directive(text: str) -> tuple[str, str | None]:
    intent = parse_sticker_intent(text)
    return intent.text, intent.slug


def parse_sticker_intent(text: str) -> StickerIntent:
    matches = tuple(_DIRECTIVE.finditer(text))
    if not matches:
        return StickerIntent(text.strip())
    # Strip every directive so a malformed model response cannot leak control
    # syntax into the user-visible message. Only the first directive wins.
    cleaned = _DIRECTIVE.sub("", text).strip()
    match = matches[0]
    value = match.group("value").strip()
    if match.group("kind").lower() == "draw_sticker":
        parts = [part.strip() for part in value.split("|")]
        prompt = parts[0][:DRAW_PROMPT_MAX]
        if not prompt:
            return StickerIntent(cleaned)
        return StickerIntent(cleaned, draw=DrawRequest(prompt, parts[1] if len(parts) > 1 else "",
                                                       parts[2] if len(parts) > 2 else ""))
    if match.group("kind").lower() == "sticker":
        if not re.fullmatch(r"[A-Za-z0-9_.-]{1,80}", value):
            return StickerIntent(cleaned)
        return StickerIntent(cleaned, slug=value)
    return StickerIntent(cleaned, query=value[:200] or None)


def _tokens(value: str) -> tuple[str, ...]:
    tokens: list[str] = []
    for token in re.findall(r"[a-z0-9_]+|[\u4e00-\u9fff]+", value.lower()):
        if re.fullmatch(r"[\u4e00-\u9fff]+", token):
            tokens.append(token)
            if len(token) > 2:
                tokens.extend(token[index : index + 2] for index in range(len(token) - 1))
        else:
            tokens.append(token)
    return tuple(dict.fromkeys(token for token in tokens if token))


def _normalise(value: str) -> str:
    return " ".join(value.lower().split())


def _normalise_values(values: Any) -> tuple[str, ...]:
    if isinstance(values, str):
        values = (values,)
    if not isinstance(values, (list, tuple, set, frozenset)):
        return ()
    return tuple(dict.fromkeys(_normalise(str(item)) for item in values if str(item).strip()))


def _metadata_values(metadata: Mapping[str, Any], *keys: str) -> set[str]:
    values: set[str] = set()
    for key in keys:
        value = metadata.get(key)
        values.update(_normalise_values(value))
    return values


def _asset_labels(asset: StickerAsset) -> set[str]:
    return set(asset.tags) | set(asset.emotions) | set(asset.scenes) | _metadata_values(asset.metadata, "role_tags", "style_tags")


def _score_asset(asset: StickerAsset, query: str, tokens: tuple[str, ...], policy: StickerPolicy) -> tuple[float, list[str]]:
    fields = (
        ("name", (asset.name,), 0.82),
        ("tags", asset.tags, 0.98),
        ("emotions", asset.emotions, 0.94),
        ("scenes", asset.scenes, 0.9),
        ("description", (asset.description,), 0.48),
        ("persona", asset.persona_tags, 0.62),
    )
    best = 0.0
    reason = ""
    for field_name, phrases, weight in fields:
        phrase_scores: list[float] = []
        for phrase_value in phrases:
            phrase = _normalise(phrase_value)
            if not phrase:
                continue
            if _negates_phrase(query, phrase):
                continue
            if query == phrase:
                phrase_scores.append(weight)
                continue
            if query in phrase and len(re.sub(r"\s+", "", query)) >= 2:
                phrase_scores.append(weight * 0.92)
                continue
            if phrase in query and len(re.sub(r"\s+", "", phrase)) >= 2:
                phrase_scores.append(weight * 0.74)
                continue
            phrase_tokens = set(_tokens(phrase))
            overlap = phrase_tokens & set(tokens)
            if overlap:
                coverage = len(overlap) / max(1, len(set(tokens)))
                phrase_scores.append(weight * min(0.72, coverage * 0.78))
        phrase_scores.sort(reverse=True)
        if phrase_scores:
            score = min(weight, phrase_scores[0] + (phrase_scores[1] * 0.2 if len(phrase_scores) > 1 else 0.0))
            if score > best:
                best = score
                reason = f"{field_name}:match"
    if best:
        best += policy.bonus(asset)
    return min(1.0, best), [reason] if reason else []


def _negates_phrase(query: str, phrase: str) -> bool:
    if not phrase or phrase not in query:
        return False
    prefix = query.split(phrase, 1)[0].replace(" ", "")
    return bool(re.search(r"(?:不太|并不|不是|不|没|别|不要|讨厌|拒绝)$", prefix))


def _as_tags(value: Any) -> tuple[str, ...]:
    if isinstance(value, str):
        return tuple(item.strip() for item in value.split(",") if item.strip())
    if isinstance(value, (list, tuple)):
        return tuple(str(item).strip() for item in value if str(item).strip())
    return ()
