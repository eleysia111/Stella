from __future__ import annotations

import asyncio
import functools
import hashlib
import logging
import math
import threading
import time
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable, Sequence

from .media.wechat_video import FIRST, WechatVideo
from .media import MediaKind, NormalizedInbound
from .proactive.failures import error_site, safe_error_code
from .media.unavailable import UNAVAILABLE_MEDIA_RULE, has_unavailable_media, mark_media_status, media_xml_kind
from .media.links import LINK_READ_TIMEOUT_SECONDS, LINK_RULE, has_links, links_to_read, mark_links, with_link_result
from .memory.extraction import extraction_request
from .person import SUBJECT_KEY, group_turn_roles, mentioned_people, speaker_of, subject_of, unify_scope
from . import closure as natural_end
from .closure_migration import ready as closures_ready
from .rate_limit import SHARED_COOLDOWN, is_rate_limited
from .proactive.life_events import CompositeShareEventSource
from .proactive.mood_expression import effective_role_prompt
from .surfing.companion import ASKED_NOTHING_RULE, BILIBILI_BROWSE_INTERVAL_SECONDS, COOLDOWN_RETRY_SECONDS, MAX_COOLDOWN_RETRIES, Surfing
from .media.wechat_emoji import (FETCH_TIMEOUT_SECONDS, EmojiFetcher, EmojiFetchError, log_emoji_miss,
                                  parse_emoji_xml)
from .capabilities import CapabilityStatus, component_capabilities, report_capabilities
from .memory import BeliefExtractionRequest, BeliefExtractor, EmbeddingIndexConfig, MemoryExtractionRequest, MemoryExtractor, ConsolidationConfig, MemoryPromotionWorker, PromotionConfig, RetentionConfig, RetentionWorker
from .outbound import OutboundDispatchResult, OutboundDeliveryGuardRejected
from .turns import InboundTurnBuffer, combine_turn, conversation_key
from .proactive import (
    ProactivePoller, ProactiveTarget, ShareEventSource,
    RoleMoodExpressionConfig, detect_commitment_proposal, is_explicit_acceptance,
)
from .providers import TextGenerationRequest, TextProvider
from .runtime import StellaRuntime
from .observability import process_resource_snapshot
from .roles import RolePackage, load_role_package
from .proactive.tiers import RelationshipTier, resolve_tier


@dataclass(frozen=True)
class StellaServiceConfig:
    model: str
    role_prompt: str = ""
    role_package: RolePackage | None = None
    primary_user_ids: tuple[str, ...] = ()
    scope_prefix: str = "wechatpadpro"
    queue_size: int = 100
    proactive_discover_existing: bool = False
    memory_extraction_enabled: bool = True
    belief_extraction_enabled: bool = True
    consolidation_enabled: bool = True
    consolidation_interval_seconds: float = 60.0
    consolidation_min_age_seconds: int = 300
    consolidation_batch_size: int = 20
    consolidation_max_attempts: int = 3
    consolidation_retry_delay_seconds: int = 60
    consolidation_cluster_window_seconds: int = 86_400
    consolidation_narrative_enabled: bool = True
    consolidation_narrative_timeout_seconds: float = 30.0
    consolidation_narrative_max_chars: int = 800
    # Desktop K44: with consolidation off (no WeChat channel), still give old episodes stories.
    narrative_backfill_enabled: bool = False
    retention_enabled: bool = True
    retention_interval_seconds: float = 86_400.0
    retention_batch_size: int = 1_000
    promotion_enabled: bool = True
    promotion_interval_seconds: float = 60.0
    promotion_batch_size: int = 20
    promotion_ready_episode_threshold: int = 8
    promotion_idle_seconds: int = 86_400
    promotion_retry_delay_seconds: int = 300
    promotion_lease_seconds: int = 300
    embedding_index_enabled: bool = True
    embedding_index_interval_seconds: float = 30.0
    embedding_index_batch_size: int = 16
    mood_expression_enabled: bool = True
    mood_expression_interval_seconds: float = 60.0
    mood_expression_timeout_seconds: float = 8.0
    document_failure_grace_seconds: float = 15.0
    document_duplicate_window_seconds: float = 10.0
    turn_quiet_seconds: float = 2.0
    turn_active_seconds: float = 5.0
    turn_continuation_seconds: float = 2.0
    turn_max_seconds: float = 8.0
    media_prepare_timeout_seconds: float = 90.0
    # Desktop K22a: fetch received WeChat stickers from the CDN reference in the message.
    wechat_emoji_fetch_enabled: bool = True
    conversation_concurrency: int = 4
    role_switch_drain_seconds: float = 30.0
    turn_max_regenerations: int = 2
    # "always" keeps Core's historical behaviour. "mention" records every
    # group message (history, memory and belief extraction) but only replies
    # when the text contains "@" + one of ``group_mention_names`` (the
    # account nickname) or one of ``group_trigger_names`` (the role's name).
    group_reply_policy: str = "always"
    group_mention_names: tuple[str, ...] = ()
    group_trigger_names: tuple[str, ...] = ()
    # ``None`` accepts every conversation the listener delivers; a tuple is an
    # allowlist of provider conversation IDs checked before anything is staged.
    inbound_allowed_conversation_ids: tuple[str, ...] | None = None
    # ``None`` keeps proactive discovery unrestricted; a tuple limits proactive
    # targets (explicit and discovered) to these private-chat entity IDs.
    proactive_allowed_entity_ids: tuple[str, ...] | None = None
    # Desktop D26 (Q18): she may wind a private chat down naturally (continue / linger / close).
    natural_end_enabled: bool = True
    natural_end_gap_hours: float = 6.0
    natural_end_busy_cooldown_hours: float = 3.0
    # Extra names she answers to (G2), on top of ``group_trigger_names``.
    natural_end_names: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not self.model.strip():
            raise ValueError("model must be non-empty")
        if not self.scope_prefix.strip():
            raise ValueError("scope_prefix must be non-empty")
        if self.role_package is not None and not isinstance(self.role_package, RolePackage):
            raise ValueError("role_package must be a Stella RolePackage")
        if not isinstance(self.primary_user_ids, tuple) or any(not isinstance(item, str) or not item.strip() for item in self.primary_user_ids):
            raise ValueError("primary_user_ids must be a tuple of non-empty ids")
        if type(self.queue_size) is not int or not 1 <= self.queue_size <= 10_000:
            raise ValueError("queue_size out of range")
        if not isinstance(self.memory_extraction_enabled, bool):
            raise ValueError("memory_extraction_enabled must be boolean")
        if not isinstance(self.belief_extraction_enabled, bool):
            raise ValueError("belief_extraction_enabled must be boolean")
        if not isinstance(self.consolidation_enabled, bool):
            raise ValueError("consolidation_enabled must be boolean")
        if not isinstance(self.consolidation_narrative_enabled, bool):
            raise ValueError("consolidation_narrative_enabled must be boolean")
        if not isinstance(self.narrative_backfill_enabled, bool):
            raise ValueError("narrative_backfill_enabled must be boolean")
        if not isinstance(self.retention_enabled, bool):
            raise ValueError("retention_enabled must be boolean")
        if not isinstance(self.promotion_enabled, bool):
            raise ValueError("promotion_enabled must be boolean")
        if not isinstance(self.embedding_index_enabled, bool):
            raise ValueError("embedding_index_enabled must be boolean")
        if not isinstance(self.mood_expression_enabled, bool):
            raise ValueError("mood_expression_enabled must be boolean")
        if not isinstance(self.natural_end_enabled, bool):
            raise ValueError("natural_end_enabled must be boolean")
        if not 1 <= float(self.natural_end_gap_hours) <= 24:
            raise ValueError("natural_end_gap_hours out of range")
        if not 1 <= float(self.natural_end_busy_cooldown_hours) <= 12:
            raise ValueError("natural_end_busy_cooldown_hours out of range")
        if not math.isfinite(float(self.consolidation_interval_seconds)) or self.consolidation_interval_seconds < 0:
            raise ValueError("consolidation_interval_seconds must be finite and non-negative")
        for name in ("consolidation_min_age_seconds", "consolidation_retry_delay_seconds", "consolidation_cluster_window_seconds"):
            value = getattr(self, name)
            if type(value) is not int or value < 0:
                raise ValueError(f"{name} must be a non-negative integer")
        if not 60 <= self.consolidation_cluster_window_seconds <= 2_592_000:
            raise ValueError("consolidation_cluster_window_seconds must be between 60 seconds and 30 days")
        if type(self.consolidation_batch_size) is not int or not 1 <= self.consolidation_batch_size <= 1_000:
            raise ValueError("consolidation_batch_size must be between 1 and 1000")
        if type(self.consolidation_max_attempts) is not int or not 1 <= self.consolidation_max_attempts <= 20:
            raise ValueError("consolidation_max_attempts must be between 1 and 20")
        if (
            not math.isfinite(float(self.consolidation_narrative_timeout_seconds))
            or not 0.1 <= float(self.consolidation_narrative_timeout_seconds) <= 30
        ):
            raise ValueError("consolidation_narrative_timeout_seconds must be between 0.1 and 30")
        if type(self.consolidation_narrative_max_chars) is not int or not 80 <= self.consolidation_narrative_max_chars <= 2_000:
            raise ValueError("consolidation_narrative_max_chars must be between 80 and 2000")
        if not math.isfinite(float(self.retention_interval_seconds)) or self.retention_interval_seconds < 60:
            raise ValueError("retention_interval_seconds must be at least 60")
        if type(self.retention_batch_size) is not int or not 1 <= self.retention_batch_size <= 10_000:
            raise ValueError("retention_batch_size must be between 1 and 10000")
        if not math.isfinite(float(self.promotion_interval_seconds)) or self.promotion_interval_seconds < 1:
            raise ValueError("promotion_interval_seconds must be at least 1")
        for name in ("promotion_batch_size", "promotion_ready_episode_threshold", "promotion_idle_seconds", "promotion_retry_delay_seconds", "promotion_lease_seconds"):
            if type(getattr(self, name)) is not int or getattr(self, name) < 1:
                raise ValueError(f"{name} must be a positive integer")
        if self.promotion_batch_size > 1_000 or self.promotion_ready_episode_threshold > 1_000:
            raise ValueError("promotion batch and threshold must not exceed 1000")
        if not math.isfinite(float(self.embedding_index_interval_seconds)) or self.embedding_index_interval_seconds < 0:
            raise ValueError("embedding_index_interval_seconds must be finite and non-negative")
        if type(self.embedding_index_batch_size) is not int or not 1 <= self.embedding_index_batch_size <= 1_000:
            raise ValueError("embedding_index_batch_size must be between 1 and 1000")
        if not math.isfinite(float(self.mood_expression_interval_seconds)) or self.mood_expression_interval_seconds < 1:
            raise ValueError("mood_expression_interval_seconds must be at least 1")
        if not math.isfinite(float(self.mood_expression_timeout_seconds)) or not 0.1 <= self.mood_expression_timeout_seconds <= 30:
            raise ValueError("mood_expression_timeout_seconds must be between 0.1 and 30")
        if not math.isfinite(float(self.document_failure_grace_seconds)) or not 0 <= self.document_failure_grace_seconds <= 30:
            raise ValueError("document_failure_grace_seconds must be between 0 and 30")
        if not math.isfinite(float(self.document_duplicate_window_seconds)) or not 0 <= self.document_duplicate_window_seconds <= 300:
            raise ValueError("document_duplicate_window_seconds must be between 0 and 300")
        for name in ("turn_quiet_seconds", "turn_active_seconds", "turn_continuation_seconds", "turn_max_seconds", "media_prepare_timeout_seconds"):
            if not math.isfinite(float(getattr(self, name))) or not 0 < getattr(self, name) <= 300:
                raise ValueError(f"{name} must be finite and between 0 and 300")
        if type(self.conversation_concurrency) is not int or not 1 <= self.conversation_concurrency <= 32:
            raise ValueError("conversation_concurrency must be between 1 and 32")
        if not math.isfinite(float(self.role_switch_drain_seconds)) or not 1 <= self.role_switch_drain_seconds <= 300:
            raise ValueError("role_switch_drain_seconds must be between 1 and 300")
        if type(self.turn_max_regenerations) is not int or not 0 <= self.turn_max_regenerations <= 5:
            raise ValueError("turn_max_regenerations must be between 0 and 5")
        if self.group_reply_policy not in {"always", "mention"}:
            raise ValueError("group_reply_policy must be always or mention")
        for name in ("group_mention_names", "group_trigger_names"):
            value = getattr(self, name)
            if not isinstance(value, tuple) or any(not isinstance(item, str) or not item.strip() for item in value):
                raise ValueError(f"{name} must be a tuple of non-empty names")
        for name in ("inbound_allowed_conversation_ids", "proactive_allowed_entity_ids"):
            value = getattr(self, name)
            if value is not None and (not isinstance(value, tuple) or any(
                    not isinstance(item, str) or not item.strip() for item in value)):
                raise ValueError(f"{name} must be None or a tuple of non-empty ids")


@dataclass(frozen=True)
class TextProviderBinding:
    provider: TextProvider
    model: str
    provider_id: str | None = None


class _SwitchableTextProvider:
    def __init__(self, provider: TextProvider, model: str) -> None:
        initial = TextProviderBinding(provider=provider, model=model)
        self._initial = initial
        self._binding = initial
        self._lock = threading.RLock()

    def snapshot(self) -> TextProviderBinding:
        with self._lock:
            return self._binding

    def activate(self, provider: TextProvider, model: str, provider_id: str) -> None:
        if not callable(getattr(provider, "complete", None)):
            raise ValueError("provider must implement complete")
        if not isinstance(model, str) or not model.strip():
            raise ValueError("model must be non-empty")
        if not isinstance(provider_id, str) or not provider_id.strip():
            raise ValueError("provider_id must be non-empty")
        with self._lock:
            self._binding = TextProviderBinding(provider, model.strip(), provider_id.strip())

    def reset(self) -> None:
        with self._lock:
            self._binding = self._initial

    @staticmethod
    def complete_with(binding: TextProviderBinding, request: TextGenerationRequest) -> str:
        return binding.provider.complete(replace(request, model=binding.model))

    def complete(self, request: TextGenerationRequest) -> str:
        return self.complete_with(self.snapshot(), request)

    def capability_status(self):
        binding = self.snapshot()
        capability_status = getattr(binding.provider, "capability_status", None)
        return capability_status() if callable(capability_status) else {}


