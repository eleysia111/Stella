"""Deterministic, provider-free projection of a memory snapshot for visualization."""

from __future__ import annotations

import hashlib
import json
import math
import re
from typing import Any, Mapping

from .models import MemoryLayer, MemoryRecord, normalize_timestamp


LAYOUT_VERSION = "stable_hash_v1"
MAX_EDGES = 2_000

_VISUAL_KIND = {
    MemoryLayer.SEMANTIC: "star",
    MemoryLayer.CORE_PROFILE: "star",
    MemoryLayer.PROCEDURAL: "star",
    MemoryLayer.BELIEF: "star",
    MemoryLayer.EPISODIC: "planet",
    MemoryLayer.EVENT: "dust",
    MemoryLayer.SESSION: "dust",
}
_RADII = {
    "star": (0.20, 0.55),
    "planet": (0.55, 0.78),
    "dust": (0.78, 1.00),
}
_WHITESPACE = re.compile(r"\s+")


def build_constellation(
    snapshot: Mapping[str, Any],
    *,
    role_id: str,
    scope_id: str,
    edge_limit: int = MAX_EDGES,
) -> dict[str, Any]:
    """Turn an authorized store snapshot into a bounded visual graph.

    The projection is pure: it performs no provider calls, storage reads, or
    writes. Coordinates depend only on the frozen layout identity and node id.
    """

    if not isinstance(snapshot, Mapping):
        raise TypeError("snapshot must be a mapping")
    if not isinstance(role_id, str) or not role_id.strip():
        raise ValueError("role_id must be non-empty")
    if not isinstance(scope_id, str) or not scope_id.strip():
        raise ValueError("scope_id must be non-empty")
    if type(edge_limit) is not int or not 1 <= edge_limit <= MAX_EDGES:
        raise ValueError("edge_limit must be between 1 and 2000")

    raw_nodes = snapshot.get("nodes")
    raw_edges = snapshot.get("edges")
    total_estimate = snapshot.get("total_estimate")
    if not isinstance(raw_nodes, list) or not isinstance(raw_edges, list):
        raise TypeError("snapshot nodes and edges must be lists")
    if type(total_estimate) is not int or total_estimate < len(raw_nodes):
        raise ValueError("invalid total_estimate")

    nodes: list[dict[str, Any]] = []
    node_ids: set[str] = set()
    for item in raw_nodes:
        if not isinstance(item, Mapping):
            raise TypeError("snapshot node must be a mapping")
        record = item.get("record")
        if not isinstance(record, MemoryRecord):
            raise TypeError("snapshot node record must be MemoryRecord")
        if record.role_id != role_id or record.scope_id != scope_id:
            raise ValueError("snapshot node crossed its authorization boundary")
        if record.memory_id in node_ids:
            raise ValueError("snapshot contains duplicate node ids")
        node_ids.add(record.memory_id)

        retention = item.get("retention")
        retention_score = item.get("retention_score")
        dormant = item.get("dormant")
        occurred_at = item.get("occurred_at")
        if retention not in {"short", "mid", "long"}:
            raise ValueError("invalid retention")
        if retention_score is not None:
            retention_score = _unit_number(retention_score, "retention_score")
        if type(dormant) is not bool:
            raise TypeError("dormant must be a boolean")
        occurred_at = normalize_timestamp(occurred_at, field_name="occurred_at")

        importance = _unit_number(record.importance, "importance")
        confidence = _unit_number(record.confidence, "confidence")
        visual_kind = _VISUAL_KIND[record.layer]
        x, y, z = _coordinates(
            role_id=role_id,
            scope_id=scope_id,
            memory_id=record.memory_id,
            visual_kind=visual_kind,
        )
        glow = min(1.0, max(0.0, 0.8 * importance + 0.2 * confidence))
        if dormant:
            glow *= 0.35
        drilldown = "evidence" if record.layer is MemoryLayer.EPISODIC else (
            "trace" if record.layer is MemoryLayer.SEMANTIC else "none"
        )
        nodes.append({
            "id": record.memory_id,
            "layer": record.layer.value,
            "visual_kind": visual_kind,
            "x": x,
            "y": y,
            "z": z,
            "glow_weight": glow,
            "importance": importance,
            "confidence": confidence,
            "retention_score": retention_score,
            "retention": retention,
            "dormant": dormant,
            "entity_ids": list(record.entity_ids),
            "occurred_at": occurred_at,
            "label": _WHITESPACE.sub(" ", record.content).strip()[:160],
            "drilldown": drilldown,
        })

    edge_keys: set[tuple[str, str, str]] = set()
    for item in raw_edges:
        if not isinstance(item, (tuple, list)) or len(item) != 3:
            raise TypeError("snapshot edge must contain kind, source, and target")
        kind, source, target = item
        if kind not in {"consolidation", "promotion", "extraction"}:
            raise ValueError("invalid edge kind")
        if not all(isinstance(value, str) and value for value in (source, target)):
            raise ValueError("edge endpoints must be non-empty strings")
        if source == target or source not in node_ids or target not in node_ids:
            continue
        edge_keys.add((kind, source, target))

    ordered_edges = sorted(edge_keys)
    edge_total_estimate = len(ordered_edges)
    edges = [{
        "id": _edge_id(kind, source, target),
        "kind": kind,
        "source": source,
        "target": target,
    } for kind, source, target in ordered_edges[:edge_limit]]
    return {
        "nodes": nodes,
        "edges": edges,
        "total_estimate": total_estimate,
        "truncated": total_estimate > len(nodes),
        "edge_total_estimate": edge_total_estimate,
        "edges_truncated": edge_total_estimate > len(edges),
        "layout": {
            "version": LAYOUT_VERSION,
            "semantic_proximity": False,
        },
    }


def _coordinates(*, role_id: str, scope_id: str, memory_id: str, visual_kind: str) -> tuple[float, float, float]:
    digest = hashlib.sha256(
        f"{LAYOUT_VERSION}|{role_id}|{scope_id}|{memory_id}".encode("utf-8")
    ).digest()
    denominator = float(1 << 64)
    longitude_fraction = int.from_bytes(digest[0:8], "big") / denominator
    z_direction = 2.0 * (int.from_bytes(digest[8:16], "big") / denominator) - 1.0
    radius_fraction = int.from_bytes(digest[16:24], "big") / denominator
    theta = 2.0 * math.pi * longitude_fraction
    planar = math.sqrt(max(0.0, 1.0 - z_direction * z_direction))
    radius_min, radius_max = _RADII[visual_kind]
    radius = radius_min + (radius_max - radius_min) * radius_fraction
    return (
        radius * planar * math.cos(theta),
        radius * planar * math.sin(theta),
        radius * z_direction,
    )


def _edge_id(kind: str, source: str, target: str) -> str:
    material = json.dumps(
        [kind, source, target],
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")
    return "edge_" + hashlib.sha256(material).hexdigest()[:32]


def _unit_number(value: Any, field_name: str) -> float:
    if isinstance(value, bool):
        raise TypeError(f"{field_name} must be numeric")
    result = float(value)
    if not math.isfinite(result) or not 0.0 <= result <= 1.0:
        raise ValueError(f"{field_name} must be finite and between 0 and 1")
    return result
