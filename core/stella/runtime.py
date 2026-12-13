from __future__ import annotations

import os
import hashlib
import json
import logging
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any
from uuid import uuid4
from datetime import datetime, timedelta, timezone

from .emotion import Appraisal, AppraisalEngine, EmotionReducer
from .history import ConversationHistoryStore, ConversationMessage
from .memory import ConsolidationConfig, ConsolidationNarrativeGenerator, ConsolidationWorker, EmbeddingIndexConfig, EmbeddingIndexWorker, HashEmbeddingProvider, HybridRetriever, MemoryPipeline, MemoryStore, RelationshipSignal, MemoryPromotionWorker, PromotionConfig, RetentionConfig, RetentionWorker
from .media import NormalizedInbound, StickerCatalog, StickerPolicy, StickerResolver, StickerSearchProvider
from .outbound import OutboundResponseDispatcher
from .persona import PersonaContext, PersonaContextAssembler
from .providers import EmbeddingProvider, OpenAICompatibleEmbeddingProvider, TextGenerationRequest, TextProvider
from .capabilities import CapabilityStatus
from .observability import process_resource_snapshot
from .proactive import ConversationSnapshot, ProactiveTarget, ShareEvent, ShareEventSource
from .proactive import (
    RoleLifeEventSource, MoodEngine, Commitment, CommitmentLedger,
    RoleMoodExpressionConfig, RoleMoodExpressionWorker,
    build_role_mood_expression_input,
)
from .proactive.tiers import RelationshipTier, closeness, hysteretic_tier, resolve_tier
from .proactive.world import RoleWorld
from .proactive.mood_expression import effective_role_prompt
from .profile import ContactProfile, ContactProfileService
from .conversation_context import ContextConfig, ConversationContextBuilder
from .roles import RolePackage
from .person import (GROUP_REMARKS_HOURS, GROUP_REMARKS_LIMIT, GROUP_REMARK_CHARS, GROUP_REMARKS_TOTAL_CHARS,
                     merge_origins, origin_of, speaker_of, subject_of)
from .turns import combine_turn


@dataclass(frozen=True)
class StellaConfig:
    data_dir: Path | None = None
    role_id: str = "stella"
    world_role_id: str = "shiroha"
    role_package: RolePackage | None = None
    role_package_root: Path | None = None
    world_allow_proposed: bool = False
    embedding_model: str = "stella-hash"
    embedding_version: str = "1"
    embedding_api_url: str | None = None
    embedding_api_key: str = ""
    embedding_timeout_seconds: float = 60.0
    embedding_retry_attempts: int = 3
    embedding_retry_backoff_seconds: float = 1.0
    embedding_provider: EmbeddingProvider | None = None
    default_limit: int = 8
    timezone_name: str = "Asia/Shanghai"
    sticker_persona_id: str = ""
    sticker_min_confidence: float = 0.55
    sticker_manifest: Path | None = None
    auto_appraisal_enabled: bool = True
    auto_relationship_enabled: bool = True
    proactive_memory_cache_seconds: int = 300
    relationship_min_tiers: tuple[tuple[str, str, str], ...] = ()
    context_config: ContextConfig = ContextConfig()

    def __post_init__(self) -> None:
        if type(self.proactive_memory_cache_seconds) is not int or self.proactive_memory_cache_seconds < 0:
            raise ValueError("proactive_memory_cache_seconds must be a non-negative integer")
        seen = set()
        for entry in self.relationship_min_tiers:
            if not isinstance(entry, tuple) or len(entry) != 3 or any(not isinstance(value, str) or not value.strip() or value != value.strip() for value in entry):
                raise ValueError("relationship_min_tiers requires (scope_id, entity_id, tier) entries")
            scope, entity, tier = entry
            RelationshipTier(tier)
            if (scope, entity) in seen:
                raise ValueError("relationship_min_tiers contains a duplicate contact")
            seen.add((scope, entity))

    def resolved_data_dir(self) -> Path:
        if self.data_dir is not None:
            return Path(self.data_dir).expanduser()
        configured = os.environ.get("STELLA_DATA_DIR")
        return Path(configured).expanduser() if configured else Path.home() / ".stella" / "data"

    def resolved_sticker_manifest(self) -> Path | None:
        configured = self.sticker_manifest or os.environ.get("STELLA_STICKER_MANIFEST")
        return Path(configured).expanduser() if configured else None


# K21 (desktop v1.1.5): an answered turn slowly builds trust and affection even when
# the keyword appraisal finds nothing. Per answered turn, capped per contact per role
# day, halved in group chats. See docs/spec/relationship-interaction.md.
INTERACTION_TRUST_STEP = 0.015
INTERACTION_AFFECTION_STEP = 0.012
INTERACTION_DAILY_CAP = 0.06
INTERACTION_GROUP_FACTOR = 0.5