class StellaService:
    """Own Stella's inbound, response and proactive task lifecycles."""

    def __init__(self, runtime: StellaRuntime, provider: TextProvider, channel: Any, *, config: StellaServiceConfig, poller: ProactivePoller, proactive_targets: Sequence[ProactiveTarget] = (), listener: Any | None = None, share_event_source: ShareEventSource | None = None, event_sink: Callable[[str, dict[str, Any]], None] | None = None) -> None:
        if event_sink is not None and not callable(event_sink):
            raise TypeError("event_sink must be callable")
        self.event_sink = event_sink
        self._mood_labels: dict[tuple[str, str], str] = {}
        self.runtime = runtime
        self.config = config
        self._provider_router = _SwitchableTextProvider(provider, config.model)
        self.provider = self._provider_router
        self.channel = channel
        self.poller = poller
        self.role_package = config.role_package or getattr(runtime.config, "role_package", None)
        if self.role_package is None and isinstance(runtime, StellaRuntime):
            self.role_package = load_role_package(
                runtime.config.role_id,
                override_path=getattr(runtime.config, "role_package_root", None),
            )
        generator = getattr(self.poller, "generator", None)
        if generator is not None:
            if hasattr(generator, "provider"):
                generator.provider = self.provider
            if hasattr(generator, "role_package") and not getattr(generator, "role_prompt", ""):
                generator.role_package = self.role_package
            if hasattr(generator, "primary_user_ids") and not generator.primary_user_ids:
                generator.primary_user_ids = config.primary_user_ids
            if config.role_prompt and hasattr(generator, "role_prompt") and not generator.role_prompt:
                generator.role_prompt = config.role_prompt
        self.listener = listener
        self._listener_task_name = str(
            getattr(listener, "task_name", "stella-wechatpadpro-listener")
        )
        self.share_event_source = share_event_source
        self.logger = logging.getLogger("stella.service")
        # Desktop K49 (D27): the thought pool. Off until the host gives settings that turn it on.
        self.surfing = Surfing(store=getattr(runtime, "store", None),
                               role_id=lambda: runtime.config.role_id,
                               timezone_name=getattr(getattr(runtime, "config", None), "timezone_name", "Asia/Shanghai"),
                               diagnostic=getattr(runtime, "record_diagnostic", None))
        self._thought_tasks: set[asyncio.Task[Any]] = set()
        self._bilibili_browser = None
        self._wechat_video = None
        self._video_tickets = {}
        delivery_hooks = getattr(runtime, "proactive_delivery_hooks", None)
        if isinstance(delivery_hooks, list):
            delivery_hooks.append(lambda event: self.surfing.record_proactive(event, now=datetime.now(timezone.utc)))
        if generator is not None and hasattr(generator, "thought_share"):
            generator.thought_share = self.surfing
        allowed_targets = config.proactive_allowed_entity_ids
        self._proactive_targets = tuple(
            target for target in proactive_targets
            if allowed_targets is None or (target.conversation_kind == "private" and target.entity_id in allowed_targets)
        )
        self._stop_event: asyncio.Event | None = None
        self._queue: asyncio.Queue[NormalizedInbound] | None = None
        self._worker_stop_event: asyncio.Event | None = None
        self._tasks: list[asyncio.Task[Any]] = []
        self._pending_document_fallbacks: dict[str, asyncio.Task[Any]] = {}
        self._pending_document_recovery_signatures: dict[str, tuple[str, tuple[tuple[str, str, str], ...]]] = {}
        self._document_fallback_message_fingerprints: dict[str, str] = {}
        self._suppressed_document_fallbacks: set[str] = set()
        self._recent_document_fallback_recoveries: dict[str, tuple[float, tuple[str, tuple[tuple[str, str, str], ...]]]] = {}
        self._recent_document_fingerprints: dict[str, float] = {}
        self._started = False
        self._lifecycle_lock = asyncio.Lock()
        self._sticker_catalog = runtime.load_sticker_catalog()
        self._draw_guidance = None
        self._dispatcher = runtime.create_outbound_dispatcher(
            channel,
            sticker_catalog=self._sticker_catalog,
            sticker_policy=runtime.sticker_policy(
                persona_id=getattr(self.role_package, "role_id", getattr(runtime.config, "role_id", ""))
            ),
        )
        self._memory_extractor = MemoryExtractor(self.provider, model=config.model) if config.memory_extraction_enabled else None
        self._belief_extractor = BeliefExtractor(self.provider, model=config.model) if config.belief_extraction_enabled else None
        self._consolidation_worker = runtime.create_consolidation_worker(
            config=ConsolidationConfig(
                interval_seconds=config.consolidation_interval_seconds,
                min_age_seconds=config.consolidation_min_age_seconds,
                batch_size=config.consolidation_batch_size,
                max_attempts=config.consolidation_max_attempts,
                retry_delay_seconds=config.consolidation_retry_delay_seconds,
                cluster_window_seconds=config.consolidation_cluster_window_seconds,
            ),
            narrative_provider=self.provider,
            narrative_model=config.model,
            narrative_enabled=config.consolidation_narrative_enabled,
            narrative_timeout_seconds=config.consolidation_narrative_timeout_seconds,
            narrative_max_chars=config.consolidation_narrative_max_chars,
        ) if config.consolidation_enabled else None
        # Desktop K44: the backfill alone, for hosts that run no consolidation (no channel).
        self._narrative_backfill_worker = runtime.create_consolidation_worker(
            config=ConsolidationConfig(interval_seconds=config.consolidation_interval_seconds),
            narrative_provider=self.provider,
            narrative_model=config.model,
            narrative_enabled=True,
            narrative_timeout_seconds=config.consolidation_narrative_timeout_seconds,
            narrative_max_chars=config.consolidation_narrative_max_chars,
            backfill_only=True,
        ) if config.narrative_backfill_enabled and not config.consolidation_enabled else None
        self._embedding_index_worker = runtime.create_embedding_index_worker(
            config=EmbeddingIndexConfig(
                interval_seconds=config.embedding_index_interval_seconds,
                batch_size=config.embedding_index_batch_size,
            )
        ) if config.embedding_index_enabled else None
        self._retention_worker = runtime.create_retention_worker(
            config=RetentionConfig(
                enabled=config.retention_enabled,
                interval_seconds=config.retention_interval_seconds,
                batch_size=config.retention_batch_size,
            )
        ) if config.retention_enabled else None
        self._promotion_worker = runtime.create_promotion_worker(
            self.provider,
            model=config.model,
            role_id=runtime.config.role_id,
            config=PromotionConfig(
                enabled=config.promotion_enabled,
                interval_seconds=config.promotion_interval_seconds,
                batch_size=config.promotion_batch_size,
                ready_episode_threshold=config.promotion_ready_episode_threshold,
                idle_seconds=config.promotion_idle_seconds,
                retry_delay_seconds=config.promotion_retry_delay_seconds,
                lease_seconds=config.promotion_lease_seconds,
            ),
        ) if config.promotion_enabled else None
        expression_factory = getattr(runtime, "create_role_mood_expression_worker", None)
        self._mood_expression_worker = expression_factory(
            self.provider, model=config.model, role_package=self.role_package,
            role_prompt=config.role_prompt,
            config=RoleMoodExpressionConfig(
                enabled=config.mood_expression_enabled,
                interval_seconds=config.mood_expression_interval_seconds,
                timeout_seconds=config.mood_expression_timeout_seconds,
            ),
        ) if config.mood_expression_enabled and callable(expression_factory) else None
        if self._mood_expression_worker is None:
            # Reading an existing expression cache still needs the current
            # identity when this host disables background generation.
            self._refresh_mood_expression_binding()
        self._received_count = 0
        self._replied_count = 0
        self._failed_count = 0
        self._turn_buffer = InboundTurnBuffer(quiet=config.turn_quiet_seconds, active=config.turn_active_seconds,
            continuation=config.turn_continuation_seconds, maximum=config.turn_max_seconds)
        self._conversation_tasks: dict[tuple[str, str, str], asyncio.Task] = {}
        self._prepare_tasks: set[asyncio.Task] = set()
        self._observed_inbounds: dict[tuple, NormalizedInbound] = {}
        # K22a: (provider_id, model) pairs whose chat model rejected image input.
        self._no_vision_bindings: set[tuple[str, str]] = set()
        self._generation_slots = asyncio.Semaphore(config.conversation_concurrency)
        self._media_slots = asyncio.Semaphore(config.conversation_concurrency)
        self._flushing = False
        self._accepting = False
        self._role_staging_history = None
        self._role_activation_paused = False
        self._role_unavailable = False
        self._role_drain_resume = None
        self.runtime.conversation_context.provider = self.provider
        self.runtime.conversation_context.model = config.model

    def text_provider_snapshot(self) -> TextProviderBinding:
        return self._provider_router.snapshot()

    def set_active_text_provider(self, provider: TextProvider, model: str, provider_id: str) -> TextProviderBinding:
        self._provider_router.activate(provider, model, provider_id)
        self.config = replace(self.config, model=model.strip())
        self.runtime.conversation_context.model = model.strip()
        self._refresh_mood_expression_binding()
        return self._provider_router.snapshot()

    def clear_active_text_provider(self) -> TextProviderBinding:
        self._provider_router.reset()
        binding = self._provider_router.snapshot()
        self.config = replace(self.config, model=binding.model)
        self.runtime.conversation_context.model = binding.model
        self._refresh_mood_expression_binding()
        return binding

    def _refresh_mood_expression_binding(self) -> None:
        worker = self._mood_expression_worker
        if worker is not None:
            worker.provider = self.provider
            worker.role_prompt = self.config.role_prompt
            worker.invalidate()
        configure = getattr(self.runtime, "configure_role_mood_expression", None)
        if not callable(configure):
            return
        binding = self._provider_router.snapshot()
        from .proactive.mood_expression import MOOD_EXPRESSION_PROMPT_VERSION, provider_available
        configure(
            role_package=self.role_package, model=binding.model,
            prompt_version=(worker.config.prompt_version if worker is not None
                            else MOOD_EXPRESSION_PROMPT_VERSION),
            provider_id=binding.provider_id,
            provider_configured=provider_available(binding.provider, binding.model),
            role_prompt=self.config.role_prompt,
            # A read-only host may inspect a lease created by another Core
            # instance. Keep it live through the largest supported timeout.
            timeout_seconds=worker.config.timeout_seconds if worker is not None else 30.0,
        )

    def complete_with_active_provider(self, request: TextGenerationRequest) -> tuple[str, TextProviderBinding]:
        binding = self._provider_router.snapshot()
        return self._provider_router.complete_with(binding, request), binding

    @property
    def running(self) -> bool:
        return self._started and self._stop_event is not None and not self._stop_event.is_set()

    def role_switch_capability(self) -> dict:
        from .role_lifecycle import switch_capability
        return switch_capability(self)

    async def switch_role(self, role_id, package_path, *, job_id, commit, rollback=None, progress=None):
        from .role_lifecycle import switch_role
        return await switch_role(self, role_id, package_path, job_id=job_id, commit=commit,
                                 rollback=rollback, progress=progress)

    def recover_role_switch(self, job_id: str) -> dict[str, Any] | None:
        from .role_lifecycle import recover_journal
        return recover_journal(self, job_id)

    def _close_database_connections(self) -> None:
        self.runtime.history.close()
        self.runtime.store.close()

    def _open_database_connections(self) -> None:
        self.runtime.store.open()
        self.runtime.history.open()

    async def reload(self) -> None:
        """Restart service tasks and reopen Core database connections."""
        async with self._lifecycle_lock:
            was_running = self._started
            try:
                if was_running:
                    await self.stop()
                self._close_database_connections()
                self._open_database_connections()
                self.runtime.invalidate_database_caches()
                if was_running:
                    await self.start()
            except BaseException as reload_error:
                if self._started:
                    await self.stop()
                try:
                    self._close_database_connections()
                    self._open_database_connections()
                    self.runtime.invalidate_database_caches()
                    if was_running:
                        await self.start()
                except BaseException as recovery_error:
                    raise RuntimeError("service_reload_and_recovery_failed") from recovery_error
                if isinstance(reload_error, asyncio.CancelledError):
                    raise reload_error
                raise RuntimeError("service_reload_failed") from reload_error

    async def restore_database_backup(self, backup_path: str | Path) -> dict[str, str]:
        """Restore a verified SQLite snapshot while all Core database users are stopped.

        Keep an independent rollback snapshot, drain the service, close both
        SQLite connections (memory and conversation history share one file),
        restore the database, reopen both stores, and restart the service.
        """
        from pathlib import Path
        import sqlite3
        from datetime import datetime, timezone
        from uuid import uuid4

        source = Path(backup_path).expanduser().resolve()
        database = Path(self.runtime.store.path).expanduser().resolve()
        if source == database or not source.is_file():
            raise ValueError("invalid_restore_snapshot_path")
        with self.runtime.store.transaction() as connection:
            active_schema = {
                (row[0], row[1], row[2])
                for row in connection.execute(
                    """
                    SELECT type, name, sql
                    FROM sqlite_master
                    WHERE type IN ('table', 'index', 'trigger', 'view')
                      AND name NOT LIKE 'sqlite_%'
                    ORDER BY type, name
                    """
                ).fetchall()
            }

        def verify(path: Path, expected_schema: set[tuple[str, str, str | None]]) -> bool:
            try:
                connection = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)
                try:
                    integrity = connection.execute("PRAGMA integrity_check").fetchone()
                    schema = {
                        (row[0], row[1], row[2])
                        for row in connection.execute(
                            """
                            SELECT type, name, sql
                            FROM sqlite_master
                            WHERE type IN ('table', 'index', 'trigger', 'view')
                              AND name NOT LIKE 'sqlite_%'
                            ORDER BY type, name
                            """
                        ).fetchall()
                    }
                    foreign_keys = connection.execute("PRAGMA foreign_key_check").fetchone()
                finally:
                    connection.close()
                return bool(integrity and integrity[0] == "ok" and schema == expected_schema and foreign_keys is None)
            except sqlite3.Error:
                return False

        if not await asyncio.to_thread(verify, source, active_schema):
            raise ValueError("invalid_restore_snapshot")

        async with self._lifecycle_lock:
            was_running = self._started
            backup_id = datetime.now(timezone.utc).strftime("stella-%Y%m%d-%H%M%S-") + uuid4().hex[:8]
            rollback_path = database.parent / "backups" / f"{backup_id}.sqlite3"
            staged_path = rollback_path.with_name(f".{backup_id}.restore.sqlite3")
            if was_running:
                await self.stop()
            try:
                await asyncio.to_thread(self.runtime.store.backup, rollback_path)
                if not await asyncio.to_thread(verify, rollback_path, active_schema):
                    raise RuntimeError("rollback_snapshot_integrity_failed")

                def stage_source() -> None:
                    source_connection = sqlite3.connect(f"file:{source.as_posix()}?mode=ro", uri=True)
                    staged_connection = sqlite3.connect(str(staged_path))
                    try:
                        source_connection.backup(staged_connection)
                    finally:
                        staged_connection.close()
                        source_connection.close()

                await asyncio.to_thread(stage_source)
                if not await asyncio.to_thread(verify, staged_path, active_schema):
                    raise ValueError("invalid_restore_snapshot")
            except BaseException:
                staged_path.unlink(missing_ok=True)
                rollback_path.unlink(missing_ok=True)
                if was_running and not self._started:
                    await self.start()
                raise
            try:
                self._close_database_connections()
                self.runtime.store.open()
                self.runtime.store.restore(staged_path)
                self.runtime.history.open()
                self.runtime.invalidate_database_caches()
                if was_running:
                    await self.start()
            except BaseException as restore_error:
                if self._started:
                    await self.stop()
                try:
                    self._close_database_connections()
                    self.runtime.store.open()
                    self.runtime.store.restore(rollback_path)
                    self.runtime.history.open()
                    self.runtime.invalidate_database_caches()
                    if was_running:
                        await self.start()
                except BaseException as rollback_error:
                    raise RuntimeError("database_restore_and_rollback_failed") from rollback_error
                if isinstance(restore_error, asyncio.CancelledError):
                    raise restore_error
                raise RuntimeError("database_restore_failed_rolled_back") from restore_error
            finally:
                staged_path.unlink(missing_ok=True)
            return {"rollback_backup_id": backup_id}

    def status(self) -> dict[str, object]:
        capabilities = self._capabilities()
        return {
            "running": self.running,
            "inbound_listener_running": any(not task.done() and task.get_name() == self._listener_task_name for task in self._tasks),
            "inbound_worker_running": any(not task.done() and task.get_name() == "stella-inbound-worker" for task in self._tasks),
            "proactive_poller_running": self.poller.running,
            "consolidation_worker_running": bool(self._consolidation_worker and self._consolidation_worker.running),
            "embedding_index_worker_running": bool(self._embedding_index_worker and self._embedding_index_worker.running),
            "retention_worker_running": bool(self._retention_worker and self._retention_worker.running),
            "promotion_worker_running": bool(self._promotion_worker and self._promotion_worker.running),
            "mood_expression_worker_running": bool(self._mood_expression_worker and self._mood_expression_worker.running),
            "proactive_target_count": len(self._proactive_targets),
            "received_count": self._received_count,
            "replied_count": self._replied_count,
            "failed_count": self._failed_count,
            "memory_queue_depth": self.runtime.store.extraction_job_count(kind="memory", status="pending") + self.runtime.store.extraction_job_count(kind="memory", status="running"),
            "belief_queue_depth": self.runtime.store.extraction_job_count(kind="belief", status="pending") + self.runtime.store.extraction_job_count(kind="belief", status="running"),
            "inbound_queue_depth": self._queue.qsize() if self._queue is not None else 0,
            "turn_pending_messages": sum(len(state.entries) for state in self._turn_buffer.conversations.values()),
            "conversation_workers": sum(not task.done() for task in self._conversation_tasks.values()),
            "media_prepare_tasks": len(self._prepare_tasks),
            "resources": process_resource_snapshot(),
            "capabilities": report_capabilities(capabilities),
        }

    def _capabilities(self) -> dict[str, dict[str, CapabilityStatus]]:
        listener_status = (
            component_capabilities(self.listener, names=("receive", "reconnect", "stop"))
            if self.listener is not None
            else {name: CapabilityStatus(name, "disabled", "listener_not_configured") for name in ("receive", "reconnect", "stop")}
        )
        mood_worker = self._mood_expression_worker
        if not self.config.mood_expression_enabled:
            mood_expression_status = CapabilityStatus("mood_expression", "disabled", "mood_expression_disabled")
        elif mood_worker is not None and (getattr(mood_worker, "provider", self.provider) is None
                                         or not getattr(mood_worker, "available", True)):
            mood_expression_status = CapabilityStatus(
                "mood_expression", "unavailable", "provider_not_configured",
                {"running": bool(mood_worker.running)},
            )
        elif mood_worker is not None and mood_worker.running:
            mood_expression_status = CapabilityStatus("mood_expression", "ready", details={"running": True})
        else:
            mood_expression_status = CapabilityStatus("mood_expression", "unavailable", "worker_not_running")
        workers = {
            "memory_extraction": CapabilityStatus("memory_extraction", "ready" if self._memory_extractor else "disabled", "" if self._memory_extractor else "memory_extraction_disabled", {"running": any(task.get_name() == "stella-memory-worker" and not task.done() for task in self._tasks)}),
            "belief_extraction": CapabilityStatus("belief_extraction", "ready" if self._belief_extractor else "disabled", "" if self._belief_extractor else "belief_extraction_disabled", {"running": any(task.get_name() == "stella-belief-worker" and not task.done() for task in self._tasks)}),
            "consolidation": CapabilityStatus("consolidation", "ready" if self._consolidation_worker and self._consolidation_worker.running else ("disabled" if self._consolidation_worker is None else "unavailable"), "" if self._consolidation_worker and self._consolidation_worker.running else ("consolidation_disabled" if self._consolidation_worker is None else "worker_not_running")),
            "embedding_index": CapabilityStatus("embedding_index", "ready" if self._embedding_index_worker and self._embedding_index_worker.running else ("disabled" if self._embedding_index_worker is None else "unavailable"), "" if self._embedding_index_worker and self._embedding_index_worker.running else ("embedding_index_disabled" if self._embedding_index_worker is None else "worker_not_running")),
            "memory_retention": CapabilityStatus("memory_retention", "ready" if self._retention_worker and self._retention_worker.running else ("disabled" if self._retention_worker is None else "unavailable"), "" if self._retention_worker and self._retention_worker.running else ("retention_disabled" if self._retention_worker is None else "worker_not_running")),
            "memory_promotion": CapabilityStatus("memory_promotion", "ready" if self._promotion_worker and self._promotion_worker.running else ("disabled" if self._promotion_worker is None else "unavailable"), "" if self._promotion_worker and self._promotion_worker.running else ("promotion_disabled" if self._promotion_worker is None else "worker_not_running")),
            "mood_expression": mood_expression_status,
        }
        if self.role_package is None:
            role = CapabilityStatus("role_package", "unavailable", "role_package_missing",
                                    {"role_id": getattr(self.runtime.config, "role_id", "")})
        else:
            role = CapabilityStatus("role_package", "ready", details={
                "role_id": self.role_package.role_id, "version": self.role_package.version,
            })
        primary_mapping = CapabilityStatus("primary_user_mapping", "ready" if self.config.primary_user_ids else "unavailable", "" if self.config.primary_user_ids else "STELLA_PRIMARY_USER_IDS_not_configured", {"configured_count": len(self.config.primary_user_ids)})
        return {
            "text_provider": component_capabilities(self.provider, names=("text_generation",)),
            "embedding_provider": self.runtime.capability_status(),
            "channel": component_capabilities(self.channel, names=("normalize", "send_text", "send_sticker", "media_understanding")),
            "listener": listener_status,
            "workers": workers,
            "persona": {"role_package": role, "primary_user_mapping": primary_mapping},
            "proactive": {"poller": CapabilityStatus("poller", "ready" if self.poller.running else "unavailable", "" if self.poller.running else "poller_not_running", {"targets": len(self._proactive_targets), "enabled": self.poller.config.enabled})},
        }

    def set_sticker_drawer(self, draw_sticker, guidance=None) -> None:
        """Desktop D22: let the companion draw her own pictures, in replies and proactive
        messages. ``draw_sticker(prompt, emotion, scene, deadline)`` returns a
        ``StickerAsset`` or None; ``guidance()`` returns the persona instruction, or ""
        while drawing is unavailable (then the model is not told about it)."""
        self._draw_guidance = guidance
        self._dispatcher.draw_sticker = draw_sticker
        poller = getattr(self, "poller", None)
        if poller is not None:
            poller.dispatcher.draw_sticker = draw_sticker
            generator = getattr(poller, "generator", None)
            if generator is not None:
                generator.draw_guidance = guidance

    def set_surfing_settings(self, provider) -> None:
        """Desktop K49: ``provider(role_id)`` returns the role's surfing settings (D27 §5);
        without one, or when it says ``enabled: false``, no thought is written or shared."""
        self.surfing.settings_provider = provider

    def _schedule_thoughts(self, inputs) -> None:
        """D27 §3: after the reply went out, write thoughts about the links she read, in the background."""
        task = asyncio.get_running_loop().create_task(self._think_about_links(tuple(inputs)))
        self._thought_tasks.add(task)
        task.add_done_callback(self._thought_tasks.discard)

    async def _think_about_links(self, inputs) -> None:
        # K50b: read_links asks the host's settings provider (a database read); never on the loop.
        try:
            links = await _run_blocking(self.surfing.read_links, inputs)
        except Exception as exc:
            self.logger.warning("surfing_read_links_failed error_type=%s", type(exc).__name__,
                                extra={"error_type": type(exc).__name__})
            return
        if links:
            await self._write_thoughts(links)

    async def _write_thoughts(self, links) -> None:
        persona = ""
        try:
            persona = effective_role_prompt(self.role_package, self.config.role_prompt) if (
                self.role_package is not None or self.config.role_prompt) else ""
        except Exception:
            persona = ""
        for _attempt in range(MAX_COOLDOWN_RETRIES + 1):
            binding = self._provider_router.snapshot()
            try:
                await _run_blocking(self.surfing.write_thoughts, links,
                                    complete=lambda request: self._provider_router.complete_with(binding, request),
                                    model=binding.model, persona=persona)
                return
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                if not is_rate_limited(exc):
                    self.logger.warning("thought_generation_failed error_type=%s", type(exc).__name__,
                                        extra={"role_id": self.runtime.config.role_id, "error_type": type(exc).__name__})
                    self.runtime.record_diagnostic("thought_generation_failed", self.runtime.config.role_id,
                                                   {"role_id": self.runtime.config.role_id,
                                                    "error_type": type(exc).__name__})
                    return
            # §3: the shared 429 cooldown is not a failure; wait for it to pass and try again.
            await asyncio.sleep(max(SHARED_COOLDOWN.remaining(), COOLDOWN_RETRY_SECONDS))
        self.logger.warning("thought_generation_failed reason=cooldown",
                            extra={"role_id": self.runtime.config.role_id, "reason": "cooldown"})
        self.runtime.record_diagnostic("thought_generation_failed", self.runtime.config.role_id,
                                       {"role_id": self.runtime.config.role_id, "reason": "cooldown"})

    def set_bilibili_browser(self, browser) -> None:
        """Desktop K50 (D27 §6): ``browser(role_id, interests)`` watches one Bilibili video for her
        and returns ``{"url", "title", "excerpt"}`` (D28 K59: optionally ``attempts`` — a tuple of
        ``stella.surfing.thoughts.Attempt``, best first —, ``context`` and ``report``) or ``None`` (nothing due, budget used up, paused,
        daily limit reached). Blocking; the host owns the request budget, the read-only client and
        the daily limit. Called only while surfing and the Bilibili source are on and she is idle."""
        self._bilibili_browser = browser

    def bilibili_idle(self, now: datetime) -> bool:
        """D27 §6.1: she browses only in an N9 free slot (no activity now) outside quiet hours."""
        scheduler = getattr(self.poller, "scheduler", None)
        quiet = getattr(scheduler, "quiet_until", None)
        if callable(quiet) and quiet(now) is not None:
            return False
        world = getattr(self.runtime, "world", None)
        if world is None:
            return False
        return world.state_at(now).current_entry is None

    def interest_tags(self) -> list[str]:
        """D27 §6.1: the role's own tags (activities and places in her world), no model call."""
        world = getattr(self.runtime, "world", None)
        if world is None:
            return []
        rows = [*(world.activities.get("activities", ()) if isinstance(world.activities, dict) else ()),
                *(world.data.get("places", ()) if isinstance(world.data, dict) else ())]
        seen: dict[str, None] = {}
        for row in rows:
            for tag in (row.get("tags") or ()) if isinstance(row, dict) else ():
                if isinstance(tag, str) and tag.strip():
                    seen.setdefault(tag.strip().casefold(), None)
        return list(seen)

    async def browse_bilibili_once(self, *, now: datetime | None = None) -> bool:
        """One D27 §6.1 round for this role. Returns whether a thought was written."""
        browser = self._bilibili_browser
        if browser is None:
            return False
        # K50b: the settings provider reads the host's database and the idle check and tags read
        # her world; all of it runs off the event loop.
        settings = await _run_blocking(self.surfing.settings)
        moment = now or datetime.now(timezone.utc)
        if not (settings.enabled and settings.bilibili) or not await _run_blocking(self.bilibili_idle, moment):
            return False
        role_id = self.runtime.config.role_id
        interests = await _run_blocking(self.interest_tags)
        found = await _run_blocking(browser, role_id, interests)
        if not found:
            return False
        from stella.surfing.companion import ReadLink
        from stella.surfing.urls import clean_url
        cleaned = clean_url(str(found.get("url") or ""))
        if cleaned is None:
            return False
        # D28 §4 (K59): the host may hand over what she gets to see (video, storyboard, text),
        # best first; the thought call tries them in that order.
        report = found.get("report")
        link = ReadLink(cleaned.url, cleaned.host, str(found.get("title") or "")[:200],
                        str(found.get("excerpt") or "")[:600], "", source="bilibili",
                        attempts=tuple(found.get("attempts") or ()), context=str(found.get("context") or ""),
                        report=report if callable(report) else None)
        await self._write_thoughts([link])
        return True

    async def _bilibili_loop(self) -> None:
        while True:
            await asyncio.sleep(BILIBILI_BROWSE_INTERVAL_SECONDS)
            try:
                await self.browse_bilibili_once()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.logger.warning("surfing_browse_failed error_type=%s", type(exc).__name__,
                                    extra={"role_id": self.runtime.config.role_id, "error_type": type(exc).__name__})

    def set_wechat_video_watch(self, preview, watch):
        self._wechat_video = WechatVideo(preview, watch)

    def set_link_reader(self, reader) -> None:
        """Desktop K48: ``reader(url)`` opens a link the role received and returns
        ``{"status": "ok", "title", "text"}`` or ``{"status": <failure code>}``. It must keep
        its own time limit (``LINK_READ_TIMEOUT_SECONDS``) and never reach private addresses;
        without a reader links stay unread and she only sees the card."""
        self._link_reader = reader

    async def _read_links(self, inbound: NormalizedInbound) -> NormalizedInbound:
        """Desktop K48: open the link of a message she will answer, before the reply is written."""
        reader = getattr(self, "_link_reader", None)
        indexes = links_to_read(inbound)
        if reader is None or not indexes:
            return inbound
        if inbound.conversation_kind == "group" and not self._group_reply_allowed(inbound, (inbound,)):
            return inbound  # only links from people she replies to
        video_ticket_key = (*conversation_key(inbound), inbound.message_id)
        for index in indexes:
            url = str(inbound.attachments[index].metadata.get("link_url") or "")
            try:
                result = None
                video = getattr(self, "_wechat_video", None)
                deadline = time.monotonic() + LINK_READ_TIMEOUT_SECONDS
                if video and video_ticket_key not in self._video_tickets:
                    state = self._turn_buffer.conversations.get(conversation_key(inbound))
                    arrived = next((e.arrived for e in state.entries if e.message.message_id == inbound.message_id),
                                   time.monotonic()) if state else time.monotonic()
                    deadline = min(deadline, arrived + LINK_READ_TIMEOUT_SECONDS)
                    result = await asyncio.wait_for(asyncio.to_thread(
                        video.preview, url, self.runtime.config.role_id, inbound.conversation_kind == "group", deadline),
                        max(0, deadline - time.monotonic()))
                    if result:
                        if result.get("skip"):
                            self.logger.info("video_watch_skipped", extra={"reason": result["skip"]})
                        elif result.get("bvid"):
                            meta = inbound.attachments[index].metadata
                            self._video_tickets[video_ticket_key] = {
                                **result, "started": arrived, "title": result.get("title") or meta.get("link_title", ""),
                                "description": result.get("text") or meta.get("link_description", "")}
                        if result.get("legacy"):
                            result = None
                if result is None:
                    result = await asyncio.wait_for(asyncio.to_thread(reader, url),
                        timeout=max(0, deadline - time.monotonic()) if video else LINK_READ_TIMEOUT_SECONDS + 1)
            except (asyncio.TimeoutError, TimeoutError):
                result = {"status": "timeout"}
            except Exception as exc:  # the reader logs its own codes; this one never blocks the reply
                self.logger.warning("stella_link_read_failed error_type=%s", type(exc).__name__,
                                    extra={"error_type": type(exc).__name__})
                result = {"status": "http_error"}
            inbound = with_link_result(inbound, index, result)
        return inbound

    def reload_sticker_catalog(self) -> int:
        """N11: re-read the configured sticker manifest and swap it in everywhere the
        catalog is used (reply prompt, reply outbound resolver, proactive generator and
        resolver). Returns the number of assets. Safe while running: each swap is one
        attribute assignment, and a turn already in flight keeps the catalog it read."""
        catalog = self.runtime.load_sticker_catalog()
        self._sticker_catalog = catalog
        resolvers = [getattr(self._dispatcher, "sticker_resolver", None)]
        poller = getattr(self, "poller", None)
        if poller is not None:
            resolvers.append(getattr(poller, "sticker_resolver", None))
            generator = getattr(poller, "generator", None)
            if generator is not None and hasattr(generator, "sticker_catalog"):
                generator.sticker_catalog = catalog
        for resolver in dict.fromkeys(item for item in resolvers if item is not None):
            resolver.catalog = catalog
            cache = getattr(resolver, "_cache", None)
            if isinstance(cache, dict):
                cache.clear()
        return len(catalog.assets())

    async def start(self) -> None:
        if self._started:
            return
        if self.listener is not None and not callable(getattr(self.channel, "normalize_sync_event", None)):
            raise TypeError("channel must implement normalize_sync_event when a listener is configured")
        recovered = await _run_blocking(
            self.runtime.store.recover_unqueued_extraction_jobs,
            role_id=self.runtime.config.role_id,
            memory_enabled=self._memory_extractor is not None,
            belief_enabled=self._belief_extractor is not None,
        )
        if any(recovered.values()):
            self.logger.warning("stella_extraction_jobs_recovered", extra=recovered)
        # Desktop K41: background model requests leave one by one after a start, not together.
        SHARED_COOLDOWN.mark_started()
        self._stop_event = asyncio.Event()
        self._queue = asyncio.Queue(maxsize=self.config.queue_size)
        self._worker_stop_event = asyncio.Event()
        self._flushing = False
        self._accepting = not getattr(self, "_role_activation_paused", False)
        if self._accepting:
            await self.poller.start(self._snapshot_provider)
        if self._consolidation_worker is not None:
            await self._consolidation_worker.start()
        if self._narrative_backfill_worker is not None:
            await self._narrative_backfill_worker.start()
        if self._embedding_index_worker is not None:
            await self._embedding_index_worker.start()
        if self._retention_worker is not None:
            await self._retention_worker.start()
        if self._promotion_worker is not None:
            await self._promotion_worker.start()
        if self._mood_expression_worker is not None:
            await self._mood_expression_worker.start()
        self._tasks = [asyncio.create_task(self._inbound_worker(), name="stella-inbound-worker")]
        if self._memory_extractor is not None:
            self._tasks.append(asyncio.create_task(self._memory_worker(), name="stella-memory-worker"))
        if self._belief_extractor is not None:
            self._tasks.append(asyncio.create_task(self._belief_worker(), name="stella-belief-worker"))
        if self.listener is not None:
            self._tasks.append(
                asyncio.create_task(
                    self.listener.run_forever(self._on_provider_event, stop_event=self._stop_event),
                    name=self._listener_task_name,
                )
            )
        if self._bilibili_browser is not None:
            task = asyncio.create_task(self._bilibili_loop(), name="stella-bilibili-browse")
            self._thought_tasks.add(task)
            task.add_done_callback(self._thought_tasks.discard)
        self._started = True
        wait_until_ready = getattr(self.listener, "wait_until_ready", None)
        if callable(wait_until_ready):
            await wait_until_ready()
        staged_keys = set()
        if not getattr(self, "_role_activation_paused", False):
            staged_keys = await self._recover_role_staging()
        # Database reads and diagnostic writes run off the event loop so an
        # embedding host (desktop API) never blocks requests on the store lock.
        recovered_inbound = () if getattr(self, "_role_activation_paused", False) else await _run_blocking(
            lambda: tuple(self.runtime.history.recover_inbound(role_id=self.runtime.config.role_id)))
        for inbound in recovered_inbound:
            from .turns import conversation_key
            if (*conversation_key(inbound), inbound.message_id) in staged_keys:
                continue
            self._turn_buffer.observe(inbound, asyncio.get_running_loop().time())
            await self._queue.put(inbound)
        resources = process_resource_snapshot()
        self.logger.info(
            "stella_service_started listener_enabled=%s proactive_targets=%d pid=%s rss_bytes=%s cpu_time_seconds=%s",
            self.listener is not None,
            len(self._proactive_targets),
            resources["pid"],
            resources["rss_bytes"],
            resources["cpu_time_seconds"],
            extra={"listener_enabled": self.listener is not None, "proactive_targets": len(self._proactive_targets), "resources": resources},
        )
        capabilities = report_capabilities(self._capabilities())
        self.logger.info("stella_capability_status", extra={"overall": capabilities["overall"], "groups": capabilities["groups"]})
        not_ready = []
        for group, entries in capabilities["groups"].items():
            for name, status in entries.items():
                if status["state"] in {"degraded", "unavailable"}:
                    self.logger.warning("stella_capability_not_ready", extra={"group": group, "capability": name, "state": status["state"], "reason": status["reason"]})
                    not_ready.append((f"{group}:{name}", {"state": status["state"], "reason": status["reason"]}))
        if not_ready:
            await _run_blocking(lambda: [self.runtime.record_diagnostic("capability_not_ready", subject, detail)
                                         for subject, detail in not_ready])
        if self.poller.config.enabled and not self._proactive_targets and not self.config.proactive_discover_existing:
            self.logger.warning("stella_proactive_no_targets", extra={"reason": "configure_STELLA_PROACTIVE_TARGET_WXIDS_or_enable_discovery"})

    async def run_forever(self) -> None:
        await self.start()
        assert self._stop_event is not None
        try:
            await self._stop_event.wait()
        finally:
            await self.stop()

    def narrative_backfill_running(self) -> int:
        """Desktop K44: how many micro-stories the backfill is generating right now."""
        return sum(int(getattr(worker, "backfill_running", 0) or 0)
                   for worker in (self._consolidation_worker, self._narrative_backfill_worker) if worker is not None)

    def narrative_backfill_running_ids(self) -> frozenset[str]:
        """Desktop K47: the episodes whose micro-story the backfill is writing right now."""
        return frozenset(value for worker in (self._consolidation_worker, self._narrative_backfill_worker)
                         if worker is not None and isinstance(value := getattr(worker, "backfill_running_id", None), str))

    async def stop(self) -> None:
        if (
            not self._started
            and not self._tasks
            and not self.poller.running
            and not (self._consolidation_worker and self._consolidation_worker.running)
            and not (self._embedding_index_worker and self._embedding_index_worker.running)
            and not (self._retention_worker and self._retention_worker.running)
            and not (self._promotion_worker and self._promotion_worker.running)
            and not (self._mood_expression_worker and self._mood_expression_worker.running)
        ):
            return
        if self._stop_event is not None:
            self._stop_event.set()
        self._accepting = False
        if self._wechat_video:
            await self._wechat_video.close()
            self._video_tickets.clear()
        pending_document_tasks, self._pending_document_fallbacks = self._pending_document_fallbacks, {}
        self._pending_document_recovery_signatures = {}
        self._document_fallback_message_fingerprints = {}
        self._suppressed_document_fallbacks = set()
        self._recent_document_fallback_recoveries = {}
        for task in pending_document_tasks.values():
            if not task.done():
                task.cancel()
        if pending_document_tasks:
            await asyncio.gather(*pending_document_tasks.values(), return_exceptions=True)
        if self.listener is not None:
            stop = getattr(self.listener, "stop", None)
            if callable(stop):
                result = stop()
                if asyncio.iscoroutine(result):
                    await result
        await self.poller.stop()
        # K49: a thought still being written is dropped; the link is written again next time it comes.
        for task in tuple(self._thought_tasks):
            task.cancel()
        if self._thought_tasks:
            await asyncio.gather(*tuple(self._thought_tasks), return_exceptions=True)
        if self._prepare_tasks:
            await asyncio.gather(*tuple(self._prepare_tasks), return_exceptions=True)
        late_document_tasks, self._pending_document_fallbacks = self._pending_document_fallbacks, {}
        for task in late_document_tasks.values():
            task.cancel()
        if late_document_tasks:
            await asyncio.gather(*late_document_tasks.values(), return_exceptions=True)
        for state in self._turn_buffer.conversations.values():
            for entry in state.entries:
                if not entry.ready and self._queue is not None:
                    await self._queue.put(entry.message)
        self._flushing = True
        for state in self._turn_buffer.conversations.values():
            state.deadline = 0
            state.changed.set()
        if self._queue is not None:
            try:
                await asyncio.wait_for(self._queue.join(), timeout=30.0)
            except asyncio.TimeoutError:
                self.logger.warning("stella_inbound_drain_timeout")
        if self._conversation_tasks:
            await asyncio.gather(*tuple(self._conversation_tasks.values()), return_exceptions=True)
        if self._worker_stop_event is not None:
            self._worker_stop_event.set()
        extraction_tasks = [task for task in self._tasks if task.get_name() in {"stella-memory-worker", "stella-belief-worker"}]
        if extraction_tasks:
            await asyncio.gather(*extraction_tasks, return_exceptions=True)
        if self._consolidation_worker is not None:
            await self._consolidation_worker.stop()
        if self._narrative_backfill_worker is not None:
            await self._narrative_backfill_worker.stop()
        if self._embedding_index_worker is not None:
            await self._embedding_index_worker.stop()
        if self._promotion_worker is not None:
            await self._promotion_worker.stop()
        if self._retention_worker is not None:
            await self._retention_worker.stop()
        if self._mood_expression_worker is not None:
            await self._mood_expression_worker.stop()
        tasks, self._tasks = self._tasks, []
        for task in tasks:
            if task is asyncio.current_task():
                continue
            if not task.done():
                task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._queue = None
        self._worker_stop_event = None
        self._started = False
        resources = process_resource_snapshot()
        self.logger.info(
            "stella_service_stopped pid=%s rss_bytes=%s cpu_time_seconds=%s",
            resources["pid"],
            resources["rss_bytes"],
            resources["cpu_time_seconds"],
            extra={"resources": resources},
        )

    async def _recover_role_staging(self) -> set[tuple]:
        from .role_lifecycle import replay_staged
        return await replay_staged(self)

    async def _on_provider_event(self, payload: dict[str, object]) -> None:
        staging = getattr(self, "_role_staging_history", None)
        if staging is not None:
            from .role_lifecycle import STAGING_ROLE
            for inbound in self._normalize_sync_event(payload):
                staging.stage_inbound(inbound, role_id=STAGING_ROLE)
            return
        if not getattr(self, "_started", False):
            await self._prepare_provider_event(payload)
            return
        if not self._accepting:
            return
        messages = self._normalize_sync_event(payload)
        allowed = self.config.inbound_allowed_conversation_ids
        if allowed is not None:
            messages = tuple(item for item in messages
                             if str(item.metadata.get("conversation_id") or item.entity_id) in allowed)
        accepted = []
        for inbound in messages:
            if self.runtime.history.stage_inbound(inbound):
                self._observed_inbounds[(*conversation_key(inbound), inbound.message_id)] = inbound
                self._turn_buffer.observe(inbound, asyncio.get_running_loop().time())
                target = ProactiveTarget(inbound.scope_id, inbound.entity_id,
                    str(inbound.metadata.get("conversation_id") or inbound.scope_id), inbound.conversation_kind)
                self.poller.record_inbound(target, received_at=_parse_timestamp(inbound.received_at))
                accepted.append(inbound)
                self.runtime.record_diagnostic("inbound_turn_observed", inbound.message_id,
                    {"scope_id": inbound.scope_id, "conversation_id": conversation_key(inbound)[1], "sender_id": inbound.sender_id,
                     "content_kinds": list(inbound.content_kinds)})
                self._emit("inbound_message", {
                    "scope_id": inbound.scope_id, "entity_id": inbound.entity_id,
                    "conversation_id": conversation_key(inbound)[1], "message_id": inbound.message_id,
                    "conversation_kind": inbound.conversation_kind, "sender_id": inbound.sender_id,
                    "text": inbound.text, "received_at": inbound.received_at,
                })
        if not accepted:
            return
        pending_count = sum(len(state.entries) for state in self._turn_buffer.conversations.values())
        if len(self._prepare_tasks) >= self.config.queue_size or pending_count > self.config.queue_size or len(self._observed_inbounds) > self.config.queue_size:
            self.runtime.record_diagnostic("inbound_queue_overflow", accepted[0].message_id, {"source": "media_prepare"})
            for inbound in accepted:
                self._turn_buffer.discard(inbound)
                self._observed_inbounds.pop((*conversation_key(inbound), inbound.message_id), None)
            self.runtime.history.fail_inbound(accepted)
            raise RuntimeError("inbound_preparation_capacity_exceeded")
        task = asyncio.create_task(self._prepare_observed(payload, tuple(accepted)), name="stella-inbound-prepare")
        self._prepare_tasks.add(task)
        task.add_done_callback(self._prepare_tasks.discard)

    async def _prepare_observed(self, payload, accepted) -> None:
        try:
            async with self._media_slots:
                await self._prepare_provider_event(payload, accepted_keys={(*conversation_key(item), item.message_id) for item in accepted})
        except Exception as exc:
            self.logger.warning("stella_inbound_preparation_failed error_type=%s", type(exc).__name__)
            for inbound in accepted:
                self.runtime.record_diagnostic("inbound_preparation_failed", inbound.message_id, {"error_type": type(exc).__name__})
                if self._queue is not None:
                    try:
                        self._queue.put_nowait(inbound)
                    except asyncio.QueueFull:
                        self._turn_buffer.discard(inbound)

    def _discard_observed(self, inbound) -> None:
        self._turn_buffer.discard(inbound)
        self.runtime.history.finish_inbound((inbound,))
        self._observed_inbounds.pop((*conversation_key(inbound), inbound.message_id), None)

    def _normalize_sync_event(self, payload, emoji_refs: dict | None = None) -> tuple[NormalizedInbound, ...]:
        """Channel normalization plus D17: raw media XML never becomes user text.

        With ``emoji_refs``, a sticker's CDN reference is kept in memory only (K22a): its
        aeskey never reaches history, staging, audits or logs."""
        result = []
        for item in self.channel.normalize_sync_event(payload, scope_prefix=self.config.scope_prefix):
            if emoji_refs is not None and media_xml_kind(item.text) is MediaKind.STICKER:
                # K40: a sticker without a usable reference is still hydrated, to record why.
                emoji_refs[item.message_id] = parse_emoji_xml(item.text)
            # Desktop D24: private and group messages share the one person scope.
            # Desktop K48: link and chat-record cards become one sentence, like D17 media.
            result.append(unify_scope(mark_links(mark_media_status(item))))
        return tuple(result)

    async def _hydrate_wechat_emoji(self, inbound: NormalizedInbound, ref) -> NormalizedInbound:
        """K22a: one sticker picture for the model, or the D17 sentence with a reason."""
        index = next((position for position, item in enumerate(inbound.attachments)
                      if item.kind is MediaKind.STICKER and not item.url), None)
        if index is None:
            return inbound
        if not self.config.wechat_emoji_fetch_enabled:
            log_emoji_miss(getattr(ref, "md5", "")[:8], "disabled")
            return inbound
        attachment = inbound.attachments[index]
        if ref is None:
            reason = "cdn_missing"
            log_emoji_miss("", reason)
            metadata = {**attachment.metadata, "media_preparation_error": reason, "media_status_reason": reason}
            failed = replace(attachment, metadata=metadata)
            return mark_media_status(replace(inbound, attachments=(
                *inbound.attachments[:index], failed, *inbound.attachments[index + 1:])))
        fetcher = getattr(self, "_emoji_fetcher", None)
        if fetcher is None:
            fetcher = self._emoji_fetcher = EmojiFetcher(Path(self.runtime.data_dir) / "media_cache" / "stickers")
        started = time.monotonic()
        try:
            picture = await asyncio.wait_for(asyncio.to_thread(fetcher.fetch, ref), timeout=FETCH_TIMEOUT_SECONDS + 1)
        except EmojiFetchError as error:
            reason = error.reason  # the fetcher already logged it
        except Exception as error:
            # K40: the outer time limit or anything unexpected is logged here, never silently.
            reason = "timeout" if isinstance(error, (asyncio.TimeoutError, TimeoutError)) else "http_error"
            log_emoji_miss(ref.md5[:8], reason, int((time.monotonic() - started) * 1000),
                           declared_bytes=getattr(ref, "length", 0))
        else:
            urls = picture.data_urls()
            metadata = {key: value for key, value in attachment.metadata.items()
                        if key not in {"media_preparation_error", "media_status_reason"}}
            metadata.update(media_available=True, animated=picture.animated, llm_frame_urls=list(urls[1:]),
                            grid_frames=picture.frame_count if picture.animated else 1)
            updated = replace(attachment, url=urls[0], mime_type=picture.mime_type, metadata=metadata)
            return mark_media_status(replace(inbound, attachments=(
                *inbound.attachments[:index], updated, *inbound.attachments[index + 1:])))
        metadata = {**attachment.metadata, "media_preparation_error": reason, "media_status_reason": reason}
        failed = replace(attachment, metadata=metadata)
        return mark_media_status(replace(inbound, attachments=(
            *inbound.attachments[:index], failed, *inbound.attachments[index + 1:])))

    async def _prepare_provider_event(self, payload: dict[str, object], *, accepted_keys=None) -> None:
        if self._queue is None:
            return
        emoji_refs: dict = {}
        for inbound in self._normalize_sync_event(payload, emoji_refs):
            if accepted_keys is not None and (*conversation_key(inbound), inbound.message_id) not in accepted_keys:
                continue
            hydrate = getattr(self.channel, "hydrate_for_llm", None)
            document_errors: list[str] = []
            if callable(hydrate) and inbound.attachments:
                try:
                    inbound = mark_media_status(await asyncio.wait_for(asyncio.to_thread(hydrate, inbound),
                        timeout=self.config.media_prepare_timeout_seconds))
                    for attachment in inbound.attachments:
                        extraction_error = attachment.metadata.get("document_extraction_error")
                        if extraction_error:
                            document_errors.append(str(extraction_error))
                            document_filename = attachment.filename
                            self.logger.warning(
                                "stella_inbound_document_extraction_failed message_id=%s document_filename=%s reason=%s",
                                inbound.message_id,
                                document_filename or "unnamed",
                                str(extraction_error),
                                extra={"message_id": inbound.message_id, "document_filename": document_filename, "reason": str(extraction_error)},
                            )
                            self.runtime.record_diagnostic("inbound_document_extraction_failed", inbound.message_id, {"filename": document_filename, "reason": str(extraction_error)})
                        elif attachment.metadata.get("document_text"):
                            document_filename = attachment.filename
                            self.logger.info(
                                "stella_inbound_document_extracted message_id=%s document_filename=%s format=%s truncated=%s",
                                inbound.message_id,
                                document_filename or "unnamed",
                                attachment.metadata.get("document_format", ""),
                                bool(attachment.metadata.get("document_truncated")),
                                extra={"message_id": inbound.message_id, "document_filename": document_filename, "format": attachment.metadata.get("document_format", ""), "truncated": bool(attachment.metadata.get("document_truncated"))},
                            )
                            self.runtime.record_diagnostic("inbound_document_extracted", inbound.message_id, {"filename": document_filename, "format": attachment.metadata.get("document_format", ""), "truncated": bool(attachment.metadata.get("document_truncated"))})
                except Exception as exc:
                    detail = str(exc).strip()[:240]
                    document_errors.append(f"{type(exc).__name__}:{detail}")
                    inbound = mark_media_status(replace(inbound, attachments=tuple(replace(item, url="",
                        metadata={**item.metadata, "media_preparation_error": type(exc).__name__}) for item in inbound.attachments)))
                    self.logger.warning("stella_inbound_media_hydrate_failed", extra={"message_id": inbound.message_id, "error_type": type(exc).__name__, "error": detail})
                    self.runtime.record_diagnostic("inbound_media_hydrate_failed", inbound.message_id, {"error_type": type(exc).__name__, "error": detail})
            if inbound.message_id in emoji_refs:
                inbound = await self._hydrate_wechat_emoji(inbound, emoji_refs[inbound.message_id])
            inbound = await self._read_links(inbound)
            document_fingerprint = _document_fingerprint(inbound)
            if document_fingerprint:
                if document_errors:
                    now = time.monotonic()
                    self._prune_document_fingerprints(now)
                    recovery_signature = _document_recovery_signature(inbound)
                    pending_fingerprint = self._find_pending_document_fingerprint(recovery_signature)
                    if pending_fingerprint is not None:
                        self.logger.info(
                            "stella_inbound_document_duplicate_deferred message_id=%s fingerprint=%s pending_fingerprint=%s",
                            inbound.message_id,
                            document_fingerprint,
                            pending_fingerprint,
                        )
                        self.runtime.record_diagnostic(
                            "inbound_document_duplicate_deferred",
                            inbound.message_id,
                            {"fingerprint": document_fingerprint, "pending_fingerprint": pending_fingerprint},
                        )
                    else:
                        self._defer_document_fallback(inbound, document_fingerprint, document_errors)
                    if getattr(self, "_started", False) and pending_fingerprint is not None:
                        self._discard_observed(inbound)
                    continue
                now = time.monotonic()
                self._prune_document_fingerprints(now)
                recovery_signature = _document_recovery_signature(inbound)
                pending_fingerprint = document_fingerprint if document_fingerprint in self._pending_document_fallbacks else None
                if pending_fingerprint is None:
                    pending_fingerprint = self._find_pending_document_fingerprint(recovery_signature)
                if pending_fingerprint is None:
                    late_fingerprint = self._find_recent_document_fallback_recovery(recovery_signature, now)
                    if late_fingerprint is not None:
                        self.logger.warning(
                            "stella_inbound_document_late_recovery_suppressed message_id=%s fingerprint=%s recovered_fingerprint=%s",
                            inbound.message_id,
                            document_fingerprint,
                            late_fingerprint,
                        )
                        self.runtime.record_diagnostic(
                            "inbound_document_late_recovery_suppressed",
                            inbound.message_id,
                            {"fingerprint": document_fingerprint, "recovered_fingerprint": late_fingerprint},
                        )
                        if getattr(self, "_started", False):
                            self._discard_observed(inbound)
                        continue
                pending = self._pending_document_fallbacks.pop(pending_fingerprint, None) if pending_fingerprint else None
                if pending_fingerprint is not None:
                    if getattr(self, "_started", False):
                        for original in tuple(self._observed_inbounds.values()):
                            original_signature = _document_recovery_signature(original)
                            if (original.message_id != inbound.message_id and original_signature is not None
                                    and recovery_signature is not None
                                    and _recovery_signatures_compatible(original_signature, recovery_signature)):
                                original_state = self._turn_buffer.conversations.get(conversation_key(original))
                                if original_state and any(entry.message.message_id == original.message_id for entry in original_state.entries):
                                    # A second provider notification repairs the
                                    # reserved slot instead of moving the file
                                    # behind text received while it downloaded.
                                    self._discard_observed(inbound)
                                    inbound = replace(original, attachments=inbound.attachments)
                                    self._observed_inbounds[(*conversation_key(inbound), inbound.message_id)] = inbound
                                    self._document_fallback_message_fingerprints.pop(inbound.message_id, None)
                                else:
                                    self._discard_observed(original)
                                break
                    fallback_message_ids = [
                        message_id
                        for message_id, fingerprint in self._document_fallback_message_fingerprints.items()
                        if fingerprint == pending_fingerprint
                    ]
                    if fallback_message_ids:
                        self._suppressed_document_fallbacks.add(pending_fingerprint)
                        self.logger.info(
                            "stella_inbound_document_retry_recovered_after_queue message_id=%s fingerprint=%s recovered_fingerprint=%s",
                            inbound.message_id,
                            document_fingerprint,
                            pending_fingerprint,
                        )
                        self.runtime.record_diagnostic(
                            "inbound_document_retry_recovered_after_queue",
                            inbound.message_id,
                            {"fingerprint": document_fingerprint, "recovered_fingerprint": pending_fingerprint, "fallback_message_ids": fallback_message_ids},
                        )
                    self._pending_document_recovery_signatures.pop(pending_fingerprint, None)
                    if pending is not None and not pending.done():
                        pending.cancel()
                    if not fallback_message_ids and pending is not None and not pending.done():
                        self.logger.info(
                            "stella_inbound_document_retry_recovered message_id=%s fingerprint=%s recovered_fingerprint=%s",
                            inbound.message_id,
                            document_fingerprint,
                            pending_fingerprint,
                        )
                        self.runtime.record_diagnostic("inbound_document_retry_recovered", inbound.message_id, {"fingerprint": document_fingerprint, "recovered_fingerprint": pending_fingerprint})
                elif document_fingerprint in self._recent_document_fingerprints:
                    self.logger.warning(
                        "stella_inbound_document_duplicate_suppressed message_id=%s fingerprint=%s",
                        inbound.message_id,
                        document_fingerprint,
                    )
                    self.runtime.record_diagnostic("inbound_document_duplicate_suppressed", inbound.message_id, {"fingerprint": document_fingerprint})
                    if getattr(self, "_started", False):
                        self._discard_observed(inbound)
                    continue
                self._recent_document_fingerprints[document_fingerprint] = now
            try:
                self._queue.put_nowait(inbound)
            except asyncio.QueueFull as exc:
                self.runtime.record_diagnostic("inbound_queue_overflow", inbound.message_id, {"queue_size": self.config.queue_size})
                self.logger.error("stella_inbound_queue_overflow", extra={"message_id": inbound.message_id, "queue_size": self.config.queue_size})
                raise RuntimeError("inbound_queue_overflow") from exc

    def _defer_document_fallback(self, inbound: NormalizedInbound, fingerprint: str, errors: Sequence[str]) -> None:
        existing = self._pending_document_fallbacks.get(fingerprint)
        if existing is not None and not existing.done():
            self.logger.info(
                "stella_inbound_document_duplicate_deferred message_id=%s fingerprint=%s",
                inbound.message_id,
                fingerprint,
            )
            return
        task = asyncio.create_task(
            self._queue_deferred_document_fallback(inbound, fingerprint, errors),
            name=f"stella-document-fallback-{fingerprint[:12]}",
        )
        self._pending_document_fallbacks[fingerprint] = task
        signature = _document_recovery_signature(inbound)
        if signature is not None:
            self._pending_document_recovery_signatures[fingerprint] = signature
        self.logger.warning(
            "stella_inbound_document_deferred message_id=%s fingerprint=%s grace_seconds=%s errors=%s",
            inbound.message_id,
            fingerprint,
            self.config.document_failure_grace_seconds,
            ";".join(errors)[:240],
        )
        self.runtime.record_diagnostic(
            "inbound_document_deferred",
            inbound.message_id,
            {"fingerprint": fingerprint, "grace_seconds": self.config.document_failure_grace_seconds, "errors": list(errors)[:4]},
        )

    async def _queue_deferred_document_fallback(self, inbound: NormalizedInbound, fingerprint: str, errors: Sequence[str]) -> None:
        try:
            await asyncio.sleep(self.config.document_failure_grace_seconds)
            if self._queue is None:
                return
            self._recent_document_fingerprints[fingerprint] = time.monotonic()
            self._queue.put_nowait(inbound)
            self._document_fallback_message_fingerprints[inbound.message_id] = fingerprint
            self.logger.warning(
                "stella_inbound_document_fallback_queued message_id=%s fingerprint=%s errors=%s",
                inbound.message_id,
                fingerprint,
                ";".join(errors)[:240],
            )
            self.runtime.record_diagnostic("inbound_document_fallback_queued", inbound.message_id, {"fingerprint": fingerprint, "errors": list(errors)[:4]})
        except asyncio.CancelledError:
            raise
        except asyncio.QueueFull:
            self.runtime.record_diagnostic("inbound_queue_overflow", inbound.message_id, {"queue_size": self.config.queue_size, "source": "document_fallback"})
            self.logger.error("stella_inbound_queue_overflow message_id=%s source=document_fallback queue_size=%s", inbound.message_id, self.config.queue_size)

    def _find_recent_document_fallback_recovery(
        self,
        signature: tuple[str, tuple[tuple[str, str, str], ...]] | None,
        now: float,
    ) -> str | None:
        if signature is None:
            return None
        candidates = [
            fingerprint
            for fingerprint, (seen_at, candidate) in self._recent_document_fallback_recoveries.items()
            if now - seen_at < self.config.document_duplicate_window_seconds
            and _recovery_signatures_compatible(signature, candidate)
        ]
        if len(candidates) == 1:
            return candidates[0]
        if len(candidates) > 1:
            self.logger.warning(
                "stella_inbound_document_recovery_ambiguous candidate_count=%s recovery_key_count=%s",
                len(candidates),
                len(signature[1]),
            )
        return None

    def _suppress_document_fallback_if_recovered(self, inbound: NormalizedInbound) -> bool:
        fingerprint = self._document_fallback_message_fingerprints.get(inbound.message_id)
        if fingerprint is None or fingerprint not in self._suppressed_document_fallbacks:
            return False
        self._document_fallback_message_fingerprints.pop(inbound.message_id, None)
        self._suppressed_document_fallbacks.discard(fingerprint)
        self._pending_document_recovery_signatures.pop(fingerprint, None)
        self.logger.info(
            "stella_inbound_document_fallback_suppressed message_id=%s fingerprint=%s",
            inbound.message_id,
            fingerprint,
        )
        self.runtime.record_diagnostic(
            "inbound_document_fallback_suppressed",
            inbound.message_id,
            {"fingerprint": fingerprint},
        )
        return True

    def _finalize_document_fallback(self, inbound: NormalizedInbound, *, delivered: bool) -> None:
        fingerprint = self._document_fallback_message_fingerprints.pop(inbound.message_id, None)
        if fingerprint is None:
            return
        signature = self._pending_document_recovery_signatures.pop(fingerprint, None)
        self._pending_document_fallbacks.pop(fingerprint, None)
        self._suppressed_document_fallbacks.discard(fingerprint)
        if delivered and signature is not None:
            self._recent_document_fallback_recoveries[fingerprint] = (time.monotonic(), signature)

    def _prune_document_fingerprints(self, now: float) -> None:
        window = self.config.document_duplicate_window_seconds
        for fingerprint, seen_at in tuple(self._recent_document_fingerprints.items()):
            if now - seen_at >= window:
                self._recent_document_fingerprints.pop(fingerprint, None)
        for fingerprint, (seen_at, _) in tuple(self._recent_document_fallback_recoveries.items()):
            if now - seen_at >= window:
                self._recent_document_fallback_recoveries.pop(fingerprint, None)

    def _find_pending_document_fingerprint(self, signature: tuple[str, tuple[tuple[str, str, str], ...]] | None) -> str | None:
        if signature is None:
            return None
        candidates = [
            fingerprint
            for fingerprint, candidate in self._pending_document_recovery_signatures.items()
            if _recovery_signatures_compatible(signature, candidate) and fingerprint in self._pending_document_fallbacks
        ]
        if len(candidates) == 1:
            return candidates[0]
        if len(candidates) > 1:
            self.logger.warning(
                "stella_inbound_document_recovery_ambiguous candidate_count=%s recovery_key_count=%s",
                len(candidates),
                len(signature[1]),
            )
            self.runtime.record_diagnostic("inbound_document_recovery_ambiguous", "document", {"candidate_count": len(candidates), "file_count": len(signature[1])})
        return None

    async def _inbound_worker(self) -> None:
        assert self._queue is not None
        while True:
            inbound = await self._queue.get()
            try:
                if self._suppress_document_fallback_if_recovered(inbound):
                    self._discard_observed(inbound)
                    continue
                self.runtime.history.persist_prepared_inbound(inbound)
                self._turn_buffer.ready(inbound, asyncio.get_running_loop().time())
                key = conversation_key(inbound)
                if key not in self._conversation_tasks or self._conversation_tasks[key].done():
                    self._conversation_tasks[key] = asyncio.create_task(self._conversation_worker(key), name="stella-conversation-turn")
            except Exception as exc:
                self._turn_buffer.discard(inbound)
                self.logger.error("stella_inbound_stage_failed error_type=%s", type(exc).__name__)
                self.runtime.record_diagnostic("inbound_stage_failed", inbound.message_id, {"error_type": type(exc).__name__})
            finally:
                self._queue.task_done()

    async def _conversation_worker(self, key) -> None:
        carry = ()
        video_context = ""
        regenerations = 0
        try:
            while self._turn_buffer.pending(key) or carry:
                inputs = await self._turn_buffer.take(key, flush=self._flushing)
                pending_ids = self.runtime.history.pending_message_ids(scope_id=key[0], conversation_id=key[1], entity_id=key[2])
                carry = tuple(item for item in carry if item.message_id in pending_ids)
                inputs = tuple(item for item in inputs if item.message_id in pending_ids)
                if not inputs and not carry:
                    continue
                if carry and inputs and (carry[-1].sender_id != inputs[0].sender_id
                        or len(carry) + len(inputs) > self._turn_buffer.max_messages):
                    self.runtime.record_diagnostic("inbound_turn_carried_to_history", combine_turn(carry).message_id,
                        {"source_count": len(carry), "reason": "speaker_or_batch_boundary"})
                    self.runtime.history.finish_inbound(carry)
                    for item in carry:
                        self._observed_inbounds.pop((*conversation_key(item), item.message_id), None)
                    carry = ()
                self.runtime.record_diagnostic("inbound_turn_flushed", combine_turn(inputs or carry).message_id,
                    {"message_ids": [item.message_id for item in inputs], "reason": "shutdown" if self._flushing else "deadline_or_batch_limit"})
                revision = self._turn_buffer.revision(key)
                if self._wechat_video:
                    addition = await self._wechat_video.merge(key, revision)
                    video_context = "\n".join(filter(None, (video_context, addition)))
                async with self._generation_slots:
                    all_inputs = carry + inputs
                    result = await self._process_inbound(combine_turn(all_inputs), inputs=all_inputs,
                        new_inputs=inputs, revision=revision, video_context=video_context)
                if result == "superseded":
                    carry = all_inputs
                    regenerations += 1
                    if regenerations > self.config.turn_max_regenerations:
                        # Backpressure: wait for quiet before another paid call.
                        state = self._turn_buffer.conversations[key]
                        while self._turn_buffer.pending(key) and not self._flushing:
                            state.changed.clear()
                            try:
                                await asyncio.wait_for(state.changed.wait(), timeout=self.config.turn_max_seconds)
                            except asyncio.TimeoutError:
                                break
                        regenerations = 0
                else:
                    if result != "failed":
                        self.runtime.history.finish_inbound(all_inputs)
                    else:
                        self.runtime.history.fail_inbound(all_inputs)
                    for item in all_inputs:
                        self._observed_inbounds.pop((*conversation_key(item), item.message_id), None)
                    carry = ()
                    video_context = ""
                    regenerations = 0
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self.logger.error("stella_conversation_worker_failed error_type=%s", type(exc).__name__)
            self.runtime.record_diagnostic("conversation_worker_failed", ":".join(key), {"error_type": type(exc).__name__})

    async def _process_inbound(self, inbound: NormalizedInbound, *, inputs=None, new_inputs=None, revision=None, video_context="") -> str:
        provider_binding = self._provider_router.snapshot()
        inputs = inputs or (inbound,)
        new_inputs = inputs if new_inputs is None else new_inputs
        tickets = getattr(self, "_video_tickets", {})
        ticket_keys = [(*conversation_key(item), item.message_id) for item in inputs]
        video_ticket = next((tickets[k] for k in ticket_keys if k in tickets), None)
        preserve_ticket = False
        self._received_count += len(new_inputs)
        if self._suppress_document_fallback_if_recovered(inbound):
            return "suppressed"
        target = ProactiveTarget(
            inbound.scope_id,
            inbound.entity_id,
            str(inbound.metadata.get("conversation_id") or inbound.scope_id),
            inbound.conversation_kind,
        )
        # Desktop D24: whose memories the reply uses, and whom this turn counts toward (Q17).
        subject, counted, mentioned = self._turn_people(inbound, inputs, new_inputs)
        inbound = replace(inbound, metadata={**inbound.metadata, SUBJECT_KEY: subject})
        try:
            context = await _run_blocking(
                functools.partial(self.runtime.handle_turn, new_inputs, subject_entity_id=subject,
                                  counted_subject_ids=counted, mentioned_entity_ids=mentioned)
                if inbound.conversation_kind == "group" else functools.partial(self.runtime.handle_turn, new_inputs)
            ) if new_inputs else await _run_blocking(
                self.runtime.contexts.assemble, role_id=self.runtime.config.role_id, scope_id=inbound.scope_id,
                subject_entity_id=subject, query=inbound.text, limit=self.runtime.config.default_limit,
                conversation_id=conversation_key(inbound)[1], exclude_message_id=inbound.message_id,
                history_entity_id=inbound.entity_id)
            self.runtime.history.assign_turn(inputs, inbound.message_id)
            extraction_inbound = combine_turn(new_inputs) if new_inputs else None
            # Desktop K37: extraction reads what entered memory, never media placeholders.
            memory_inputs = tuple(item for item in new_inputs if item.memory_text())
            received_at = _parse_timestamp(inbound.received_at)
            if revision is None:
                self.poller.record_inbound(target, received_at=received_at)
            if self._memory_extractor is not None and extraction_inbound and memory_inputs:
                request = extraction_request(memory_inputs, source_event_id=extraction_inbound.message_id,
                                             scope_id=inbound.scope_id, role_id=self.runtime.config.role_id)
                self.runtime.store.enqueue_extraction_job(
                    kind="memory",
                    source_event_id=request.source_event_id,
                    request=request.to_job_payload(),
                )
            if self._belief_extractor is not None and extraction_inbound and memory_inputs:
                belief_request = BeliefExtractionRequest(
                    source_event_id=extraction_inbound.message_id,
                    text="\n".join(item.memory_text() for item in memory_inputs),
                    scope_id=inbound.scope_id,
                    observer_role_id=self.runtime.config.role_id,
                    subject_entity_id=subject,
                    evidence_ids=tuple(item.message_id for item in memory_inputs),
                )
                self.runtime.store.enqueue_extraction_job(
                    kind="belief",
                    source_event_id=belief_request.source_event_id,
                    request={
                        "text": belief_request.text,
                        "scope_id": belief_request.scope_id,
                        "observer_role_id": belief_request.observer_role_id,
                        "subject_entity_id": belief_request.subject_entity_id,
                        "evidence_ids": list(belief_request.evidence_ids),
                        "scope_kind": belief_request.scope_kind.value,
                    },
                )
            self._emit_mood(inbound, context, received_at)
            if not self._group_reply_allowed(inbound, new_inputs or inputs):
                # Recorded for history and memory like any group message; the
                # turn is finished without a model call or delivery.
                self.runtime.record_diagnostic("inbound_group_not_mentioned", inbound.message_id,
                                               {"scope_id": inbound.scope_id, "source_count": len(inputs)})
                return "observed"
            role_state = self._role_state(inbound, context)
            def delivery_guard():
                if revision is not None and self._turn_buffer.has_newer(conversation_key(inbound), revision):
                    raise OutboundDeliveryGuardRejected("reply_superseded_by_new_input")
                if any(self._document_fallback_message_fingerprints.get(item.message_id) in self._suppressed_document_fallbacks for item in inputs):
                    raise OutboundDeliveryGuardRejected("reply_superseded_by_document_recovery")
            delivery_guard()
            # Desktop D26: private chats get the closure rule and, when wound down, its state.
            closing = self._closure_active(inbound)
            closure_key = {"scope_id": inbound.scope_id, "conversation_id": conversation_key(inbound)[1],
                           "entity_id": inbound.entity_id}
            closure_record = await _run_blocking(lambda: self.runtime.history.closure(**closure_key)) if closing else None
            turn_now = received_at.astimezone(timezone.utc)
            record_active = natural_end.active(closure_record, now=turn_now, gap_hours=self.config.natural_end_gap_hours)

            # Desktop K49 (D27 §4.2): asked for a link → the few she may give, nothing else.
            offered = await _run_blocking(self.surfing.offered, inbound, now=turn_now)

            persona = await _run_blocking(self._role_prompt, inbound, role_state, inputs)

            async def build_request(with_closure: bool):
                prompt = persona
                if video_ticket:
                    prompt += "\n\n" + FIRST
                if video_context:
                    prompt += "\n\n上一个视频的观看结果并入本轮，结合对方的新消息一起回。你刚才的感想：" + video_context
                if offered is not None:
                    prompt = f"{prompt}\n\n{self.surfing.offered_prompt(offered) or ASKED_NOTHING_RULE}"
                if with_closure:
                    prompt = f"{prompt}\n\n{natural_end.RULE}"
                    if record_active:
                        prompt = f"{prompt}\n{natural_end.state_line(closure_record, now=turn_now)}"
                return await _run_blocking(self.runtime.build_generation_request,
                    inbound,
                    context,
                    model=provider_binding.model,
                    # In a worker: the host's drawing guidance reads its settings.
                    role_prompt=prompt,
                    sticker_catalog=self._sticker_catalog,
                    inputs=inputs,
                )

            request = await build_request(closing)
            delivery_guard()
            vision_key = (provider_binding.provider_id or "", provider_binding.model)
            if vision_key in self._no_vision_bindings and _has_image_blocks(request):
                request = _without_images(request)
            try:
                output = await _run_blocking(self._provider_router.complete_with, provider_binding, request)
            except Exception as exc:
                # K22a: a chat model that rejects image input (4xx) gets the D17 sentence
                # instead, once; it is remembered so later turns skip images up front.
                if not _has_image_blocks(request) or safe_error_code(exc) not in _IMAGE_REJECTION_CODES:
                    raise
                self._no_vision_bindings.add(vision_key)
                self.runtime.record_diagnostic("inbound_media_hydrate_failed", inbound.message_id,
                                               {"error_type": "model_no_vision", "reason": "model_no_vision"})
                request = _without_images(request)
                output = await _run_blocking(self._provider_router.complete_with, provider_binding, request)
            try:
                delivery_guard()
            except OutboundDeliveryGuardRejected:
                self.runtime.record_diagnostic("inbound_turn_superseded", inbound.message_id, {"source_count": len(inputs)})
                preserve_ticket = True
                return "superseded"
            # Desktop D26: the marker is never sent; Core's guards have the last word (§3).
            output, marker = natural_end.parse(output)
            verdict = await _run_blocking(self._closure_verdict, marker, inbound, new_inputs or inputs, context,
                                          closure_key, turn_now, record_active) \
                if inbound.conversation_kind != "group" else natural_end.Verdict("continue", "")
            retried = False
            if verdict.result == "close":
                await _run_blocking(self._save_closure, closure_key, verdict, closure_record, turn_now, inbound)
                return "closed"
            if marker.result == "close" and verdict.result == "continue" and not output.strip():
                # §2.1: nothing to send after the guard; one more try without the closure rule,
                # counted as this turn's one validation retry.
                retried = True
                self.runtime.record_diagnostic("persona_validation_retry", inbound.message_id,
                                               {"problem_count": 1, "reason": "closure_empty_after_override"})
                output = natural_end.strip_markers(await _run_blocking(
                    self._provider_router.complete_with, provider_binding, await build_request(False)))
            problems = self.role_package.validate_reply(output, state=role_state)
            if problems:
                if retried:
                    self.runtime.record_diagnostic("persona_validation_rejected", inbound.message_id, {"problem_count": len(problems)})
                    raise RuntimeError("persona_validation_failed_after_retry")
                self.logger.warning("stella_persona_validation_retry", extra={"message_id": inbound.message_id, "problem_count": len(problems)})
                self.runtime.record_diagnostic("persona_validation_retry", inbound.message_id, {"problem_count": len(problems)})
                retry_request = replace_generation_request(request, output, problems)
                output = natural_end.strip_markers(
                    await _run_blocking(self._provider_router.complete_with, provider_binding, retry_request))
                remaining = self.role_package.validate_reply(output, state=role_state)
                if remaining:
                    self.runtime.record_diagnostic("persona_validation_rejected", inbound.message_id, {"problem_count": len(remaining)})
                    raise RuntimeError("persona_validation_failed_after_retry")
            output = self.surfing.filter_reply(output, offered)
            delivery_guard()
            pending_commitments = self.runtime.store.list_commitments(
                scope_id=inbound.scope_id,
                role_id=self.runtime.config.role_id,
                subject_entity_id=subject_of(inbound),
                statuses=("proposed",),
            )
            commitment = detect_commitment_proposal(
                inbound.text,
                source_event_id=inbound.message_id,
                role_id=self.runtime.config.role_id,
                subject_entity_id=subject_of(inbound),
                now=received_at,
            )
            if commitment is not None:
                self.runtime.propose_commitment(commitment, scope_id=inbound.scope_id, subject_entity_id=subject_of(inbound))
                pending_commitments = [*pending_commitments, {"commitment": {**commitment.__dict__}}]
            if self._suppress_document_fallback_if_recovered(inbound):
                return "suppressed"
            dispatched: OutboundDispatchResult = await _run_blocking(
                self._dispatcher.dispatch,
                inbound.scope_id,
                inbound.entity_id,
                output,
                delivery_guard=delivery_guard,
                part_sink=lambda part: self._record_reply_part(part, inbound),
            )
            if dispatched.delivered:
                if dispatched.status == "sent" and is_explicit_acceptance(dispatched.text):
                    for row in pending_commitments:
                        value = row.get("commitment", row)
                        self.runtime.transition_commitment(value["commitment_id"], "accepted", scope_id=inbound.scope_id, subject_entity_id=subject_of(inbound))
                self._replied_count += 1
                self.logger.info(
                    "stella_inbound_replied message_id=%s status=%s text_id_present=%s sticker_id_present=%s",
                    inbound.message_id,
                    dispatched.status,
                    bool(dispatched.text_id),
                    bool(dispatched.sticker_id),
                    extra={"message_id": inbound.message_id, "status": dispatched.status, "text_id_present": bool(dispatched.text_id), "sticker_id_present": bool(dispatched.sticker_id)},
                )
                for item in inputs:
                    self._finalize_document_fallback(item, delivered=True)
                if dispatched.status == "partial":
                    self.runtime.record_diagnostic("inbound_turn_partial_delivery", inbound.message_id, {"error": dispatched.error})
                if inbound.conversation_kind != "group":
                    await _run_blocking(self._settle_closure, closure_key, verdict, closure_record, turn_now, inbound)
                if offered:
                    await _run_blocking(self.surfing.record_asked, dispatched.text or output, offered,
                                        inbound.entity_id, now=datetime.now(timezone.utc))
                if video_ticket and dispatched.text_id and self._accepting:
                    self._wechat_video.start(self, inbound, video_ticket, revision or 0, persona,
                                             provider_binding, len(dispatched.parts))
                    video_ticket = None
                self._schedule_thoughts(inputs)
                return "delivered"
            else:
                raise RuntimeError(dispatched.error or "outbound_delivery_failed")
        except OutboundDeliveryGuardRejected:
            preserve_ticket = True
            self.runtime.record_diagnostic("inbound_turn_superseded", inbound.message_id, {"source_count": len(inputs)})
            return "superseded"
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self._failed_count += 1
            detail = str(exc).strip()[:240]
            # v1.1.6 K27: a fixed code and the failing function, so a ValueError can be traced.
            code, site = safe_error_code(exc), error_site(exc)
            self.runtime.record_diagnostic("inbound_processing_failed", inbound.message_id, {"error_type": type(exc).__name__, "error": detail, "error_code": code, "error_site": site})
            self.logger.error("stella_inbound_failed", extra={"message_id": inbound.message_id, "error_type": type(exc).__name__, "error": detail, "error_code": code, "step": site}, exc_info=True)
            for item in inputs:
                self._finalize_document_fallback(item, delivered=False)
            return "failed"
        finally:
            if not preserve_ticket:
                for k in ticket_keys:
                    tickets.pop(k, None)
                if video_ticket:
                    self.logger.info("video_watch_skipped", extra={"reason": "first_reply_not_sent"})

    async def _memory_worker(self) -> None:
        assert self._memory_extractor is not None
        assert self._worker_stop_event is not None
        while not self._worker_stop_event.is_set():
            job = await _run_blocking(
                self.runtime.store.claim_extraction_job,
                kind="memory",
                role_id=self.runtime.config.role_id,
            )
            if job is None:
                try:
                    await asyncio.wait_for(self._worker_stop_event.wait(), timeout=0.5)
                except asyncio.TimeoutError:
                    continue
                break
            payload = job["request"]
            request = MemoryExtractionRequest.from_job_payload(job["source_event_id"], payload)
            job_id = job["job_id"]
            try:
                result = await _run_blocking(self._memory_extractor.extract, request)
                stored = await _run_blocking(self._memory_extractor.store_candidates, request, self.runtime.pipeline, result)
                job_status = await _run_blocking(self.runtime.store.finish_extraction_job, job_id, success=True)
                for record in stored:
                    layer = getattr(record, "layer", "")
                    self._emit("memory_written", {
                        "scope_id": request.scope_id, "memory_id": str(getattr(record, "memory_id", "")),
                        "kind": str(getattr(layer, "value", layer)),
                        "entity_id": request.entity_ids[0] if request.entity_ids else "",
                        "source_event_id": request.source_event_id,
                    })
                for entity_id in request.entity_ids:
                    self.runtime.invalidate_proactive_memory_cache(scope_id=request.scope_id, subject_entity_id=entity_id)
                self.logger.info("stella_memory_extraction", extra={"message_id": request.source_event_id, "status": result.status, "stored_count": len(stored)})
                self.runtime.record_diagnostic("memory_extraction", request.source_event_id, {"status": result.status, "stored_count": len(stored), "job_status": job_status, "diagnostics": list(result.diagnostics)})
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                job_status = await _run_blocking(self.runtime.store.finish_extraction_job, job_id, success=False, error=type(exc).__name__)
                # v1.1.5 K23: the RuntimeError text is a fixed code (e.g. llm_response_empty); keep it.
                error_code = safe_error_code(exc)
                self.logger.error("stella_memory_extraction_failed", extra={"message_id": request.source_event_id, "error_type": type(exc).__name__, "error_code": error_code, "job_status": job_status}, exc_info=True)
                self.runtime.record_diagnostic("memory_extraction_failed", request.source_event_id, {"error_type": type(exc).__name__, "error_code": error_code, "job_status": job_status})

    async def _belief_worker(self) -> None:
        assert self._belief_extractor is not None
        assert self._worker_stop_event is not None
        while not self._worker_stop_event.is_set():
            job = await _run_blocking(
                self.runtime.store.claim_extraction_job,
                kind="belief",
                role_id=self.runtime.config.role_id,
            )
            if job is None:
                try:
                    await asyncio.wait_for(self._worker_stop_event.wait(), timeout=0.5)
                except asyncio.TimeoutError:
                    continue
                break
            payload = job["request"]
            request = BeliefExtractionRequest(
                source_event_id=job["source_event_id"],
                text=payload["text"],
                scope_id=payload["scope_id"],
                observer_role_id=payload["observer_role_id"],
                subject_entity_id=payload["subject_entity_id"],
                evidence_ids=tuple(payload.get("evidence_ids", ())),
                scope_kind=payload.get("scope_kind", "user_global"),
            )
            job_id = job["job_id"]
            try:
                result = await _run_blocking(self._belief_extractor.extract, request)
                stored = await _run_blocking(self._belief_extractor.store_candidates, request, self.runtime.pipeline, result)
                job_status = await _run_blocking(self.runtime.store.finish_extraction_job, job_id, success=True)
                self.logger.info("stella_belief_extraction", extra={"message_id": request.source_event_id, "status": stored.extraction.status, "stored_count": stored.stored_count})
                self.runtime.record_diagnostic("belief_extraction", request.source_event_id, {"status": stored.extraction.status, "stored_count": stored.stored_count, "job_status": job_status, "diagnostics": list(stored.diagnostics)})
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                job_status = await _run_blocking(self.runtime.store.finish_extraction_job, job_id, success=False, error=type(exc).__name__)
                # v1.1.5 K23: the RuntimeError text is a fixed code (e.g. llm_response_empty); keep it.
                error_code = safe_error_code(exc)
                self.logger.error("stella_belief_extraction_failed", extra={"message_id": request.source_event_id, "error_type": type(exc).__name__, "error_code": error_code, "job_status": job_status}, exc_info=True)
                self.runtime.record_diagnostic("belief_extraction_failed", request.source_event_id, {"error_type": type(exc).__name__, "error_code": error_code, "job_status": job_status})

    def _snapshot_provider(self):
        allowed = self.config.proactive_allowed_entity_ids
        try:
            # K49: past their 7 days, thoughts stop being shared (counted in diagnostics).
            self.surfing.expire(now=datetime.now(timezone.utc))
        except Exception as exc:
            self.logger.warning("thought_pool_expire_failed error_type=%s", type(exc).__name__,
                                extra={"error_type": type(exc).__name__})
        return self.runtime.proactive_snapshots(
            self._proactive_targets,
            discover_existing=self.config.proactive_discover_existing,
            share_event_source=CompositeShareEventSource(self.share_event_source, self.surfing.share_source),
            role_daily_hard_cap=self.poller.config.role_daily_hard_cap,
            skip_target=self._target_busy,
            allowed_private_entity_ids=None if allowed is None else frozenset(allowed),
        )

    def _target_busy(self, target, **kwargs) -> bool:
        key = (target.scope_id, target.conversation_id or target.scope_id, target.entity_id)
        task = self._conversation_tasks.get(key)
        return (self.poller.target_backoff_active(target, **kwargs)
                or self._turn_buffer.pending(key) or bool(task and not task.done()))

    def _role_state(self, inbound: NormalizedInbound, context) -> Any:
        if self.role_package is None:
            raise RuntimeError("role_package_unavailable")
        principal = inbound.sender_id or inbound.entity_id
        relationship_tier = self.runtime.resolve_relationship_tier(scope_id=inbound.scope_id, subject_entity_id=principal, relationship=context.relationship, observe_session=True).value
        relationship_band = relationship_tier
        emotion = context.emotion
        affect = "neutral"
        if emotion.anger >= 0.35:
            affect = "angry"
        elif emotion.sadness >= 0.35:
            affect = "hurt"
        elif emotion.fear >= 0.35:
            affect = "shy"
        elif emotion.joy >= 0.35:
            affect = "warm"
        if affect == "neutral":
            mood = self.runtime.store.get_mood_daily(scope_id=inbound.scope_id, role_id=self.runtime.config.role_id,
                subject_entity_id=subject_of(inbound), day_key=self.runtime.world.day_key_of(_parse_timestamp(inbound.received_at)))
            if mood:
                affect = str(mood.get("appetite", {}).get("affect", "neutral"))
        memory_status = context.memory_status if context.memory_status in {"ready", "empty", "degraded", "unavailable", "disabled"} else "degraded"
        tension = "tense" if context.relationship and context.relationship.tension >= 0.35 else "none"
        return self.role_package.voice_module.WeChatVoiceState(relationship_band=relationship_band, affect=affect, memory_status=memory_status, tension=tension)

    def _record_reply_part(self, part, inbound: NormalizedInbound) -> None:
        self.runtime.record_outbound_part(
            part, target=ProactiveTarget(inbound.scope_id, inbound.entity_id,
                str(inbound.metadata.get("conversation_id") or inbound.scope_id), inbound.conversation_kind),
            turn_id=inbound.message_id, source="reply")
        base = {"scope_id": inbound.scope_id, "entity_id": inbound.entity_id,
                "conversation_kind": inbound.conversation_kind, "message_id": inbound.message_id,
                "source_message_ids": [str(item) for item in (inbound.metadata.get("source_message_ids")
                                                              or [inbound.message_id])],
                "part_index": part.index, "content_kind": part.kind}
        if part.message_id:
            # K21: an answered turn builds the relationship a little (once per turn).
            self.runtime.record_interaction(
                scope_id=inbound.scope_id, subject_entity_id=subject_of(inbound),
                turn_id=inbound.message_id, conversation_kind=inbound.conversation_kind,
                occurred_at=inbound.received_at or None)
            # The channel returns a provider receipt only after its own
            # confirmation; wechatauto confirms by reading its local database.
            self._emit("reply_sent", {**base, "reply_id": part.message_id,
                                      "text": part.text if part.kind == "text" else "",
                                      "sent_at": part.occurred_at, "verified": True})
        elif part.error and part.error != "sticker_unresolved":
            # Only a real send error; an unresolved sticker after delivered text is not one.
            # The unsent text lets the desktop retry exactly this part (N8 third draft D3).
            self._emit("reply_failed", {**base, "error_type": str(part.error),
                                        "text": part.text if part.kind == "text" else "",
                                        "conversation_id": str(inbound.metadata.get("conversation_id")
                                                               or inbound.scope_id)})

    def _emit_mood(self, inbound: NormalizedInbound, context, received_at: datetime) -> None:
        if self.event_sink is None:
            return
        try:
            emotion = context.emotion
            delta = round(float(emotion.joy) - float(emotion.sadness), 3)
            label = "neutral"
            if emotion.anger >= 0.35:
                label = "angry"
            elif emotion.sadness >= 0.35:
                label = "hurt"
            elif emotion.fear >= 0.35:
                label = "shy"
            elif emotion.joy >= 0.35:
                label = "warm"
            person = subject_of(inbound)
            key = (inbound.scope_id, person)
            if self._mood_labels.get(key) == label:
                return
            self._mood_labels[key] = label
            self._emit("mood_changed", {"scope_id": inbound.scope_id, "entity_id": person,
                                        "day_key": self.runtime.world.day_key_of(received_at),
                                        "label": label, "delta": delta})
        except Exception as exc:
            self.logger.warning("stella_event_sink_failed error_type=%s", type(exc).__name__)

    def _emit(self, event: str, data: dict[str, Any]) -> None:
        """Report a channel/business event to the host; never fails a turn.

        Every payload carries the observer role. Hosts decide what is
        published and how text is truncated; Core passes local values only.
        """
        sink = self.event_sink
        if sink is None:
            return
        try:
            sink(event, {"role_id": self.runtime.config.role_id, **data})
        except Exception as exc:
            self.logger.warning("stella_event_sink_failed error_type=%s", type(exc).__name__)

    def set_person_names(self, names_to_ids, conversation_labels=None) -> None:
        """Desktop D24: display name → wxid for resolving @-mentions, and conversation ID →
        name (group names) for labelling what someone said in a group. Host-provided."""
        self._person_names = {str(name): str(wxid) for name, wxid in dict(names_to_ids or {}).items()
                              if str(name).strip() and str(wxid).strip()}
        self.runtime.conversation_labels = {str(key): str(value) for key, value in dict(conversation_labels or {}).items()
                                            if str(key).strip() and str(value).strip()}

    def _turn_people(self, inbound: NormalizedInbound, inputs, new_inputs):
        """(subject, counted subjects, mentioned people) of a turn (D24 §3, §4.2, §5)."""
        if inbound.conversation_kind != "group":
            return inbound.entity_id, None, ()
        everything = tuple(inputs or (inbound,))
        fresh = tuple(new_inputs or ())
        self_ids = tuple(dict.fromkeys(str(item.metadata.get("self_identity") or "") for item in everything
                                       if item.metadata.get("self_identity")))
        will_reply = self._group_reply_allowed(inbound, everything)
        subject, _ = group_turn_roles(everything, mention_names=self.config.group_mention_names,
                                      self_ids=self_ids, will_reply=will_reply)
        _, counted = group_turn_roles(fresh, mention_names=self.config.group_mention_names, self_ids=self_ids,
                                      will_reply=will_reply) if fresh else ("", ())
        if will_reply and subject not in counted and any(speaker_of(item) == subject for item in fresh):
            counted = (*counted, subject)
        names = getattr(self, "_person_names", {}) or {}
        mentioned = tuple(dict.fromkeys(person for item in everything
                                        for person in mentioned_people(item, names, exclude=(subject, *self_ids))))
        return subject, counted, mentioned

    def _group_reply_allowed(self, inbound: NormalizedInbound, inputs: Sequence[NormalizedInbound]) -> bool:
        if inbound.conversation_kind != "group" or self.config.group_reply_policy != "mention":
            return True
        text = "\n".join(item.text for item in inputs if item.text) or inbound.text or ""
        folded = text.casefold()
        for name in self.config.group_mention_names:
            handle = f"@{name.strip()}".casefold()
            start = folded.find(handle)
            while start >= 0:
                # WeChat ends a mention with U+2005 (a space); "@小号" must not match "@小号码".
                end = start + len(handle)
                if end == len(folded) or folded[end].isspace() or not folded[end].isalnum():
                    return True
                start = folded.find(handle, start + 1)
        # A one-character role name would trigger on ordinary text.
        return any(len(name.strip()) >= 2 and name.strip().casefold() in folded
                   for name in self.config.group_trigger_names)

    # ---- Desktop D26 (K39): natural closure ----------------------------------------------
    def _closures_migrated(self) -> bool:
        try:
            return closures_ready(self.runtime.store)
        except Exception:
            return False  # a stand-in store without the migrations table

    def _closure_active(self, inbound: NormalizedInbound) -> bool:
        return (inbound.conversation_kind != "group" and self.config.natural_end_enabled
                and self._closures_migrated())

    def _closure_verdict(self, marker, inbound, inputs, context, key, now, record_active):
        enabled = self._closure_active(inbound)
        text = "\n".join(item.text for item in inputs if item.text)
        kinds = [attachment.kind.value for item in inputs for attachment in item.attachments]
        last = natural_end.parse_time(self.runtime.history.last_assistant_at(**key)) if enabled else None
        appraisal = getattr(context, "turn_appraisal", None)
        verdict = natural_end.judge(
            marker, enabled=enabled, text=text, attachment_kinds=kinds,
            names=(*self.config.group_trigger_names, *self.config.natural_end_names),
            valence=getattr(appraisal, "valence", None), last_reply_at=last, now=now,
            gap_hours=self.config.natural_end_gap_hours, record_active=record_active)
        if verdict.guard:
            detail = {"from": marker.result, "to": verdict.result, "guard": verdict.guard}
            self.logger.info("reply_closure_overridden from=%s to=%s guard=%s", marker.result, verdict.result,
                             verdict.guard, extra=detail)
            self.runtime.record_diagnostic("reply_closure_overridden", inbound.message_id, detail)
        return verdict

    def _save_closure(self, key, verdict, previous, now, inbound) -> None:
        reason = verdict.reason
        if reason == "ack_after_linger" and previous:
            # §5: an acknowledgement neither restarts nor extends the hold.
            summary, hold = previous["summary"], previous.get("proactive_hold_until")
        else:
            poll = self.poller.config
            summary = natural_end.summary(reason, now, now=now, timezone_name=poll.timezone_name)
            hold = natural_end.hold_until(
                reason, now, quiet_start_minute=poll.quiet_start_minute, quiet_end_minute=poll.quiet_end_minute,
                busy_hours=self.config.natural_end_busy_cooldown_hours, timezone_name=poll.timezone_name).isoformat()
        self.runtime.history.save_closure(**key, state=natural_end.STATES[verdict.result], reason=reason,
                                          summary=summary, decided_at=now.isoformat(), proactive_hold_until=hold)
        if verdict.result == "close":
            self.logger.info("reply_skipped_natural_end reason=%s decided_by=model", reason,
                             extra={"reason": reason, "decided_by": "model"})
            self.runtime.record_diagnostic("reply_skipped_natural_end", inbound.message_id,
                                           {"reason": reason, "decided_by": "model"})
        else:
            self.logger.info("reply_closure_linger reason=%s", reason, extra={"reason": reason})
            self.runtime.record_diagnostic("reply_closure_linger", inbound.message_id, {"reason": reason})

    def _settle_closure(self, key, verdict, previous, now, inbound) -> None:
        """After a delivered private reply: linger keeps/updates the record, continue removes it (§4)."""
        if verdict.result == "linger":
            self._save_closure(key, verdict, previous, now, inbound)
        elif self._closures_migrated():
            self.runtime.history.clear_closure(**key)

    def _role_prompt(self, inbound: NormalizedInbound, voice_state: Any, inputs=()) -> str:
        if self.config.role_prompt:
            prompt = self.config.role_prompt
        elif self.role_package is None:
            raise RuntimeError("role_package_unavailable")
        else:
            prompt = self.role_package.build_prompt(conversation_kind=inbound.conversation_kind, state=voice_state)
        if has_unavailable_media(inbound, *inputs):
            # Desktop D17: she cannot see it; ask or move on, never blame the sender.
            prompt = f"{prompt}\n\n{UNAVAILABLE_MEDIA_RULE}"
        if has_links(inbound, *inputs):
            # Desktop K48: only what she really read; a link she could not open is said so.
            prompt = f"{prompt}\n\n{LINK_RULE}"
        guidance = getattr(self, "_draw_guidance", None)
        if callable(guidance):
            try:
                text = str(guidance() or "").strip()
            except Exception:
                text = ""
            if text:
                prompt = f"{prompt}\n\n{text}"
        return prompt


