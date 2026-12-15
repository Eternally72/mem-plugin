"""Assemble current evidence without persisting a second copy of the facts."""

import json
import unicodedata
from collections.abc import Iterable
from dataclasses import replace

from mem_plugin.engine.models import EvidenceGroup, MemoryNode, SearchHit


def normalized(content: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", content).casefold().split())


def origin(node: MemoryNode) -> str | None:
    ref = node.source_ref
    for key in ("turn_id", "event_id", "job_id", "source_id", "submission_hash"):
        value = ref.get(key)
        if type(value) in (int, str) and str(value).strip():
            return json.dumps([key, ref.get("session_id"), value], sort_keys=True)
    return None


def independent(
    notes: Iterable[MemoryNode], limit: int, *, require_origin: bool = True
) -> list[MemoryNode]:
    """Bipartite matching: each normalized statement and each source count once."""
    options = {}
    selected = {}
    for node in notes:
        source = origin(node)
        if source is None and require_origin:
            continue
        options.setdefault(normalized(node.content), {}).setdefault(source or str(node.id), node)

    def assign(statement, visited):
        for source in options[statement]:
            if source in visited:
                continue
            visited.add(source)
            if source not in selected or assign(selected[source], visited):
                selected[source] = statement
                return True
        return False

    for statement in options:
        if assign(statement, set()) and len(selected) >= limit:
            break
    return [options[text][source] for source, text in selected.items()]


def choose_group(matches):
    groups = {}
    for level, label, node in matches:
        # Do not promote private observations into shared conclusions.
        key = (level, label, node.scope, node.domain)
        groups.setdefault(key, []).append(node)
    for (level, label, _, _), nodes in groups.items():
        members = independent(nodes, 8, require_origin=level >= 2)
        if len(members) >= 2:
            return EvidenceGroup(level, label, tuple(n.id for n in members)), members
    return None, []


def include_group(hits, group, members, k):
    if not group:
        return hits
    by_id = {h.node.id: h for h in hits}
    channel = "domain" if group.level == 2 else "topic"
    for rank, node in enumerate(members, 1):
        hit = by_id.get(node.id, SearchHit(node, 0, ()))
        by_id[node.id] = replace(
            hit,
            score=hit.score + 0.5 / (k + rank),
            channels=(*hit.channels, channel),
            channel_scores={**hit.channel_scores, channel: float(rank)},
        )
    # Reserve the best direct result. Keep group evidence together within the caller's budget.
    order = [h.node.id for h in hits[:1]] + list(group.source_ids) + list(by_id)
    return [by_id[key] for key in dict.fromkeys(order)]


def distinct(hits: list[SearchHit], sources) -> list[SearchHit]:
    seen = set()
    covered = set()
    result = []
    for hit in hits:
        key = normalized(hit.node.content)
        ids = sources.get(hit.node.id, (hit.node.id,))
        if key not in seen and covered.isdisjoint(ids):
            covered.update(ids)
            seen.add(key)
            result.append(hit)
    return result


def current_sources(uow, nodes: Iterable[MemoryNode], at):
    """Share the same evidence gate for ID reads, literal search and hybrid recall."""
    levels = {node.id: node.level for node in nodes if node.level}
    if not levels:
        return {}
    sources = uow.versions.current_evidence(tuple(levels), at)
    return {
        key: tuple(n.id for n in leaves)
        for key, leaves in sources.items()
        if levels[key] != 3 or len(independent(leaves, 2)) == 2
    }


_HALF_LIFE = {
    "temporary_plan": 30,
    "short_term_state": 30,
    "plan": 30,
    "fact": 180,
    "decision": 365,
    "constraint": 365,
    "preference": 365,
    "habit": 730,
}
_IMPORTANCE = {"constraint": 0.7, "decision": 0.65, "preference": 0.6}


def rank_current(hits, at, query):
    """Use existing ratings as read-only signals. Do not decay confidence a second time."""
    result = []
    for hit in hits:
        node = hit.node
        importance = (
            node.importance
            if node.importance is not None
            else _IMPORTANCE.get(node.memory_type, 0.5)
        )
        confidence = node.confidence if node.confidence is not None else 0.5
        half_life = _HALF_LIFE.get(node.memory_type)
        freshness = 1.0
        if half_life and node.level == 0:
            anchor = max(
                node.last_confirmed_at or node.created_at, node.valid_from or node.created_at
            )
            days = max(0, (at - anchor).total_seconds() / 86400)
            freshness = 2 ** (-days / half_life)
        factor = 1 + 0.3 * (importance - 0.5) + 0.2 * (confidence - 0.5) - 0.35 * (1 - freshness)
        warnings = []
        if freshness <= 0.25:
            warnings.append("long_unconfirmed")
        if confidence < 0.4:
            warnings.append("low_confidence")
        if node.needs_review:
            warnings.append("review_due")
        result.append(
            replace(
                hit,
                score=hit.score * factor,
                channel_scores={**hit.channel_scores, "lifecycle": factor},
                review_reasons=tuple(warnings),
            )
        )

    def priority(hit):
        aliases = hit.node.attributes.get("aliases")
        exact = isinstance(aliases, list) and any(
            isinstance(name, str) and normalized(name) == normalized(query) for name in aliases
        )
        return not exact, -hit.score

    ranked = sorted(result, key=priority)
    # Graph- or label-only results may add context but cannot displace every direct hit.
    for index, hit in enumerate(ranked):
        if "lexical" in hit.channels or "vector" in hit.channels:
            ranked.insert(0, ranked.pop(index))
            break
    return ranked
