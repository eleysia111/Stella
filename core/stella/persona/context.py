from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Any, Callable, Sequence

from ..emotion.models import EmotionState
from ..history import ConversationHistoryStore, HistoryItem
from ..memory.models import MemoryLayer, RelationshipState
from ..memory.retrieval import HybridRetriever, RetrievalItem
from ..memory.store import MemoryStore
from ..person import group_only
from ..time_context import resolve_local_time


@dataclass(frozen=True)
class PersonaContext:
    role_id: str
    scope_id: str
    query: str
    memories: tuple[RetrievalItem, ...]
    emotion: EmotionState
    belief: dict[str, object] | None
    relationship: RelationshipState | None
    memory_route: str
    memory_status: str
    emotion_status: str = "ready"
    relationship_status: str = "ready"
    degradation_reason: str | None = None
    local_time_text: str = ""
    history_items: tuple[HistoryItem, ...] = ()
    history_route: str = "disabled"
    history_status: str = "disabled"
    history_diagnostic: str | None = None
    # Desktop D24 §4.1: what this person said in groups recently ("在群『名』里：…").
    group_remarks: tuple[str, ...] = ()
    # Desktop D26 G4: the appraisal handle_turn already computed for this turn (no new call).
    turn_appraisal: Any = None

    def render(self, *, role_prompt: str = "", max_chars: int = 8_000) -> str:
        lines = [role_prompt.strip()] if role_prompt.strip() else []
        degradation = self.degradation_reason or "none"
        lines.append(
            f"[stella_context role={self.role_id} scope={self.scope_id} "
            f"memory_status={self.memory_status} emotion_status={self.emotion_status} "
            f"relationship_status={self.relationship_status} route={self.memory_route} "
            f"history_status={self.history_status} history_route={self.history_route} "
            f"degradation={degradation}]"
        )
        if self.local_time_text:
            lines.append(f"Local clock:\n{self.local_time_text}")
        if self.memories:
            lines.append("Relevant memories:")
            lines.extend(f"- [{item.record.layer.value}/{item.record.tier.value}] {item.record.content} (id={item.record.memory_id})" for item in self.memories)
        if self.group_remarks:
            lines.append("What this person said in group chats recently (they are the same person you are talking to):")
            lines.extend(f"- {item}" for item in self.group_remarks)
        if self.history_items:
            label = "Relevant conversation history" if self.history_route == "history_lexical" else "Recent conversation history"
            lines.append(f"{label}:")
            lines.extend(
                f"- [{item.message.role}] {item.message.text} (at={item.message.occurred_at})"
                for item in self.history_items
            )
        if self.belief:
            current = self.belief.get("current", self.belief)
            stance = current.get("stance", "") if isinstance(current, dict) else ""
            lines.append(f"Role belief: {stance}")
        lines.append(f"Affect: joy={self.emotion.joy:.2f} trust={self.emotion.trust:.2f} arousal={self.emotion.arousal:.2f}")
        if self.relationship:
            lines.append(f"Relationship evidence={self.relationship.evidence_count} trust={self.relationship.trust:.2f} affection={self.relationship.affection:.2f}")
        return "\n".join(lines)[:max_chars]