class StellaRuntime:
    def __init__(self, config: StellaConfig | None = None) -> None:
        self.config = config or StellaConfig()
        self.data_dir = self.config.resolved_data_dir()
        self.store = MemoryStore(
            self.data_dir / "stella.sqlite3",
            default_role_id=self.config.role_id,
        ).open()
        self.pipeline = MemoryPipeline(self.store)
        if self.config.embedding_provider is not None:
            self.embedding = self.config.embedding_provider
        elif self.config.embedding_api_url:
            self.embedding = OpenAICompatibleEmbeddingProvider(
                self.config.embedding_api_url,
                self.config.embedding_api_key,
                model=self.config.embedding_model,
                version=self.config.embedding_version,
                timeout_seconds=self.config.embedding_timeout_seconds,
                retry_attempts=self.config.embedding_retry_attempts,
                retry_backoff_seconds=self.config.embedding_retry_backoff_seconds,
            )
        else:
            self.embedding = HashEmbeddingProvider()
            self.embedding.model = self.config.embedding_model
            self.embedding.version = self.config.embedding_version
        self.retriever = HybridRetriever(self.store, embedding_provider=self.embedding)
        self.appraisal = AppraisalEngine()
        self.emotion = EmotionReducer(self.store)
        self.history = ConversationHistoryStore(self.data_dir / "stella.sqlite3", default_role_id=self.config.role_id).open()
        # Desktop K49: called after a proactive message really went out (see ``surfing``).
        self.proactive_delivery_hooks: list = []
        self.world = RoleWorld.load(self.config.world_role_id, root=self.config.role_package_root,
                                    allow_proposed=self.config.world_allow_proposed, store=self.store)
        self.world.persistence_role_id = self.config.role_id
        self.world.timezone_name = self.config.timezone_name
        self.mood = MoodEngine(self.store, role_id=self.config.role_id)
        self._mood_expression_profile: dict[str, Any] | None = None
        self._relationship_min_tiers = {(scope, entity): RelationshipTier(tier) for scope, entity, tier in self.config.relationship_min_tiers}
        # Desktop D24 §4.1: conversation ID → display name (group names), set by the host.
        self.conversation_labels: dict[str, str] = {}
        self._relationship_min_tiers_lock = threading.RLock()
        self.profiles = ContactProfileService(self.store, role_id=self.config.role_id, minimum_tiers=self._relationship_min_tiers)
        self.life_event_source = RoleLifeEventSource(self.world)
        self._primary_user_ids: tuple[str, ...] = ()
        self._proactive_memory_cache: OrderedDict[tuple[str, str], tuple[str, str, float, str]] = OrderedDict()
        self._proactive_memory_cache_lock = threading.RLock()
        self.logger = logging.getLogger("stella.runtime")
        self.conversation_context = ConversationContextBuilder(self.history, self.config.context_config, self.record_diagnostic)
        self.contexts = PersonaContextAssembler(
            self.store,
            self.retriever,
            self.emotion.load,
            timezone_name=self.config.timezone_name,
            history_store=self.history,
            diagnostic_sink=self.record_diagnostic,
        )

    def sticker_policy(self, *, persona_id: str | None = None) -> StickerPolicy:
        """Return Stella's default sticker safety/character policy."""
        return StickerPolicy(persona_id=persona_id if persona_id is not None else self.config.sticker_persona_id)

    def load_sticker_catalog(self) -> StickerCatalog:
        """Load Stella's configured local sticker manifest, or an empty catalog."""
        manifest = self.config.resolved_sticker_manifest()
        if manifest is None:
            return StickerCatalog()
        if not manifest.is_file():
            raise FileNotFoundError(f"configured sticker manifest not found: {manifest}")
        return StickerCatalog.from_json(manifest)

    def close(self) -> None:
        self.history.close()
        self.store.close()

    def get_contact_profile(self, *, scope_id: str, entity_id: str, display_name: str | None = None,
                            role_id: str | None = None) -> ContactProfile:
        return self.profiles.get_contact_profile(
            scope_id=scope_id, entity_id=entity_id, display_name=display_name,
            role_id=role_id or self.config.role_id,
        )

    def list_contact_profiles(self, *, scope_id: str, entity_ids: tuple[str, ...] = (), display_names: dict[str, str] | None = None,
                              role_id: str | None = None) -> tuple[ContactProfile, ...]:
        return self.profiles.list_contact_profiles(
            scope_id=scope_id, entity_ids=entity_ids, display_names=display_names,
            role_id=role_id or self.config.role_id,
        )

    def propose_commitment(self, commitment: Commitment, *, scope_id: str, subject_entity_id: str) -> Commitment:
        if commitment.place:
            place_id = self.world.resolve_place(commitment.place)
            if place_id is None:
                self.record_diagnostic("commitment_rejected", commitment.commitment_id, {"reason": "unknown_world_place", "place": commitment.place})
                raise ValueError(f"unknown_world_place:{commitment.place}")
            if place_id != commitment.place:
                detail = dict(commitment.detail or {})
                detail.setdefault("place_label", commitment.place)
                commitment = replace(commitment, place=place_id, detail=detail)
        ledger = CommitmentLedger(self.store, scope_id=scope_id, role_id=self.config.role_id, subject_entity_id=subject_entity_id)
        saved = ledger.propose(commitment)
        self.record_diagnostic("commitment_proposed", saved.commitment_id, {"scope_id": scope_id, "entity_id": subject_entity_id})
        return saved

    def transition_commitment(self, commitment_id: str, status: str, *, scope_id: str, subject_entity_id: str, detail: dict[str, Any] | None = None) -> Commitment:
        ledger = CommitmentLedger(self.store, scope_id=scope_id, role_id=self.config.role_id, subject_entity_id=subject_entity_id)
        saved = ledger.transition(commitment_id, status, detail=detail)
        self.record_diagnostic("commitment_transition", commitment_id, {"scope_id": scope_id, "entity_id": subject_entity_id, "status": status})
        return saved

    def plan_world_day(
        self,
        *,
        scope_id: str,
        subject_entity_id: str | None,
        day_key: str,
        persist_conflicts: bool = True,
        persist_plan: bool = True,
    ):
        if subject_entity_id is None:
            return self.world.plan_day(day_key, persist=persist_plan)
        rows = self.store.list_commitments(
            scope_id=scope_id,
            role_id=self.config.role_id,
            subject_entity_id=subject_entity_id,
            statuses=("accepted", "at_risk"),
        )
        base = self.world.plan_day(day_key, persist=persist_plan)
        applicable: list[dict[str, Any]] = []
        for row in rows:
            value = row.get("commitment", row)
            window = value.get("window") or ()
            if not window or day_key < window[0] or day_key > window[-1]:
                continue
            if value.get("status") == "accepted":
                conflicts = self.world.commitment_conflicts(base, value)
                if conflicts:
                    detail = dict(value.get("detail") or {})
                    detail.update({
                        "at_risk_reason": "hard_schedule_conflict",
                        "conflicts": [item.entry_id for item in conflicts],
                        "notify_required": True,
                    })
                    if persist_conflicts:
                        self.transition_commitment(
                            value["commitment_id"],
                            "at_risk",
                            scope_id=scope_id,
                            subject_entity_id=subject_entity_id,
                            detail=detail,
                        )
                        refreshed = self.store.get_commitment(value["commitment_id"])
                        if refreshed is not None:
                            row = refreshed
                    else:
                        value = {**value, "status": "at_risk", "detail": detail}
                        row = {**row, "status": "at_risk", "commitment": value}
            applicable.append(row)
        return self.world.plan_day(day_key, commitments=tuple(applicable), persist=persist_plan)

    def world_state_context(self, *, scope_id: str, subject_entity_id: str, now: datetime, plan=None) -> dict[str, str]:
        day_key = self.world.day_key_of(now)
        plan = plan or self.plan_world_day(scope_id=scope_id, subject_entity_id=subject_entity_id, day_key=day_key)
        state = self.world.state_at(now, plan=plan)
        entry = state.current_entry
        upcoming = self.next_world_entry(plan, now)
        return {
            "day_key": state.day_key,
            "slot": state.slot,
            "activity_id": entry.activity_id if entry else "",
            "material": entry.material if entry else "",
            "place_name": self.world.place_name(entry.place) if entry else "",
            **({"weather": state.weather} if state.weather != "unknown" else {}),
            # N9 §9: only the next entry, never the whole future of the day.
            **({"next_activity_id": upcoming.activity_id, "next_material": upcoming.material,
                "next_slot": upcoming.slot} if upcoming else {}),
        }

    def next_world_entry(self, plan, now: datetime):
        """The first entry of the plan that starts strictly after ``now``."""
        local = now.astimezone(timezone.utc)
        starts = [(start, entry.entry_id, entry) for entry in plan.entries
                  if (start := self.world.entry_start(entry, plan.day_key)) is not None and start > local]
        return min(starts, key=lambda item: (item[0], item[1]))[2] if starts else None

    def schedule_primary_commitments(self, *, day_key: str, primary_user_ids=None) -> tuple[dict[str, Any], ...]:
        """N9 §4.1: confirmed commitments of the primary users (every scope) on one day.

        Primary users are the configured ``primary_user_ids``; with none
        configured (desktop-local) the model input carries no commitments.
        """
        from .proactive.schedule import commitments_for_day
        subjects = tuple(primary_user_ids if primary_user_ids is not None else self._primary_user_ids)
        rows = self.store.list_role_commitments(role_id=self.config.role_id, subject_entity_ids=subjects,
                                                statuses=("accepted",))
        return tuple(dict(item) for item in commitments_for_day(rows, day_key))

    def schedule_primary_memories(self, *, now: datetime, primary_user_ids=None, days: int = 3,
                                  limit: int = 8, max_chars: int = 2000) -> tuple[dict[str, Any], ...]:
        """N9 §4.1: bounded summaries of the primary users' recent important memories."""
        from datetime import timedelta
        subjects = tuple(primary_user_ids if primary_user_ids is not None else self._primary_user_ids)
        since = (now.astimezone(timezone.utc) - timedelta(days=days)).isoformat(timespec="seconds").replace("+00:00", "Z")
        return tuple({"summary": item["summary"], "importance": item["importance"]}
                     for item in self.store.recent_subject_memory_summaries(
                         role_id=self.config.role_id, subject_entity_ids=subjects, since=since,
                         limit=limit, max_chars=max_chars))

    def role_mood_inputs(self, *, now: datetime, day_key: str | None = None) -> tuple[float, tuple[tuple[str, float, str, str], ...]]:
        """Build role-global mood inputs from today's base plan, without contact commitments."""
        logical_day = day_key or self.world.day_key_of(now)
        plan = self.world.plan_day(logical_day, persist=False)
        matured = self.life_event_source.matured_events(now=now, plan=plan)
        material = sum(1.0 for item in matured if item.share_value >= 0.35)
        events = tuple(
            (item.event_id, item.mood_delta, item.entry_id, item.details)
            for item in matured
        )
        return material, events

    def configure_role_mood_expression(self, *, role_package, model: str,
                                       prompt_version: str, provider_id: str = "",
                                       provider_configured: bool = True, role_prompt: str = "",
                                       timeout_seconds: float = 30.0) -> None:
        self._mood_expression_profile = {
            "role_package": role_package,
            "model": model,
            "prompt_version": prompt_version,
            "provider_id": provider_id,
            "provider_configured": provider_configured,
            "role_prompt": role_prompt,
            "timeout_seconds": timeout_seconds,
        }

    def current_role_mood_expression_input(self, *, day_key: str, projection,
                                           world_events):
        profile = self._mood_expression_profile
        if profile is None:
            return None
        return build_role_mood_expression_input(
            role_id=self.config.role_id, day_key=day_key, projection=projection,
            world_events=world_events,
            role_version=profile["role_package"].version,
            prompt_version=profile["prompt_version"], model=profile["model"],
            provider_id=profile.get("provider_id", ""),
            persona_fingerprint=hashlib.sha256(effective_role_prompt(
                profile["role_package"], profile["role_prompt"]).encode("utf-8")).hexdigest(),
            provider_configured=profile["provider_configured"],
        )

    def relationship_min_tier(self, *, scope_id: str, subject_entity_id: str) -> RelationshipTier | None:
        return self._relationship_min_tiers.get((scope_id, subject_entity_id))

    def set_relationship_min_tiers(self, entries) -> None:
        """Replace the operator minimum table while running (desktop D16).

        Validated like ``StellaConfig.relationship_min_tiers`` and written back to
        ``self.config`` so a role switch, which builds the next runtime from this
        config, keeps the same table. A raised minimum takes effect at once (an
        upgrade never waits for hysteresis). A lowered or removed minimum drops
        only the part of the stored tier that the old minimum was holding up;
        whatever the relationship itself earned keeps the usual downgrade rules.
        """
        normalized = replace(self.config, relationship_min_tiers=tuple(tuple(entry) for entry in entries))
        table = {(scope, entity): RelationshipTier(tier) for scope, entity, tier in normalized.relationship_min_tiers}
        with self._relationship_min_tiers_lock:
            previous = self._relationship_min_tiers
            # Readers only ever see one complete table: swap, never mutate.
            self._relationship_min_tiers = table
            self.profiles.minimum_tiers = dict(table)
            self.config = normalized
            for scope_id, entity_id in sorted(previous.keys() | table.keys()):
                old, new = previous.get((scope_id, entity_id)), table.get((scope_id, entity_id))
                if old != new:
                    self._reapply_relationship_minimum(scope_id, entity_id, old, new)

    def _reapply_relationship_minimum(self, scope_id: str, entity_id: str, old: RelationshipTier | None,
                                      new: RelationshipTier | None) -> None:
        relationship = self.store.get_relationship(scope_id=scope_id, observer_role_id=self.config.role_id, subject_entity_id=entity_id)
        state = self.store.get_relationship_tier_state(scope_id=scope_id, role_id=self.config.role_id, subject_entity_id=entity_id)
        current = RelationshipTier(state["tier"]) if state else None
        if new is not None and (current is None or current.rank < new.rank):
            self.resolve_relationship_tier(scope_id=scope_id, subject_entity_id=entity_id, relationship=relationship)
            return
        if current is None or old is None:
            return
        earned = resolve_tier(relationship)
        target = resolve_tier(relationship, override_min_tier=new)
        # Only a tier the old minimum was holding above what was earned is released.
        if current.rank > target.rank and current.rank <= old.rank and earned.rank < current.rank:
            self.store.update_relationship_tier_state(
                scope_id=scope_id, role_id=self.config.role_id, subject_entity_id=entity_id, tier=target.value,
                pending_tier="", pending_count=0, ever_close=target.rank >= RelationshipTier.CLOSE.rank,
                closeness=closeness(relationship),
                reasons=("operator_minimum_lowered", f"operator_minimum:{new.value if new else 'none'}"))
            target_hash = hashlib.sha256(f"{scope_id}\0{entity_id}".encode()).hexdigest()[:12]
            self.logger.info("relationship_tier_updated target=%s tier=%s derived_tier=%s operator_minimum=%s",
                             target_hash, target.value, earned.value, new.value if new else "none")

    def resolve_relationship_tier(self, *, scope_id: str, subject_entity_id: str, relationship, observe_session: bool = False) -> RelationshipTier:
        # Primary-user identity is a presentation/priority concern. It must
        # not fabricate relationship evidence or bypass relationship decay.
        minimum = self._relationship_min_tiers.get((scope_id, subject_entity_id))
        candidate = resolve_tier(relationship, override_min_tier=minimum)
        score = closeness(relationship)
        state = self.store.get_relationship_tier_state(scope_id=scope_id, role_id=self.config.role_id, subject_entity_id=subject_entity_id)
        current = RelationshipTier(state["tier"]) if state else None
        pending = RelationshipTier(state["pending_tier"]) if state and state.get("pending_tier") else None
        selected, pending_next, count, ever_close, reasons = hysteretic_tier(current, candidate, closeness_score=score, pending_tier=pending, pending_count=int(state.get("pending_count", 0)) if state else 0, ever_close=bool(state.get("ever_close", False)) if state else False, observe_session=observe_session)
        if state and state.get("tier") == selected.value and state.get("pending_tier", "") == (pending_next.value if pending_next else "") and int(state.get("pending_count", 0)) == count and bool(state.get("ever_close", False)) == ever_close:
            return selected
        if minimum is not None:
            reasons = (*reasons, f"operator_minimum:{minimum.value}")
        self.store.update_relationship_tier_state(scope_id=scope_id, role_id=self.config.role_id, subject_entity_id=subject_entity_id, tier=selected.value, pending_tier=pending_next.value if pending_next else "", pending_count=count, ever_close=ever_close, closeness=score, reasons=reasons)
        target = hashlib.sha256(f"{scope_id}\0{subject_entity_id}".encode()).hexdigest()[:12]
        self.logger.info("relationship_tier_updated target=%s tier=%s derived_tier=%s operator_minimum=%s", target, selected.value, resolve_tier(relationship).value, minimum.value if minimum else "none")
        return selected

    def __enter__(self) -> "StellaRuntime":
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def rebuild_index(self) -> int:
        try:
            generation = self.retriever.rebuild_index()
            self.record_diagnostic("vector_index_rebuild", f"{self.embedding.model}:{self.embedding.version}", {"status": "completed", "generation": generation})
            return generation
        except Exception as exc:
            self.record_diagnostic("vector_index_rebuild_failed", f"{self.embedding.model}:{self.embedding.version}", {"status": "failed", "error_type": type(exc).__name__})
            self.logger.error("stella_vector_index_rebuild_failed", extra={"error_type": type(exc).__name__}, exc_info=True)
            raise

    def create_consolidation_worker(
        self,
        *,
        config: ConsolidationConfig | None = None,
        narrative_provider: TextProvider | None = None,
        narrative_model: str = "",
        narrative_enabled: bool = False,
        narrative_timeout_seconds: float = 30.0,
        narrative_max_chars: int = 800,
        backfill_only: bool = False,
    ) -> ConsolidationWorker:
        narrative_generator = None
        if narrative_enabled:
            narrative_generator = ConsolidationNarrativeGenerator(
                narrative_provider,
                model=narrative_model,
                timeout_seconds=narrative_timeout_seconds,
                max_chars=narrative_max_chars,
            )
        return ConsolidationWorker(
            self.pipeline,
            config=config,
            diagnostic_sink=self.record_diagnostic,
            narrative_generator=narrative_generator,
            backfill_only=backfill_only,
        )

    def create_embedding_index_worker(self, *, config: EmbeddingIndexConfig | None = None) -> EmbeddingIndexWorker:
        return EmbeddingIndexWorker(self.retriever, config=config, diagnostic_sink=self.record_diagnostic)

    def create_retention_worker(self, *, config: RetentionConfig | None = None) -> RetentionWorker:
        return RetentionWorker(self.store, config=config, diagnostic_sink=self.record_diagnostic)

    def create_promotion_worker(self, provider, *, model: str, role_id: str | None = None, config: PromotionConfig | None = None) -> MemoryPromotionWorker:
        return MemoryPromotionWorker(
            self.store,
            provider,
            model=model,
            role_id=role_id if role_id is not None else self.config.role_id,
            config=config,
            diagnostic_sink=self.record_diagnostic,
        )

    def create_role_mood_expression_worker(self, provider, *, model: str,
                                           role_package,
                                           config: RoleMoodExpressionConfig | None = None,
                                           role_prompt: str = "") -> RoleMoodExpressionWorker:
        worker = RoleMoodExpressionWorker(
            self, provider, model=model, role_package=role_package,
            config=config, diagnostic_sink=self.record_diagnostic, role_prompt=role_prompt,
        )
        from .proactive.mood_expression import provider_available
        snapshot = getattr(provider, "snapshot", None)
        binding = snapshot() if callable(snapshot) else None
        actual_provider = binding.provider if binding is not None else provider
        actual_model = binding.model if binding is not None else model
        self.configure_role_mood_expression(
            role_package=role_package, model=actual_model,
            prompt_version=worker.config.prompt_version,
            provider_id=binding.provider_id if binding is not None else "",
            provider_configured=provider_available(actual_provider, actual_model),
            role_prompt=role_prompt, timeout_seconds=worker.config.timeout_seconds,
        )
        return worker

    def capability_status(self) -> dict[str, CapabilityStatus]:
        method = getattr(self.embedding, "capability_status", None)
        if callable(method):
            statuses = method()
            status = statuses.get("embedding") if isinstance(statuses, dict) else None
            if isinstance(status, CapabilityStatus):
                return {"embedding": status}
        return {"embedding": CapabilityStatus("embedding", "degraded", "embedding_provider_status_not_implemented")}

    def record_diagnostic(self, action: str, subject_id: str = "runtime", detail: dict[str, object] | None = None) -> None:
        """Persist a redacted, frontend-readable diagnostic event."""
        safe_detail = dict(detail or {})
        self.store.audit(action, subject_id or "runtime", safe_detail)

    def diagnostics(self, *, limit: int = 100) -> list[dict[str, object]]:
        return self.store.list_audit(limit=limit)

    def handle_message(
        self,
        text: str,
        *,
        scope_id: str,
        subject_entity_id: str,
        message_id: str | None = None,
        appraisal: Appraisal | None = None,
        conversation_id: str | None = None,
        received_at: str | None = None,
    ) -> PersonaContext:
        assessment = self.appraisal.evaluate(
            (message_id or hashlib.sha256(f"{scope_id}\0{conversation_id or scope_id}\0{text}".encode("utf-8")).hexdigest()),
            text,
            occurred_at=received_at,
            content_kinds=("text",),
        ) if appraisal is None and self.config.auto_appraisal_enabled else None
        return self._handle_inbound_text(
            text,
            scope_id=scope_id, subject_entity_id=subject_entity_id,
            message_id=message_id, appraisal=(assessment or appraisal),
            conversation_id=conversation_id,
            received_at=received_at,
            metadata={"content_kinds": ["text"]},
            relationship_signal=self._relationship_signal(assessment or appraisal, subject_entity_id, message_id or (assessment.event_id if assessment else None)),
        )

    def handle_inbound(self, inbound: NormalizedInbound, *, appraisal: Appraisal | None = None) -> PersonaContext:
        """Ingest text and media metadata through the same memory/context path."""
        if not isinstance(inbound, NormalizedInbound):
            raise TypeError("inbound must be NormalizedInbound")
        assessment = self.appraisal.evaluate(
            inbound.message_id,
            inbound.prompt_text() or "[empty inbound message]",
            occurred_at=inbound.received_at or None,
            content_kinds=inbound.content_kinds,
            metadata=inbound.metadata,
        ) if appraisal is None and self.config.auto_appraisal_enabled else None
        effective_appraisal = appraisal or assessment
        return self._handle_inbound_text(
            inbound.prompt_text() or "[empty inbound message]",
            scope_id=inbound.scope_id,
            subject_entity_id=inbound.entity_id,
            message_id=inbound.message_id,
            appraisal=effective_appraisal,
            conversation_id=str(inbound.metadata.get("conversation_id") or inbound.scope_id),
            received_at=inbound.received_at,
            metadata={
                "content_kinds": list(inbound.content_kinds),
                "media_count": len(inbound.attachments),
                "conversation_kind": inbound.conversation_kind,
            },
            relationship_signal=self._relationship_signal(effective_appraisal, inbound.entity_id, inbound.message_id),
            event_text=inbound.memory_text(),
        )

    def handle_turn(self, messages: tuple[NormalizedInbound, ...], *, subject_entity_id: str | None = None,
                    counted_subject_ids: tuple[str, ...] | None = None,
                    mentioned_entity_ids: tuple[str, ...] = ()) -> PersonaContext:
        """Persist one turn and build its context (desktop D24).

        Every message's source event belongs to the person who wrote it (the sender in a
        group). ``subject_entity_id`` is whose memories the reply uses (the trigger speaker
        in a group); ``counted_subject_ids`` are the people this turn counts toward for
        relationship, emotion and mood (Q17; private: the contact). In a group the group's
        own facts and the mentioned people's group-only memories join the context (Q16a)."""
        inbound = combine_turn(messages)
        group = inbound.conversation_kind == "group"
        for item in messages:
            self.history.persist_prepared_inbound(item)
            # Desktop K37: one source event per message, and none for a message that is
            # only a placeholder (a sticker she could not read, an empty message).
            content = item.memory_text()
            if not content:
                continue
            self.pipeline.ingest_event(
                content, scope_id=item.scope_id,
                entity_ids=(speaker_of(item),), source="user_message",
                idempotency_key=f"source-event:{item.message_id}", event_id=item.message_id,
                metadata={"content_kinds": list(item.content_kinds), "turn_id": inbound.message_id,
                          "extraction_via_turn": True, "origins": [origin_of(item)]},
                replay_changed_content=True,
            )
        self.history.assign_turn(messages, inbound.message_id)
        subject = subject_entity_id or (speaker_of(messages[-1]) if group else inbound.entity_id)
        if counted_subject_ids is not None:
            counted = tuple(counted_subject_ids)
        else:
            counted = () if group else (subject,)
        speakers = tuple(dict.fromkeys(speaker_of(item) for item in messages))
        subject_text = ("\n".join(item.prompt_text() for item in messages if speaker_of(item) == subject)
                        if group else "")
        assessment = self.appraisal.evaluate(
            inbound.message_id, (subject_text or inbound.text) or "[empty inbound message]",
            occurred_at=inbound.received_at or None, content_kinds=inbound.content_kinds,
            metadata=inbound.metadata,
        ) if self.config.auto_appraisal_enabled else None
        others = tuple(
            (speaker, "\n".join(item.prompt_text() for item in messages if speaker_of(item) == speaker))
            for speaker in counted if speaker != subject)
        context = self._handle_inbound_text(
            inbound.text or "[empty inbound message]", scope_id=inbound.scope_id,
            subject_entity_id=subject, message_id=inbound.message_id,
            appraisal=assessment, conversation_id=str(inbound.metadata.get("conversation_id") or inbound.scope_id),
            received_at=inbound.received_at,
            metadata={"content_kinds": list(inbound.content_kinds), "conversation_kind": inbound.conversation_kind,
                      "source_message_ids": [item.message_id for item in messages]},
            relationship_signal=self._relationship_signal(assessment, subject, inbound.message_id),
            persist_history=False,
            history_entity_id=inbound.entity_id,
            event_entity_ids=speakers if group else (subject,),
            origins=merge_origins([origin_of(item) for item in messages]),
            count_relationship=subject in counted,
            extra_counted=others,
            context_extra_entity_ids=(inbound.entity_id,) if group else (),
            context_group_only_entity_ids=(tuple(item for item in mentioned_entity_ids if item != subject)
                                           if group else ()),
            group_remarks_for=None if group else subject,
            # Desktop K37: the per-message source events above are the turn's only events.
            event_text="",
        )
        # Desktop D26 G4: hand this turn's appraisal to the closure guards.
        return replace(context, turn_appraisal=assessment)

    def record_outbound(
        self,
        text: str,
        *,
        scope_id: str,
        entity_id: str,
        message_id: str | None = None,
        conversation_id: str | None = None,
        occurred_at: str | None = None,
        metadata: dict[str, object] | None = None,
    ) -> ConversationMessage:
        """Persist a sent turn so later turns can retrieve it as history."""
        return self.history.append(
            ConversationMessage(
                message_id=message_id or f"outbound:{uuid4().hex}",
                scope_id=scope_id,
                conversation_id=conversation_id or scope_id,
                entity_id=entity_id,
                role="assistant",
                text=text,
                occurred_at=occurred_at or "",
                metadata=metadata or {},
            )
        )

    def record_outbound_part(self, part, *, target: ProactiveTarget, turn_id: str, source: str, event_metadata: dict | None = None) -> None:
        metadata = {**(event_metadata or {}), "turn_id": turn_id, "source": source, "part_index": part.index,
                    "provider_message_id": part.message_id, "sticker_slug": part.sticker_slug,
                    "conversation_kind": target.conversation_kind, "content_kind": part.kind}
        if not part.message_id:
            self.record_diagnostic("outbound_part_failed", turn_id, {**metadata, "error": part.error, "text": part.text})
            return
        sticker = self.load_sticker_catalog().resolve(part.sticker_slug) if part.kind == "sticker" else None
        sticker_text = f"[表情:{part.sticker_slug}" + (f" {sticker.description} tags={','.join(sticker.tags)}" if sticker else "") + "]"
        self.history.append(ConversationMessage(
            message_id=f"outbound:{turn_id}:{part.index}", scope_id=target.scope_id,
            conversation_id=target.conversation_id or target.scope_id, entity_id=target.entity_id,
            role="assistant", text=part.text if part.kind == "text" else sticker_text,
            occurred_at=part.occurred_at, content_kinds=(part.kind,), metadata=metadata,
        ))

    def build_generation_request(
        self,
        inbound: NormalizedInbound,
        context: PersonaContext,
        *,
        model: str,
        role_prompt: str = "",
        sticker_catalog: StickerCatalog | None = None,
        inputs: tuple[NormalizedInbound, ...] | None = None,
    ) -> TextGenerationRequest:
        """Build a provider-neutral text/multimodal request without calling a model.

        The local sticker catalog is deliberately included in the normal chat
        request, not only in proactive generation. This gives the model a
        bounded, path-free allowlist while keeping sticker delivery under the
        outbound resolver's approval and policy checks.
        """
        if not isinstance(inbound, NormalizedInbound) or not isinstance(context, PersonaContext):
            raise TypeError("inbound and context must be Stella values")
        catalog = sticker_catalog if sticker_catalog is not None else self.load_sticker_catalog()
        sticker_summary = catalog.prompt_summary()
        has_sendable_stickers = bool(catalog.slugs())
        has_catalog_entries = sticker_summary != "(no local stickers configured)"
        sticker_guidance = (
            (
                "本地表情规则：当前没有可自动发送的已审核本地表情，不要输出表情控制标记。"
                + (
                    "目录中存在仅测试候选；它们只用于显式验收，模型不得选择或输出其 slug。\n"
                    f"本地表情目录摘要：\n{sticker_summary}"
                    if has_catalog_entries
                    else ""
                )
            )
            if not has_sendable_stickers
            else (
                "本地表情规则：你可以在回复末尾追加至多一个 [sticker:slug] 控制标记，"
                "它会作为独立微信消息发送；只有在语气和场景确实合适时才使用，合适时也可以省略。"
                "只能使用下方已审核目录中的 slug，不能输出路径、URL、base64 或自造 slug。"
                "目录中标记为仅测试候选的素材只用于显式验收，模型不得选择。"
                "不要把控制标记解释给用户。\n"
                f"可用本地表情目录：\n{sticker_summary}"
            )
        )
        mood = self.store.get_mood_daily(scope_id=inbound.scope_id, role_id=self.config.role_id,
            subject_entity_id=subject_of(inbound), day_key=self.world.day_key_of(_parse_runtime_timestamp(inbound.received_at))) if self.world is not None else None
        mood_context = (f"Role mood toward this contact: mood={mood['mood']:.2f}, affect={mood['appetite'].get('affect', 'neutral')}. Use as tone context, never expose the scores." if mood else "")
        world_context = self.world_state_context(
            scope_id=inbound.scope_id,
            subject_entity_id=inbound.entity_id,
            now=_parse_runtime_timestamp(inbound.received_at),
        ) if self.world is not None and self.world.data.get("slot_definition") else {}
        world_line = ("World context (same deterministic schedule as proactive): " + ", ".join(
            f"{key}={value}" for key, value in world_context.items() if value
        )) if world_context else ""
        # Dialogue is emitted once, at user/assistant trust level, not duplicated
        # inside the privileged persona instructions.
        system = "\n\n".join(item for item in (role_prompt.strip(), replace(context, history_items=()).render(), mood_context, world_line, sticker_guidance) if item)
        self.conversation_context.model = model
        return self.conversation_context.build(inbound=inbound, inputs=inputs or (inbound,), system=system, retrieved=context.history_items)

    def create_proactive_poller(
        self,
        provider,
        channel,
        *,
        model: str,
        config=None,
        sticker_catalog: StickerCatalog | None = None,
        sticker_search_provider: StickerSearchProvider | None = None,
        sticker_search_enabled: bool = False,
        sticker_cache_ttl_seconds: int = 86_400,
        sticker_policy: StickerPolicy | None = None,
        role_prompt: str = "",
        role_package=None,
        primary_user_ids: tuple[str, ...] = (),
        draw_sticker=None,
    ):
        """Create Stella's independent durable proactive loop.

        ``draw_sticker(query, deadline)`` (desktop N12 §5) is called when a proactive
        message asks for a sticker the local library cannot match; it returns a
        ``StickerAsset`` to send as an image, or None for text only.

        ``provider`` implements Stella's ``TextProvider`` protocol and
        ``channel`` exposes ``send_text``/``send_sticker``.  State is stored in
        this runtime's own data directory; no Sakura state or scheduler is read.
        """
        from .proactive import PollConfig, PollStateBook, ProactiveMessageGenerator, ProactivePoller

        poll_config = config or PollConfig(timezone_name=self.config.timezone_name)
        self._primary_user_ids = tuple(dict.fromkeys(primary_user_ids))
        catalog = sticker_catalog if sticker_catalog is not None else self.load_sticker_catalog()
        effective_sticker_policy = sticker_policy or self.sticker_policy(
            persona_id=getattr(role_package, "role_id", None)
        )
        return ProactivePoller(
            poll_config,
            generator=ProactiveMessageGenerator(
                provider,
                model=model,
                timezone_name=self.config.timezone_name,
                sticker_catalog=catalog,
                role_prompt=role_prompt,
                role_package=role_package,
                primary_user_ids=primary_user_ids,
            ),
            channel=channel,
            state_book=PollStateBook(self._role_poll_state_path()),
            sticker_resolver=StickerResolver(
                catalog,
                remote=sticker_search_provider,
                remote_enabled=sticker_search_enabled,
                cache_ttl_seconds=sticker_cache_ttl_seconds,
                policy=effective_sticker_policy,
                min_local_confidence=self.config.sticker_min_confidence,
                diagnostic_sink=self.record_diagnostic,
            ),
            diagnostic_sink=self.record_diagnostic,
            delivery_sink=lambda event: self._record_proactive_delivery(event),
            part_sink=lambda event, part: self.record_outbound_part(part, target=event.target, turn_id=event.event_id, source="proactive",
                event_metadata={"event_kind": event.kind.value, "reason_code": event.reason_code,
                    **{key: event.payload[key] for key in ("title", "details", "source_occurred_at", "source_expires_at") if key in event.payload}}),
            draw_sticker=draw_sticker,
        )

    def _role_poll_state_path(self) -> Path:
        from .roles import _normalize_role_id
        role_id = _normalize_role_id(self.config.role_id)
        path = self.data_dir / "role_state" / role_id / "proactive_state.json"
        legacy = self.data_dir / "proactive_state.json"
        # Claim the old state once for its initial owner, never for a later role.
        with self.store.transaction() as tx:
            tx.execute("CREATE TABLE IF NOT EXISTS role_state_migration (singleton INTEGER PRIMARY KEY, role_id TEXT NOT NULL)")
            owner = tx.execute("SELECT role_id FROM role_state_migration WHERE singleton=1").fetchone()
            if owner is None:
                tx.execute("INSERT INTO role_state_migration VALUES(1,?)", (role_id,))
                owner = (role_id,)
            if owner[0] == role_id and legacy.is_file() and not path.exists():
                import shutil
                path.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(legacy, path)
        return path

    def _record_proactive_delivery(self, event) -> None:
        # Desktop K49: the thought pool notes who got a link; a failing hook never undoes a send.
        for hook in tuple(getattr(self, "proactive_delivery_hooks", ())):
            try:
                hook(event)
            except Exception as exc:
                self.logger.error("proactive_delivery_hook_failed error_type=%s", type(exc).__name__,
                                  extra={"error_type": type(exc).__name__})
        day_key = str(event.payload.get("day_key") or "")
        if not day_key:
            return
        self.mood.record_delivery(scope_id=event.target.scope_id, subject_entity_id=event.target.entity_id, day_key=day_key, over_quota=bool(event.payload.get("over_quota")), event_id=event.event_id)
        self.record_diagnostic("proactive_mood_delivery", event.event_id, {"scope_id": event.target.scope_id, "entity_id": event.target.entity_id, "day_key": day_key})

    def invalidate_proactive_memory_cache(self, *, scope_id: str, subject_entity_id: str) -> None:
        """Invalidate cached memory retrieval after new chat or extracted memories."""
        with self._proactive_memory_cache_lock:
            self._proactive_memory_cache.pop((scope_id, subject_entity_id), None)

    def invalidate_database_caches(self) -> None:
        """Drop in-memory projections whose source rows may have changed after restore."""
        with self._proactive_memory_cache_lock:
            self._proactive_memory_cache.clear()
        self.world._cache.clear()
        self.world._unpersisted_days.clear()

    def proactive_snapshots(self, targets: tuple[ProactiveTarget, ...] = (), *, discover_existing: bool = False, share_event_source: ShareEventSource | None = None, now: datetime | None = None, role_daily_hard_cap: int = 6, skip_target=None, allowed_private_entity_ids: frozenset[str] | None = None) -> tuple[ConversationSnapshot, ...]:
        """Build proactive inputs from Stella-owned history and state.

        Callers may provide explicit targets for conversations that have not
        received a message yet. Existing conversations are discovered from the
        local history table, so the poller never depends on Sakura state or on
        a caller manually assembling memory/emotion hints.
        """
        current = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
        from .proactive.temporal import current_share, day_window
        day_start, day_end = day_window(current, self.config.timezone_name)
        pruned = self.history.prune_share_events(day_start=day_start.isoformat(), now=current.isoformat())
        if pruned:
            self.logger.info("proactive_share_candidates_expired count=%s calendar_date=%s", pruned, day_start.date())
            self.record_diagnostic("proactive_share_candidates_expired", day_start.date().isoformat(), {"count": pruned})
        summaries = self.history.conversation_summaries(scope_id=None) if discover_existing else ()
        summaries_by_key = {(item.scope_id, item.conversation_id, item.entity_id): item for item in summaries}
        target_map: dict[tuple[str, str, str, str], ProactiveTarget] = {
            (target.scope_id, target.entity_id, target.conversation_id, target.conversation_kind): target
            for target in targets
        }
        for summary in summaries if discover_existing else ():
            if summary.conversation_kind != "private":
                continue
            target = ProactiveTarget(
                summary.scope_id,
                summary.entity_id,
                summary.conversation_id,
                summary.conversation_kind,
            )
            target_map.setdefault((target.scope_id, target.entity_id, target.conversation_id, target.conversation_kind), target)

        if allowed_private_entity_ids is not None:
            # A host allowlist: only these private chats may receive proactive
            # messages, whether configured explicitly or discovered from history.
            target_map = {key: target for key, target in target_map.items()
                          if target.conversation_kind == "private" and target.entity_id in allowed_private_entity_ids}
        snapshots: list[ConversationSnapshot] = []
        role_day_key = self.world.day_key_of(current)
        role_sent_today = self.mood.role_daily_sent(day_key=role_day_key)
        for target in target_map.values():
            if skip_target is not None and skip_target(target, now=current):
                continue
            discovered_events: tuple[ShareEvent, ...] = ()
            plan = self.plan_world_day(scope_id=target.scope_id, subject_entity_id=target.entity_id, day_key=role_day_key)
            world_context = self.world_state_context(scope_id=target.scope_id, subject_entity_id=target.entity_id, now=current, plan=plan)
            world_shares = tuple(self.life_event_source.discover(target, now=current, plan=plan))
            matured = self.life_event_source.matured_events(now=current, plan=plan)
            if self.config.auto_relationship_enabled:
                try:
                    self.pipeline.decay_relationship(
                        scope_id=target.scope_id,
                        observer_role_id=self.config.role_id,
                        subject_entity_id=target.entity_id,
                        now=current.isoformat().replace("+00:00", "Z"),
                    )
                except Exception as exc:
                    self.record_diagnostic("proactive_relationship_decay_failed", target.entity_id, {"error_type": type(exc).__name__})
                    self.logger.error("proactive_relationship_decay_failed", extra={"target": target.entity_id, "error_type": type(exc).__name__}, exc_info=True)
            if self.life_event_source is not None:
                try:
                    external = tuple(share_event_source.discover(target, now=current)) if share_event_source else ()
                    discovered_events = tuple(valid for item in (*world_shares, *external)
                                              if (valid := current_share(item, now=current, timezone_name=self.config.timezone_name)) is not None)
                    for share in discovered_events:
                        self.record_share_event(
                            target,
                            event_id=share.event_id or hashlib.sha256(f"{share.source}|{share.title}|{share.details}|{share.url}".encode("utf-8")).hexdigest()[:24],
                            title=share.title,
                            details=share.details,
                            source=share.source,
                            url=share.url,
                            occurred_at=share.occurred_at or current.isoformat().replace("+00:00", "Z"),
                            expires_at=share.expires_at,
                            share_value=share.share_value,
                            tier_floor=share.tier_floor,
                            mood_delta=share.mood_delta,
                        )
                    if discovered_events:
                        self.record_diagnostic("proactive_share_discovery", target.entity_id, {"status": "accepted", "count": len(discovered_events), "source": "world_and_feed"})
                except Exception as exc:
                    self.record_diagnostic("proactive_share_discovery_failed", target.entity_id, {"status": "failed", "error_type": type(exc).__name__, "source": "world_and_feed"})
                    self.logger.error("proactive_share_discovery_failed", extra={"target": target.entity_id, "error_type": type(exc).__name__}, exc_info=True)
            summary_key = (target.scope_id, target.conversation_id, target.entity_id)
            summary = summaries_by_key.get(summary_key)
            if summary is None:
                summary = self.history.conversation_summary(
                    scope_id=target.scope_id,
                    conversation_id=target.conversation_id or target.scope_id,
                    entity_id=target.entity_id,
                )
            latest_turn, last_inbound_answered = self.history.latest_inbound_turn(
                scope_id=target.scope_id,
                conversation_id=target.conversation_id or target.scope_id,
                entity_id=target.entity_id,
            )
            query = "\n".join(item.text for item in latest_turn) or (summary.last_inbound_text if summary else "")
            memory_hint = ""
            if query and not last_inbound_answered:
                cache_key = (target.scope_id, target.entity_id)
                with self._proactive_memory_cache_lock:
                    cached = self._proactive_memory_cache.get(cache_key)
                    cache_valid = (
                        self.config.proactive_memory_cache_seconds > 0
                        and cached is not None
                        and cached[0] == summary.last_inbound_at
                        and cached[1] == query
                        and time.monotonic() - cached[2] < self.config.proactive_memory_cache_seconds
                    )
                    if cache_valid:
                        self._proactive_memory_cache.move_to_end(cache_key)
                if cache_valid:
                    memory_hint = cached[3]
                else:
                    try:
                        result = self.retriever.search(
                            query,
                            scope_id=target.scope_id,
                            entity_ids=(target.entity_id,),
                            role_id=self.config.role_id,
                            limit=3,
                        )
                        relevant = tuple(item for item in result.items if item.lexical_score > 0 or item.vector_score >= 0.35)
                        memory_hint = "; ".join(item.record.content for item in relevant[:3])
                        with self._proactive_memory_cache_lock:
                            self._proactive_memory_cache[cache_key] = (summary.last_inbound_at, query, time.monotonic(), memory_hint)
                            self._proactive_memory_cache.move_to_end(cache_key)
                            while len(self._proactive_memory_cache) > 512:
                                self._proactive_memory_cache.popitem(last=False)
                    except Exception as exc:
                        self.record_diagnostic("proactive_memory_snapshot_failed", target.entity_id, {"error_type": type(exc).__name__})
                        self.logger.error("proactive_memory_snapshot_failed", extra={"target": target.entity_id, "error_type": type(exc).__name__}, exc_info=True)
            emotion_hint = ""
            emotion = None
            try:
                emotion = self.emotion.decay(scope_id=target.scope_id, role_id=self.config.role_id, subject_entity_id=target.entity_id, now=current.isoformat().replace("+00:00", "Z"))
                values = emotion.to_dict()
                active = {key: round(float(value), 2) for key, value in values.items() if key not in {"updated_at", "version"} and abs(float(value)) >= 0.05}
                if active:
                    emotion_hint = json.dumps(active, ensure_ascii=False, sort_keys=True)
            except Exception as exc:
                emotion_hint = ""
                self.record_diagnostic("proactive_emotion_snapshot_failed", target.entity_id, {"error_type": type(exc).__name__})
                self.logger.error("proactive_emotion_snapshot_failed", extra={"target": target.entity_id, "error_type": type(exc).__name__}, exc_info=True)
            relationship = self.store.get_relationship(scope_id=target.scope_id, observer_role_id=self.config.role_id, subject_entity_id=target.entity_id)
            tier = self.resolve_relationship_tier(scope_id=target.scope_id, subject_entity_id=target.entity_id, relationship=relationship, observe_session=False)
            day_key = role_day_key
            commitments = self.store.list_commitments(
                scope_id=target.scope_id,
                role_id=self.config.role_id,
                subject_entity_id=target.entity_id,
                statuses=("accepted", "at_risk"),
            )
            material, mood_world_events = self.role_mood_inputs(now=current, day_key=day_key)
            ignored = self.history.ignored_proactive_days(scope_id=target.scope_id, conversation_id=target.conversation_id or target.scope_id,
                entity_id=target.entity_id, now=current, day_key_of=self.world.day_key_of)
            mood = self.mood.snapshot(scope_id=target.scope_id, subject_entity_id=target.entity_id, day_key=day_key,
                relationship=relationship, relationship_tier=tier, emotion=emotion, material=material,
                recent_warmth=(emotion.joy if emotion else 0.0), ignored_streak=ignored,
                world_events=mood_world_events)
            for commitment in commitments:
                value = commitment.get("commitment", commitment)
                window = value.get("window")
                if not window or not window[0] <= role_day_key <= window[1]:
                    continue
                detail = value.get("detail") or {}
                commitment_status = str(value.get("status", "accepted"))
                detail = value.get("detail") or {}
                # Normal commitments are released by their planned slot above.
                if commitment_status != "at_risk":
                    continue
                details = detail.get("material", "答应了和对方见面")
                if commitment_status == "at_risk":
                    details = f"约定有变：{details}"
                share = ShareEvent(
                    title=f"commitment:{value['kind']}",
                    details=details,
                    source="commitment",
                    event_id=f"commitment:{value['commitment_id']}:{role_day_key}",
                    occurred_at=day_start.isoformat(),
                    expires_at=day_end.isoformat(),
                    share_value=1.0,
                    tier_floor="acquaintance",
                )
                self.record_share_event(target, event_id=share.event_id, title=share.title,
                    details=share.details, source=share.source, url=share.url,
                    occurred_at=share.occurred_at, expires_at=share.expires_at,
                    share_value=share.share_value, tier_floor=share.tier_floor,
                    mood_delta=share.mood_delta)
            affect = "neutral"
            if emotion is not None:
                if emotion.anger >= 0.35 or (relationship and relationship.tension >= 0.45):
                    affect = "hurt"
                elif emotion.sadness >= 0.35:
                    affect = "quiet"
                elif emotion.joy >= 0.35:
                    affect = "warm"
            if affect == "neutral":
                affect = mood.affect
            historical_shares = tuple(
                ShareEvent(
                    item["title"],
                    item["details"],
                    source=item["source"],
                    url=item["url"],
                    event_id=item["event_id"],
                    occurred_at=item.get("occurred_at", ""),
                    expires_at=item.get("expires_at") or None,
                    share_value=float(item.get("share_value", 0.0)),
                    tier_floor=str(item.get("tier_floor", "acquaintance")),
                    mood_delta=float(item.get("mood_delta", 0.0)),
                )
                for item in self.history.share_events(
                    scope_id=target.scope_id,
                    conversation_id=target.conversation_id or target.scope_id,
                    entity_id=target.entity_id,
                    day_start=day_start.isoformat(), now=current.isoformat(), limit=100,
                )
            )
            shares_by_key: dict[str, ShareEvent] = {}
            for share in historical_shares:
                share = current_share(share, now=current, timezone_name=self.config.timezone_name)
                if share is None:
                    continue
                if share.source.startswith("world:") and not any(
                    (item.title, item.details, _parse_runtime_timestamp(item.occurred_at)) ==
                    (share.title, share.details, _parse_runtime_timestamp(share.occurred_at)) for item in world_shares):
                    continue
                key = share.event_id or f"{share.source}:{share.title}:{share.details}:{share.url}"
                shares_by_key.setdefault(key, share)
            shares = tuple(shares_by_key.values())
            snapshots.append(
                ConversationSnapshot(
                    target=target,
                    last_inbound_at=summary.last_inbound_at if summary else None,
                    last_inbound_text=summary.last_inbound_text if summary else "",
                    memory_hint=memory_hint,
                    emotion_hint=emotion_hint,
                    followup_hint=self.life_event_source.followup_hint(now=current, plan=plan, relationship_tier=tier),
                    share_events=shares,
                    relationship_tier=tier.value,
                    voice_relationship_band=tier.value,
                    modulation="tense" if relationship and relationship.tension >= 0.35 else "none",
                    affect=affect,
                    day_key=day_key,
                    appetite=mood.appetite,
                    quota=mood.quota,
                    hard_cap=mood.hard_cap,
                    sent_today=mood.sent_today,
                    over_quota_today=mood.over_quota_today,
                    conversation_context=self.conversation_context.history_text(
                        scope_id=target.scope_id, conversation_id=target.conversation_id or target.scope_id, entity_id=target.entity_id),
                    followup_expires_at=next((item.expires_at for item in matured if current < _parse_runtime_timestamp(item.expires_at)), None),
                    mood=mood.mood, ignored_days=ignored,
                    role_mood=mood.role_mood, social_drive=mood.connection_drive,
                    role_sent_today=role_sent_today, role_daily_hard_cap=role_daily_hard_cap,
                    last_inbound_answered=last_inbound_answered,
                    world_context=world_context,
                    natural_end_hold_until=self._natural_end_hold(target, current),
                )
            )
        return tuple(snapshots)

    def _natural_end_hold(self, target: ProactiveTarget, current: datetime) -> str | None:
        """Desktop D26 §5: proactive messages to this person wait until the closure's hold ends."""
        if target.conversation_kind == "group":
            return None
        try:
            record = self.history.closure(scope_id=target.scope_id,
                                          conversation_id=target.conversation_id or target.scope_id,
                                          entity_id=target.entity_id)
        except Exception:
            return None
        hold = (record or {}).get("proactive_hold_until")
        return str(hold) if hold else None

    def record_share_event(
        self,
        target: ProactiveTarget,
        *,
        event_id: str,
        title: str,
        details: str,
        source: str = "stella",
        url: str = "",
        occurred_at: str | None = None,
        expires_at: str | None = None,
        share_value: float = 0.0,
        tier_floor: str = "acquaintance",
        mood_delta: float = 0.0,
    ) -> None:
        changed = self.history.record_share_event(
            event_id=event_id,
            scope_id=target.scope_id,
            conversation_id=target.conversation_id or target.scope_id,
            entity_id=target.entity_id,
            title=title,
            details=details,
            source=source,
            url=url,
            occurred_at=occurred_at,
            expires_at=expires_at,
            share_value=share_value,
            tier_floor=tier_floor,
            mood_delta=mood_delta,
        )
        if changed:
            self.record_diagnostic("proactive_share_event_upsert", event_id, {"scope_id": target.scope_id, "entity_id": target.entity_id, "source": source})
        return changed

    def create_outbound_dispatcher(
        self,
        channel,
        *,
        sticker_catalog: StickerCatalog | None = None,
        sticker_search_provider: StickerSearchProvider | None = None,
        sticker_search_enabled: bool = False,
        sticker_cache_ttl_seconds: int = 86_400,
        sticker_policy: StickerPolicy | None = None,
    ) -> OutboundResponseDispatcher:
        """Create the shared normal-chat/proactive outbound response path."""
        catalog = sticker_catalog if sticker_catalog is not None else self.load_sticker_catalog()
        resolver = StickerResolver(
            catalog,
            remote=sticker_search_provider,
            remote_enabled=sticker_search_enabled,
            cache_ttl_seconds=sticker_cache_ttl_seconds,
            policy=sticker_policy or self.sticker_policy(),
            min_local_confidence=self.config.sticker_min_confidence,
            diagnostic_sink=self.record_diagnostic,
        )
        return OutboundResponseDispatcher(channel, sticker_resolver=resolver, diagnostic_sink=self.record_diagnostic)

    def _handle_inbound_text(
        self, text: str, *, scope_id: str, subject_entity_id: str,
        message_id: str | None, appraisal: Appraisal | None,
        conversation_id: str | None,
        received_at: str | None,
        metadata: dict[str, object],
        relationship_signal: RelationshipSignal | None = None,
        persist_history: bool = True,
        history_entity_id: str | None = None,
        event_entity_ids: tuple[str, ...] | None = None,
        origins: list[dict[str, str]] | None = None,
        count_relationship: bool = True,
        extra_counted: tuple[tuple[str, str], ...] = (),
        context_extra_entity_ids: tuple[str, ...] = (),
        context_group_only_entity_ids: tuple[str, ...] = (),
        group_remarks_for: str | None = None,
        event_text: str | None = None,
    ) -> PersonaContext:
        """``event_text`` is the source event's text (default: ``text``); empty writes no event."""
        conversation = conversation_id or scope_id
        if origins is None:
            origins = [{"conversation_kind": "group" if metadata.get("conversation_kind") == "group" else "private",
                        "conversation_id": conversation}]
        if persist_history:
            self.history.append(
                ConversationMessage(
                    message_id=message_id or f"inbound:{scope_id}:{hash(text)}",
                    scope_id=scope_id,
                    conversation_id=conversation,
                    entity_id=subject_entity_id,
                    role="user",
                    text=text,
                    occurred_at=received_at or "",
                    sender_id=subject_entity_id,
                    content_kinds=tuple(metadata.get("content_kinds", ())),
                    metadata={**metadata, "conversation_kind": metadata.get("conversation_kind", "private")},
                )
            )
        self.invalidate_proactive_memory_cache(scope_id=scope_id, subject_entity_id=subject_entity_id)
        event_content = text if event_text is None else event_text
        if event_content:
            self.pipeline.ingest_event(
                event_content, scope_id=scope_id, entity_ids=event_entity_ids or (subject_entity_id,),
                source="user_message",
                role_id=self.config.role_id,
                # The extraction worker reuses this source event id. Keeping one
                # idempotency key prevents a reply path and the background memory
                # path from writing duplicate event memories for one message.
                idempotency_key=(f"source-event:{message_id}" if message_id else None),
                event_id=(message_id or hashlib.sha256(f"{scope_id}\0{conversation}\0{message_id}".encode("utf-8")).hexdigest() if message_id else None),
                metadata={**metadata, "origins": origins},
                # Desktop K32: a replayed message keeps its first event instead of failing the turn.
                replay_changed_content=True,
            )
        if count_relationship:
            self._account_person(scope_id=scope_id, subject_entity_id=subject_entity_id, appraisal=appraisal,
                                 relationship_signal=relationship_signal, received_at=received_at,
                                 message_id=message_id, conversation=conversation, text=text)
        for other, other_text in extra_counted:
            # D24 §5: another speaker of this group turn who addressed her counts too.
            other_id = f"{message_id or conversation}:{other}"
            other_appraisal = self.appraisal.evaluate(
                other_id, other_text or "[empty inbound message]", occurred_at=received_at or None,
                content_kinds=("text",)) if self.config.auto_appraisal_enabled else None
            self._account_person(scope_id=scope_id, subject_entity_id=other, appraisal=other_appraisal,
                                 relationship_signal=self._relationship_signal(other_appraisal, other, other_id),
                                 received_at=received_at, message_id=other_id, conversation=conversation,
                                 text=other_text)
        remarks = (self._group_remarks(scope_id=scope_id, sender_id=group_remarks_for, received_at=received_at)
                   if group_remarks_for else ())
        return self.contexts.assemble(
            role_id=self.config.role_id, scope_id=scope_id,
            subject_entity_id=subject_entity_id, query=text,
            limit=self.config.default_limit,
            conversation_id=conversation,
            exclude_message_id=message_id,
            history_entity_id=history_entity_id,
            extra_entity_ids=context_extra_entity_ids,
            group_only_entity_ids=context_group_only_entity_ids,
            group_remarks=remarks,
        )

    def _account_person(self, *, scope_id: str, subject_entity_id: str, appraisal, relationship_signal,
                        received_at: str | None, message_id: str | None, conversation: str, text: str) -> None:
        """Emotion, relationship and contact mood for one person (D24 §5: only when addressed)."""
        if appraisal is not None:
            try:
                self.emotion.reduce(appraisal, scope_id=scope_id, role_id=self.config.role_id, subject_entity_id=subject_entity_id)
                self.record_diagnostic("emotion_transition", appraisal.event_id, {"scope_id": scope_id, "status": "committed"})
            except Exception as exc:
                self.record_diagnostic("emotion_transition_failed", appraisal.event_id, {"scope_id": scope_id, "status": "failed", "error_type": type(exc).__name__})
                self.logger.error("emotion_transition_failed", extra={"event_id": appraisal.event_id, "error_type": type(exc).__name__}, exc_info=True)
        if self.config.auto_relationship_enabled:
            try:
                self.pipeline.decay_relationship(
                    scope_id=scope_id,
                    observer_role_id=self.config.role_id,
                    subject_entity_id=subject_entity_id,
                    now=received_at or None,
                )
            except Exception as exc:
                self.record_diagnostic("relationship_decay_failed", subject_entity_id, {"scope_id": scope_id, "error_type": type(exc).__name__})
                self.logger.error("relationship_decay_failed", extra={"subject": subject_entity_id, "error_type": type(exc).__name__}, exc_info=True)
        if relationship_signal is not None and self.config.auto_relationship_enabled:
            try:
                relationship = self.pipeline.apply_relationship(relationship_signal, scope_id=scope_id)
                self.record_diagnostic("relationship_projection", relationship_signal.signal_id, {"scope_id": scope_id, "status": "committed", "evidence_count": relationship.evidence_count})
            except Exception as exc:
                self.record_diagnostic("relationship_projection_failed", relationship_signal.signal_id, {"scope_id": scope_id, "status": "failed", "error_type": type(exc).__name__})
                self.logger.error("relationship_projection_failed", extra={"signal_id": relationship_signal.signal_id, "error_type": type(exc).__name__}, exc_info=True)
        try:
            current = _parse_runtime_timestamp(received_at)
            day_key = self.world.day_key_of(current)
            self.mood.record_response(scope_id=scope_id, subject_entity_id=subject_entity_id, day_key=day_key,
                event_id=message_id or hashlib.sha256(f"{conversation}:{received_at}:{text}".encode()).hexdigest())
            relationship = self.store.get_relationship(scope_id=scope_id, observer_role_id=self.config.role_id, subject_entity_id=subject_entity_id)
            emotion = self.emotion.load(scope_id=scope_id, role_id=self.config.role_id, subject_entity_id=subject_entity_id)
            material, mood_world_events = self.role_mood_inputs(now=current, day_key=day_key)
            self.mood.snapshot(scope_id=scope_id, subject_entity_id=subject_entity_id, day_key=day_key,
                relationship=relationship, relationship_tier=self.resolve_relationship_tier(scope_id=scope_id, subject_entity_id=subject_entity_id, relationship=relationship),
                emotion=emotion, recent_warmth=emotion.joy, material=material,
                world_events=mood_world_events)
        except Exception as exc:
            self.record_diagnostic("mood_response_accounting_failed", subject_entity_id, {"error_type": type(exc).__name__})
            self.logger.exception("mood_response_accounting_failed")

    def _group_remarks(self, *, scope_id: str, sender_id: str, received_at: str | None) -> tuple[str, ...]:
        """D24 §4.1: this person's own group messages of the last 72 hours, at most 20, each
        cut to 200 characters, 3000 in all, labelled with the group's name."""
        try:
            now = _parse_runtime_timestamp(received_at)
            since = (now - timedelta(hours=GROUP_REMARKS_HOURS)).isoformat()
            messages = self.history.group_remarks(scope_id=scope_id, sender_id=sender_id, since=since,
                                                  limit=GROUP_REMARKS_LIMIT)
        except Exception as exc:
            self.record_diagnostic("context_group_remarks_unavailable", "runtime",
                                   {"error_type": type(exc).__name__})
            return ()
        lines: list[str] = []
        total = 0
        for message in reversed(messages):  # newest first while budgeting
            label = self.conversation_labels.get(message.conversation_id) or ""
            where = f"在群「{label}」里" if label else "在一个群里"
            body = " ".join(message.text.split())[:GROUP_REMARK_CHARS]
            line = f"{where}（{message.occurred_at}）：{body}"
            if total + len(line) > GROUP_REMARKS_TOTAL_CHARS:
                break
            total += len(line)
            lines.append(line)
        return tuple(reversed(lines))

    def record_interaction(self, *, scope_id: str, subject_entity_id: str, turn_id: str,
                           conversation_kind: str = "private", occurred_at: str | None = None):
        """K21: one turn the user started and the role answered. Idempotent per turn; never raises.

        Adds a small trust/affection step on top of the keyword appraisal, capped per
        contact per role day (``INTERACTION_DAILY_CAP`` for each dimension)."""
        if not self.config.auto_relationship_enabled or not turn_id or not subject_entity_id:
            return None
        try:
            day_key = self.world.day_key_of(_parse_runtime_timestamp(occurred_at))
            prefix = f"interaction:{day_key}:"
            used = self.store.relationship_evidence_hints(
                scope_id=scope_id, observer_role_id=self.config.role_id,
                subject_entity_id=subject_entity_id, signal_prefix=prefix)
            factor = INTERACTION_GROUP_FACTOR if conversation_kind == "group" else 1.0
            trust = min(INTERACTION_TRUST_STEP * factor,
                        max(0.0, INTERACTION_DAILY_CAP - sum(item.get("trust", 0.0) for item in used)))
            affection = min(INTERACTION_AFFECTION_STEP * factor,
                            max(0.0, INTERACTION_DAILY_CAP - sum(item.get("affection", 0.0) for item in used)))
            if trust <= 1e-9 and affection <= 1e-9:
                return None
            turn_hash = hashlib.sha256(f"{scope_id}\0{subject_entity_id}\0{turn_id}".encode("utf-8")).hexdigest()[:24]
            signal = RelationshipSignal(
                observer_role_id=self.config.role_id, subject_entity_id=subject_entity_id,
                valence=0.05, importance=0.1, source_event_id=turn_id,
                # Every dimension is explicit: nothing else moves on an ordinary turn.
                dimension_hints={"trust": round(trust, 6), "affection": round(affection, 6),
                                 "attachment": 0.0, "romantic_attraction": 0.0, "tension": 0.0},
                signal_id=prefix + turn_hash,
            )
            relationship = self.pipeline.apply_relationship(signal, scope_id=scope_id)
            self.invalidate_proactive_memory_cache(scope_id=scope_id, subject_entity_id=subject_entity_id)
            self.record_diagnostic("relationship_interaction", signal.signal_id,
                                   {"scope_id": scope_id, "status": "committed", "evidence_count": relationship.evidence_count})
            return relationship
        except Exception as exc:
            self.record_diagnostic("relationship_interaction_failed", subject_entity_id, {"scope_id": scope_id, "error_type": type(exc).__name__})
            self.logger.error("relationship_interaction_failed", extra={"error_type": type(exc).__name__}, exc_info=True)
            return None

    def _relationship_signal(self, appraisal: Appraisal | None, subject_entity_id: str, event_id: str | None) -> RelationshipSignal | None:
        if appraisal is None or not self.config.auto_relationship_enabled:
            return None
        step = appraisal.valence * appraisal.confidence * appraisal.relevance * 0.12
        hints = {
            "trust": max(-0.08, min(0.08, step + appraisal.social_cue * 0.025)),
            "affection": max(-0.08, min(0.08, step * 1.1)),
            "attachment": max(-0.05, min(0.05, step * 0.6)),
            "tension": max(-0.08, min(0.08, -step + max(0.0, -appraisal.social_cue) * 0.03)),
        }
        return RelationshipSignal(
            observer_role_id=self.config.role_id,
            subject_entity_id=subject_entity_id,
            valence=appraisal.valence,
            importance=max(0.1, appraisal.relevance * appraisal.confidence),
            source_event_id=event_id or appraisal.event_id,
            dimension_hints=hints,
            signal_id=f"relationship:{appraisal.event_id}",
        )

    def health(self) -> dict[str, Any]:
        return {"product": "stella", "status": "ready", "data_dir": str(self.data_dir), "store": "sqlite", "vector_provider": self.embedding.model, "resources": process_resource_snapshot(), "sakura_dependency": False}


def _parse_runtime_timestamp(value: str | None) -> datetime:
    if not value:
        return datetime.now(timezone.utc)
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)

