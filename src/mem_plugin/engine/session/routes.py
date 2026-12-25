"""L1 links are views over current, visible card versions, never identity claims."""

from collections import Counter
from dataclasses import replace

from mem_plugin.engine.models import Connection, SearchHit
from mem_plugin.engine.session.cards import source
from mem_plugin.engine.session.grounding import matches_type, mentions, normalize


def typed_hits(query, hits):
    text = normalize(query)

    def incompatible(node):
        if not node.source_ref.get("session_id"):
            return False
        tags = node.attributes.get("entities")
        if not isinstance(tags, list):
            return False
        return any(
            isinstance(t, dict)
            and isinstance(t.get("name"), str)
            and isinstance(t.get("type"), str)
            and mentions(text, t["name"])
            and not matches_type(text, t["type"], t["name"])
            for t in tags
        )

    return [hit for hit in hits if not incompatible(hit.node)]


def route(cards, query, filters, limit):
    text = normalize(query)
    if limit < 2 or len(text) < 2:
        return (), []
    names = cards.names(text, filters)
    if len(names) > 16:
        return (), []
    matches = [
        (kind, name)
        for kind, name in names
        if mentions(text, name) and matches_type(text, kind, name)
    ]
    if len(matches) != 1:
        return (), []
    kind, name = matches[0]
    counts = Counter()
    entries = []
    for node in cards.members(kind, name, filters):
        sid = node.source_ref["session_id"]
        counts[sid] += 1
        entries.append((counts[sid], node))
    if len(counts) < 2:
        return (), []
    entries.sort(key=lambda row: row[0])
    members = [node for _, node in entries[: min(3, limit)]]
    return (Connection(kind, name, tuple(map(source, members))),), members


def include(hits, members, channel, limit):
    """Keep a direct hit if there is room for it and the complete evidence set."""
    by_id = {hit.node.id: hit for hit in hits}
    selected = []
    for node in members:
        hit = by_id.get(node.id, SearchHit(node, 0, ()))
        by_id[node.id] = replace(hit, node=node, channels=(*hit.channels, channel))
        selected.append(node.id)
    if hits and len(selected) < limit:
        selected.insert(0, hits[0].node.id)
    return [by_id[key] for key in dict.fromkeys([*selected, *by_id])][:limit]