class PersonaContextAssembler:
    def __init__(self, store: MemoryStore, retriever: HybridRetriever, emotion_loader, *, timezone_name: str = "Asia/Shanghai", history_store: ConversationHistoryStore | None = None, diagnostic_sink: Callable[[str, str, dict[str, object]], None] | None = None) -> None:
        self.store = store
        self.retriever = retriever
        self.emotion_loader = emotion_loader
        self.timezone_name = timezone_name
        self.history_store = history_store
        self.diagnostic_sink = diagnostic_sink

    def assemble(self, *, role_id: str, scope_id: str, subject_entity_id: str, query: str, limit: int = 8, conversation_id: str | None = None, exclude_message_id: str | None = None, history_limit: int = 8,
                 history_entity_id: str | None = None, extra_entity_ids: tuple[str, ...] = (),
                 group_only_entity_ids: tuple[str, ...] = (), group_remarks: tuple[str, ...] = ()) -> PersonaContext:
        """Desktop D24: memories are the person's (``subject_entity_id``); history is the
        conversation's (``history_entity_id``, the group in a group). ``extra_entity_ids``
        adds the group's own facts; ``group_only_entity_ids`` adds people mentioned in a
        group, limited to memories whose every origin is a group (Q16a)."""
        result = self.retriever.search(query, scope_id=scope_id, entity_ids=(subject_entity_id,), role_id=role_id, limit=limit)
        if extra_entity_ids or group_only_entity_ids:
            items = list(result.items)
            seen = {item.record.memory_id for item in items}
            wanted = [(entity, False) for entity in extra_entity_ids] + [(entity, True) for entity in group_only_entity_ids]
            for entity, group_only_memories in wanted:
                if not entity or entity == subject_entity_id:
                    continue
                extra = self.retriever.search(query, scope_id=scope_id, entity_ids=(entity,), role_id=role_id, limit=limit)
                for item in extra.items:
                    if item.record.memory_id in seen:
                        continue
                    if group_only_memories and not group_only(item.record.metadata):
                        continue
                    seen.add(item.record.memory_id)
                    items.append(item)
            result = replace(result, items=tuple(items[: limit * 2]))
        belief = self.store.get_belief(scope_id=scope_id, observer_role_id=role_id, subject_entity_id=subject_entity_id)
        relationship = self.store.get_relationship(scope_id=scope_id, observer_role_id=role_id, subject_entity_id=subject_entity_id)
        try:
            emotion = self.emotion_loader(scope_id=scope_id, role_id=role_id, subject_entity_id=subject_entity_id)
            emotion_status = "ready"
        except Exception as exc:
            # A context can still be rendered when an optional affect backend
            # is unavailable; the status makes the degradation explicit.
            emotion = EmotionState()
            emotion_status = "unavailable"
            if self.diagnostic_sink is not None:
                self.diagnostic_sink("context_emotion_unavailable", f"{scope_id}:{subject_entity_id}", {"error_type": type(exc).__name__})
        history_items: tuple[HistoryItem, ...] = ()
        history_route = "disabled"
        history_status = "disabled"
        history_diagnostic: str | None = None
        if self.history_store is not None:
            history_scope = conversation_id or scope_id
            history_entity = history_entity_id or subject_entity_id
            search = self.history_store.search(
                query,
                scope_id=scope_id,
                conversation_id=history_scope,
                entity_id=history_entity,
                limit=history_limit,
                exclude_message_id=exclude_message_id,
            )
            history_route = search.route_mode
            history_status = search.status
            history_diagnostic = search.diagnostic
            if search.diagnostic and self.diagnostic_sink is not None:
                self.diagnostic_sink("context_history_degraded", f"{scope_id}:{conversation_id or scope_id}", {"diagnostic": search.diagnostic})
            history_items = tuple(item for item in search.items if item.lexical_score >= 0.12)
            if not history_items and _is_contextual_query(query):
                history_route = "history_recent_fallback"
                history_items = tuple(
                    HistoryItem(message, 0.0, 0.0, 0.0)
                    for message in self.history_store.recent(
                        scope_id=scope_id,
                        conversation_id=history_scope,
                        entity_id=history_entity,
                        limit=history_limit,
                        exclude_message_id=exclude_message_id,
                    )
                )
                if history_items:
                    history_status = "ready"
            elif not history_items:
                history_route = "history_no_context"
        return PersonaContext(
            role_id,
            scope_id,
            query,
            result.items,
            emotion,
            belief.to_dict() if belief else None,
            relationship,
            result.route_mode,
            result.status,
            emotion_status,
            "ready",
            result.diagnostic,
            resolve_local_time(timezone_name=self.timezone_name).render(),
            history_items,
            history_route,
            history_status,
            history_diagnostic,
            tuple(group_remarks),
        )


def _is_contextual_query(query: str) -> bool:
    normalized = query.strip().casefold()
    markers = (
        "刚才", "之前", "上次", "前面", "以前", "刚刚", "还记得", "记得吗",
        "提到过", "说过", "聊过", "那个", "那件", "后来呢", "然后呢", "它呢",
        "那怎么样", "你说的", "我说的", "我们说",
    )
    return any(marker in normalized for marker in markers)

