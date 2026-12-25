"""Lepus L2 views over current L0 evidence. No summary or model is consulted."""

import hashlib
import re
from collections import defaultdict
from dataclasses import replace
from itertools import batched

from mem_plugin.engine.errors import InvalidMemoryInput, MemoryConflict
from mem_plugin.engine.models import Profile, SearchFilters
from mem_plugin.engine.session.cards import source
from mem_plugin.engine.session.grounding import normalize

_PRIORITY = {"declared": 3, "confirmed": 2, "updated": 1, "supported": 1}
_STYLE = {
    "回答语言",
    "常用语言",
    "回复语言",
    "语言",
    "答复格式",
    "回答格式",
    "response language",
    "response format",
}


def claim(signal):
    return hashlib.sha256(normalize(signal).encode()).hexdigest()


def _profile(signal, status, nodes, conflict=""):
    sources = tuple(map(source, nodes))
    versions = " ".join(f"{s.id}/{s.version}" for s in sources)
    key = hashlib.sha256(f"{signal}\0{status}\0{versions}".encode()).hexdigest()[:20]
    return Profile(key, signal, status, sources, conflict)


def _pair(nodes):
    # Distinct sessions AND statements. If the newest row can't be part of a pair,
    # a different statement from its session can pair with its copy in another.
    if len(nodes) < 2:
        return ()
    first = nodes[0]
    other_text = other_session = None
    initial = first.attributes["signal_evidence"]
    for node in nodes[1:]:
        new_text = node.attributes["signal_evidence"] != initial
        new_session = source(node).session_id != source(first).session_id
        if new_session and new_text:
            return (first, node)
        if new_text and other_text is None:
            other_text = node
        if new_session and other_session is None:
            other_session = node
    return (other_text, other_session) if other_text and other_session else ()


def _candidate(signal, entries, latest, decision):
    status, binding = decision
    nodes = [node for node, _ in entries]
    if status == "confirmed":
        approved = {item for item in binding.split()}
        pair = _pair([n for n in nodes if f"{n.id}/{n.version}" in approved])
        if len(pair) == 2:
            return _profile(signal, "confirmed", pair)
    trusted = [n for n, origin in entries if origin == "user"]
    pair = _pair(trusted) if trusted else ()
    if pair:
        state = "supported"
    elif trusted and trusted[0].attributes.get("signal_updated"):
        pair = (trusted[0],)
        state = "updated"
    else:
        pair = _pair(nodes)
        state = "inferred"
    if not pair:
        return None
    if status == "rejected":
        return _profile(signal, "rejected", pair)
    conflict = ""
    if state in {"supported", "updated"} and normalize(signal) != latest:
        conflict = "conflicting_evidence"
    return _profile(signal, state, pair, conflict)


def resolve(cards, at, user_text=""):
    """Authorization, lifecycle and as-of are applied before computing any claims."""
    manual = {
        normalize(m[1])
        for line in user_text.splitlines()
        if (m := re.fullmatch(r"\s*(?:[-*+]\s+)?([^=：:]{1,40})[=：:]\s*\S.*", line))
    }
    declarations = {}
    groups = defaultdict(list)
    latest = {}
    decisions = cards.decisions()
    for node, origin, signal in cards.signals(SearchFilters(as_of=at, level=0)):
        key = normalize(signal).partition("=")[0]
        if origin == "declared":
            declarations.setdefault(key, _profile(signal, "declared", [node]))
        else:
            if origin == "user":
                latest.setdefault(key, normalize(signal))
            groups[normalize(signal)].append((node, origin))
    claims = list(declarations.values())
    for value, entries in groups.items():
        key = value.partition("=")[0]
        signal = entries[0][0].attributes["signal"]
        item = _candidate(signal, entries, latest.get(key), decisions.get(claim(value), ("", "")))
        if item:
            claims.append(item)
    winners = defaultdict(list)
    for item in claims:
        if item.active:
            key = normalize(item.signal).partition("=")[0]
            if not winners[key] or _PRIORITY[item.status] > _PRIORITY[winners[key][0].status]:
                winners[key] = [item]
            elif _PRIORITY[item.status] == _PRIORITY[winners[key][0].status]:
                winners[key].append(item)
    result = []
    for item in claims:
        key = normalize(item.signal).partition("=")[0]
        if key in manual:
            item = replace(item, conflict="handwritten")
        elif item.active and winners[key] != [item]:
            item = replace(item, conflict="higher_priority_or_conflict")
        result.append(item)
    return tuple(result)


def review(cards, at, profile_id, action):
    if action not in ("confirm", "reject"):
        raise InvalidMemoryInput("profile review must confirm or reject")
    item = next((p for p in resolve(cards, at) if p.id == profile_id), None)
    if not item or item.status == "declared":
        raise MemoryConflict("profile version changed or is not reviewable")
    if action == "confirm" and len(item.sources) < 2:
        raise InvalidMemoryInput("confirmation requires independent sources")
    binding = " ".join(f"{s.id}/{s.version}" for s in item.sources)
    cards.review(claim(item.signal), "confirmed" if action == "confirm" else "rejected", binding)


def _applies(item, text, explicit):
    key = normalize(item.signal).partition("=")[0]
    if item.status == "declared" and key in _STYLE:
        return True
    if text.strip(" ?？") == key:
        return True
    if key in text and (
        explicit or item.status == "declared" or re.search(r"我|\b(?:my|i)\b", text)
    ):
        return True
    return bool(
        re.fullmatch(
            r"(?:我的|我有哪些)?(?:长期|个人)*偏好(?:有哪些)?[?？]?|"
            r"what are my preferences[?]?",
            text,
        )
    )


def selected(uow, query, filters, limit, user_text, explicit):
    text = normalize(query)
    candidates = (
        item
        for item in resolve(uow.cards, filters.as_of, user_text)
        if item.active and len(item.sources) <= limit and _applies(item, text, explicit)
    )
    profiles = []
    members = []
    for chunk in batched(candidates, 32):
        ids = tuple(s.id for item in chunk for s in item.sources)
        visible = {(n.id, n.version): n for n in uow.nodes.eligible(ids, filters)}
        for item in chunk:
            nodes = [visible.get((s.id, s.version)) for s in item.sources]
            if all(nodes) and len(members) + len(nodes) <= limit:
                members.extend(nodes)
                profiles.append(item)
                if len(profiles) == 5 or len(members) == limit:
                    return tuple(profiles), members
    return tuple(profiles), members