_IMAGE_REJECTION_CODES = frozenset({"llm_http_400", "llm_http_413", "llm_http_415", "llm_http_422"})
_NO_VISION_TEXT = "[这里原本是一张图片或表情，你这边打不开，看不到内容]"


def _has_image_blocks(request) -> bool:
    return any(isinstance(message.get("content"), (list, tuple))
               and any(isinstance(block, dict) and block.get("type") == "image_url" for block in message["content"])
               for message in request.messages)


def _without_images(request):
    """The same request with every image block replaced by a sentence (K22a model_no_vision)."""
    messages = []
    for message in request.messages:
        content = message.get("content")
        if message.get("role") == "system" and isinstance(content, str) and UNAVAILABLE_MEDIA_RULE not in content:
            message = {**message, "content": f"{content}\n\n{UNAVAILABLE_MEDIA_RULE}"}
        elif isinstance(content, (list, tuple)):
            blocks = [({"type": "text", "text": _NO_VISION_TEXT}
                       if isinstance(block, dict) and block.get("type") == "image_url" else block)
                      for block in content]
            message = {**message, "content": blocks}
        messages.append(message)
    return replace(request, messages=tuple(messages))


def _parse_timestamp(value: str) -> datetime:
    if not value:
        return datetime.now(timezone.utc)
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _document_fingerprint(inbound: NormalizedInbound) -> str:
    parts = [
        inbound.scope_id,
        inbound.entity_id,
        str(inbound.metadata.get("conversation_id") or inbound.scope_id),
        inbound.text.strip(),
    ]
    file_count = 0
    for attachment in inbound.attachments:
        if getattr(attachment.kind, "value", attachment.kind) != "file":
            continue
        file_count += 1
        context = attachment.metadata.get("file_download_context")
        stable_id = ""
        if isinstance(context, dict):
            stable_id = str(context.get("attach_id") or "")
        stable_id = stable_id or attachment.media_id or attachment.filename
        parts.extend(
            (
                stable_id or attachment.media_id,
                attachment.filename,
                str(attachment.size or ""),
                attachment.mime_type,
            )
        )
    if not file_count:
        return ""
    return hashlib.sha256("\0".join(parts).encode("utf-8", errors="replace")).hexdigest()[:24]


