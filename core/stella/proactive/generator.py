from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import re
from typing import Any

from ..providers import TextGenerationRequest, TextProvider
from ..roles import RolePackage
from ..time_context import resolve_local_time
from ..media.stickers import StickerCatalog, parse_sticker_intent
from .continuity import repeated_recent_advice
from .models import ProactiveEvent
from ..surfing.urls import with_link


@dataclass(frozen=True)
class _PlainVoiceState:
    """没有角色语气模块时的中性状态；发布版不带白羽，不能在导入时依赖任何具体角色（N13 K70）。"""

    relationship_band: str = "stranger"
    affect: str = "neutral"
    memory_status: str = "ready"
    tension: str = "none"


@dataclass(frozen=True)
class GeneratedReply:
    text: str
    sticker_slug: str | None = None
    sticker_query: str | None = None
    should_send: bool = True
    draw: object = None  # media.stickers.DrawRequest (desktop D22)
    suppression_reason: str = ""


class ProactiveMessageGenerator:
    def __init__(
        self,
        provider: TextProvider,
        *,
        model: str,
        timezone_name: str = "Asia/Shanghai",
        sticker_catalog: StickerCatalog | None = None,
        role_prompt: str = "",
        role_package: RolePackage | None = None,
        primary_user_ids: tuple[str, ...] = (),
        require_sticker: bool = False,
    ) -> None:
        self.provider = provider
        self.model = model
        self.timezone_name = timezone_name
        self.sticker_catalog = sticker_catalog or StickerCatalog()
        self.role_prompt = role_prompt.strip()
        self.role_package = role_package
        self.primary_user_ids = tuple(dict.fromkeys(item.strip() for item in primary_user_ids if item.strip()))
        self.require_sticker = bool(require_sticker)
        # Desktop D22: host-provided guidance for [draw_sticker: …]; "" when drawing is off.
        self.draw_guidance = None
        # Desktop K49: ``share_blocked(event, now=…) -> reason | None`` for thought-pool shares
        # (daily limit, already given to this person, link no longer clean). None: never share them.
        self.thought_share = None

    def generate(self, event: ProactiveEvent, *, now: datetime, context: str = "", conversation_kind: str = "private") -> GeneratedReply:
        binding_snapshot = getattr(self.provider, "snapshot", None)
        binding = binding_snapshot() if callable(binding_snapshot) else None
        complete_with = getattr(self.provider, "complete_with", None)
        if binding is not None and callable(complete_with):
            def complete(request: TextGenerationRequest) -> str:
                return complete_with(binding, request)
            model = binding.model
        else:
            complete = self.provider.complete
            model = self.model
        clock = resolve_local_time(timezone_name=self.timezone_name, now=now)
        prompt_payload = dict(event.payload)
        prompt_payload.pop("world_context", None)
        payload = ", ".join(f"{key}={value}" for key, value in prompt_payload.items())
        sticker_catalog = self.sticker_catalog.prompt_summary()
        voice_module = getattr(self.role_package, "voice_module", None)
        state_type = getattr(voice_module, "WeChatVoiceState", _PlainVoiceState)
        voice_state = state_type(
            relationship_band=str(event.payload.get("relationship_tier") or event.payload.get("voice_relationship_band", "stranger")),
            affect=str(event.payload.get("affect", "neutral")),
            memory_status="ready",
            tension=str(event.payload.get("modulation", "none")),
        )
        persona = self.role_prompt or (self.role_package.build_prompt(conversation_kind=event.target.conversation_kind, state=voice_state) if self.role_package else "You are Stella.")
        sticker_rules = (
            "For this acceptance test, you MUST append exactly one [sticker:slug] directive "
            "using an approved slug from the catalog. Do not omit the directive."
            if self.require_sticker
            else (
                "If a sticker would help, append exactly one controlled directive after the text. "
                "Do not force a sticker: text alone is preferred to a low-confidence or out-of-character image. "
                "Omit the directive when text alone is better."
            )
        )
        social_guidance = ""
        if event.kind.value == "social":
            motive = str(event.payload.get("social_motive", "reconnect"))
            social_guidance = (
                "This is an independently approved, once-daily social-motivation candidate, not a schedule or factual event. "
                "Keep it brief, personal, and low-pressure; never imply the recipient owes a reply. "
                "Do not invent an activity or claim the role did something that is not in context. "
                f"Motivation={motive}."
            )
        share_guidance = ""
        pool_link = ""
        if event.reason_code == "share_event" and str(event.payload.get("source") or "").startswith("thought_pool:"):
            gate = self.thought_share
            blocked = gate.share_blocked(event, now=now) if gate is not None else "thought_share_unavailable"
            if blocked:
                return GeneratedReply(text="", should_send=False, suppression_reason=blocked)
            pool_link = str(event.payload.get("url") or "")
        if event.reason_code == "share_event":
            share_guidance = (
                "This is a new role/world share. Make the supplied new event the center of the message. "
                "Treat the recipient's earlier condition as historical, not as their current state. "
                "Do not repeat recent comfort, rest, food, sleep, screen-time, or work-pressure advice. "
                "If you connect the share to the earlier topic, prefer asking about the current state, "
                "such as '现在还在忙吗？', instead of re-issuing old advice. "
                "If there is no fresh connection, return exactly [NO_SEND]."
            )
        if pool_link:
            # D27 §4.1: details is her own thought about something she read; the program adds the link.
            share_guidance += (
                " The share is something you read recently; details is the thought you had about it. "
                "Say it in your own words without inventing anything beyond the title and that thought. "
                "Never write a web address: the program adds the link on the next line."
            )
        system = (
            f"{persona}\n\n"
            "Decide first whether this candidate gives a genuinely fresh, natural reason to contact the recipient. "
            "Silence or retrieval relevance only makes a candidate eligible; neither requires a message. "
            "Return exactly [NO_SEND] when the topic was already answered, nothing new has happened, "
            "or sending would merely repeat an invitation, reassurance, or recent conversation. "
            "For memory_revisit, do not treat a memory match as a new development; only continue it when the context contains a meaningful new angle. "
            "Otherwise generate one natural, concise proactive message for the configured persona. "
            "History lines contain UTC times and turn status; do not claim multiple user requests from one grouped turn. "
            "Do not claim an event happened unless it is in the supplied event. "
            f"{social_guidance} "
            f"{share_guidance} "
            f"{sticker_rules} "
            f"{self._draw_guidance()} "
            "Use [sticker:slug] for a listed local sticker. "
            "Entries marked status=test_only_do_not_select are visible for explicit acceptance only; never select them. "
            "Use [sticker_query:short semantic intent] only when a local slug is not suitable; "
            "write the intent as one emotion word and one scene word, e.g. [sticker_query:开心 打招呼]. "
            "Never output a file path, URL, base64 data, or arbitrary sticker identifier. "
            "Never output the sticker catalog, analysis, markdown, or JSON.\n"
            f"Available sticker catalog:\n{sticker_catalog}\n"
            f"{clock.render()}"
        )
        world_context = event.payload.get("world_context")
        world_text = ""
        if isinstance(world_context, dict):
            world_text = "\nworld_context=" + ", ".join(
                f"{key}={value}" for key, value in world_context.items()
                if key in {"day_key", "slot", "activity_id", "material", "place_name", "weather"}
            )
        user = f"reason={event.reason_code}\nkind={event.kind.value}\nhint={event.hint}\npayload={payload}{world_text}\ncontext={context}".strip()
        if self.require_sticker:
            user += (
                "\nacceptance_requirement=Return a short natural Chinese WeChat message "
                "followed by exactly one directive copied verbatim from the available catalog, "
                "for example [sticker:shiroha-smile]."
            )
        result = complete(TextGenerationRequest(messages=({"role": "system", "content": system}, {"role": "user", "content": user}), model=model, purpose="proactive"))
        if str(result).strip().casefold() == "[no_send]":
            return GeneratedReply(text="", should_send=False, suppression_reason="model_no_send")
        intent = parse_sticker_intent(str(result))
        voice_problems = self.role_package.validate_reply(str(result), state=voice_state) if self.role_package is not None else ()
        continuity_reason = repeated_recent_advice(event, intent.text, context, now=now)
        if voice_problems or continuity_reason:
            rewrite_reasons = list(voice_problems)
            if continuity_reason:
                rewrite_reasons.append(
                    "repeated recent advice: make the new share primary, ask about the recipient's current state when relevant, and do not repeat the prior advice"
                )
            retry = TextGenerationRequest(
                messages=(
                    {"role": "system", "content": system},
                    {"role": "user", "content": user},
                    {"role": "assistant", "content": str(result)},
                    {"role": "user", "content": "Rewrite your previous output and fix these send-side issues while preserving the controlled sticker directive: " + "; ".join(rewrite_reasons) + ". If the old topic is worth continuing, ask about the current state, for example '现在还在忙吗？', rather than repeating old advice. Output only the corrected message."},
                ),
                model=model,
            )
            result = complete(retry)
            if str(result).strip().casefold() == "[no_send]":
                return GeneratedReply(text="", should_send=False, suppression_reason="model_no_send")
            intent = parse_sticker_intent(str(result))
            if self.role_package is not None:
                remaining = self.role_package.validate_reply(str(result), state=voice_state)
                if remaining:
                    raise ValueError("proactive_persona_validation_failed_after_retry")
            if repeated_recent_advice(event, intent.text, context, now=now):
                return GeneratedReply(text="", should_send=False, suppression_reason="repeated_recent_advice")
        if not intent.text and not intent.slug and not intent.query and intent.draw is None:
            raise ValueError("model returned an empty proactive reply")
        if self.require_sticker:
            normalized_slug = self._resolve_catalog_slug(intent.slug)
            if normalized_slug:
                return GeneratedReply(text=intent.text, sticker_slug=normalized_slug)
            salvaged_slug = self._find_catalog_slug(str(result))
            if salvaged_slug:
                cleaned = self._remove_truncated_directive(str(result), salvaged_slug)
                if cleaned and not self._looks_like_catalog_dump(cleaned):
                    return GeneratedReply(text=cleaned, sticker_slug=salvaged_slug)
            selected_slug = self._select_required_sticker(event, intent.text, complete=complete, model=model)
            return GeneratedReply(text=intent.text, sticker_slug=selected_slug)
        return GeneratedReply(
            # D27 §4.1: any address the model wrote is removed; the cleaned link goes on its own line.
            text=with_link(intent.text, pool_link) if pool_link else intent.text,
            sticker_slug=self._resolve_catalog_slug(intent.slug),
            sticker_query=intent.query,
            draw=intent.draw,
        )

    def _draw_guidance(self) -> str:
        guidance = self.draw_guidance
        if not callable(guidance):
            return ""
        try:
            return str(guidance() or "").strip()
        except Exception:
            return ""

    def _resolve_catalog_slug(self, value: str | None) -> str | None:
        """Accept an exact slug or one unambiguous model-returned prefix.

        Some providers truncate a controlled identifier at a token boundary.
        Prefix completion is safe only when the local approved catalog has one
        candidate; ambiguous prefixes remain unresolved and fall back to text.
        """
        if not value:
            return None
        exact = self.sticker_catalog.resolve(value)
        if exact is not None:
            return exact.slug
        normalized = value.strip().casefold()
        if not normalized:
            return None
        candidates = tuple(
            slug for slug in self.sticker_catalog.slugs()
            if slug.casefold().startswith(normalized)
        )
        return candidates[0] if len(candidates) == 1 else None

    def _find_catalog_slug(self, value: str) -> str | None:
        for slug in sorted(self.sticker_catalog.slugs(), key=len, reverse=True):
            if re.search(rf"(?<![A-Za-z0-9_.-]){re.escape(slug)}(?![A-Za-z0-9_.-])", value):
                return slug
        return None

    @staticmethod
    def _remove_truncated_directive(value: str, slug: str) -> str:
        cleaned = re.sub(
            rf"\s*\[?sticker(?:_query)?\s*:\s*{re.escape(slug)}\]?\s*$",
            "",
            value.strip(),
            flags=re.IGNORECASE,
        )
        return cleaned.strip()

    @staticmethod
    def _looks_like_catalog_dump(value: str) -> bool:
        markers = ("tags=", "emotions=", "scenes=", "persona=", "available sticker catalog")
        return sum(marker in value.lower() for marker in markers) >= 2

    def _select_required_sticker(self, event: ProactiveEvent, reply_text: str, *, complete=None, model=None) -> str:
        """Use a short second model turn when the prose turn omits its directive."""
        slugs = self.sticker_catalog.slugs()
        if not slugs:
            raise ValueError("required_sticker_missing")
        slug_list = "\n".join(f"- {slug}" for slug in slugs)
        selector_system = (
            "Choose exactly one approved local sticker slug for the supplied persona reply. "
            "Reply with only one complete slug from the list below, with no brackets, tags, "
            "explanation, markdown, JSON, or persona name. The answer must start with "
            "shiroha- and must match a listed value exactly.\n"
            f"Approved sticker slugs:\n{slug_list}"
        )
        selector_user = f"reply={reply_text}\nevent={event.hint}\nChoose the single best-fitting slug."
        selected = str(
            (complete or self.provider.complete)(
                TextGenerationRequest(
                    messages=(
                        {"role": "system", "content": selector_system},
                        {"role": "user", "content": selector_user},
                    ),
                    model=model or self.model,
                    temperature=0.2,
                    max_tokens=4096,
                )
            )
        ).strip()
        for slug in slugs:
            if re.search(rf"(?<![A-Za-z0-9_.-]){re.escape(slug)}(?![A-Za-z0-9_.-])", selected):
                return slug
        normalized = selected.strip().casefold()
        prefix_matches = tuple(slug for slug in slugs if slug.casefold().startswith(normalized))
        if len(prefix_matches) == 1 and normalized:
            return prefix_matches[0]
        raise ValueError("required_sticker_missing")