def _document_recovery_signature(inbound: NormalizedInbound) -> tuple[str, tuple[tuple[str, str, str], ...]] | None:
    """Build a bounded, field-compatible signature for an incomplete provider event."""
    files = [attachment for attachment in inbound.attachments if getattr(attachment.kind, "value", attachment.kind) == "file"]
    if not files:
        return None
    conversation = str(inbound.metadata.get("conversation_id") or inbound.scope_id)
    common = [inbound.scope_id, conversation, inbound.entity_id, inbound.text.strip()]
    records: list[tuple[str, str, str]] = []
    for attachment in files:
        context = attachment.metadata.get("file_download_context")
        context = context if isinstance(context, dict) else {}
        filename = str(attachment.filename or context.get("file_name") or "").strip().casefold()
        mime_type = str(attachment.mime_type or "").strip().casefold()
        size = str(attachment.size or context.get("data_len") or "").strip()
        records.append((filename, size, mime_type))
    if any(not filename for filename, _, _ in records):
        return None
    return ("\0".join(common), tuple(sorted(records)))


def _recovery_signatures_compatible(
    current: tuple[str, tuple[tuple[str, str, str], ...]],
    pending: tuple[str, tuple[tuple[str, str, str], ...]],
) -> bool:
    if current[0] != pending[0] or len(current[1]) != len(pending[1]):
        return False
    for (current_name, current_size, current_mime), (pending_name, pending_size, pending_mime) in zip(current[1], pending[1]):
        if current_name != pending_name:
            return False
        if current_mime and pending_mime and current_mime != pending_mime:
            return False
        if current_size and pending_size and current_size != pending_size:
            return False
    return True


async def _run_blocking(function, /, *args, **kwargs):
    task = asyncio.create_task(asyncio.to_thread(function, *args, **kwargs))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        try:
            await task
        except Exception:
            pass
        raise


def replace_generation_request(request, previous_output: str, problems: Sequence[str]):
    feedback = (
        "Your previous answer failed the character's send-side voice checks. "
        "Rewrite your previous answer as natural WeChat messages, preserving its meaning and any valid sticker directive. "
        "Fix these issues: " + "; ".join(problems) + ". Output only the corrected message."
    )
    return replace(request, messages=(*request.messages, {"role": "assistant", "content": previous_output}, {"role": "user", "content": feedback}))


__all__ = ["StellaService", "StellaServiceConfig"]
