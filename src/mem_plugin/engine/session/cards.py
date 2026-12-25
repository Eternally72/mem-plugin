"""L0 admission. Unattributed notes stay usable, but can never imply a new session."""

import hashlib

from mem_plugin.engine.errors import InvalidMemoryInput
from mem_plugin.engine.models import CardSource, MemoryNode, Scope
from mem_plugin.engine.policies import structured_fields
from mem_plugin.engine.session.grounding import (
    enduring_change,
    entity_tags,
    normalize,
    personal_signal,
    scoped_signal,
    sensitive,
    tentative_quote,
)


def identifier(value, field):
    if (
        not isinstance(value, str)
        or not value.strip()
        or len(value) > 160
        or not value.isprintable()
        or value.strip() != value
        or sensitive(value)
    ):
        raise InvalidMemoryInput(f"invalid {field}")
    return value


def source(node: MemoryNode) -> CardSource:
    return CardSource(
        node.id,
        node.version,
        node.source_ref.get("session_id", ""),
        node.occurred_at,
        node.created_at,
    )


def signal_text(value):
    if (
        not isinstance(value, str)
        or value.count("=") != 1
        or not value.isprintable()
        or sensitive(value)
    ):
        raise InvalidMemoryInput("expected a single preference key=value")
    key, choice = (part.strip() for part in value.split("="))
    if not (1 <= len(key) <= 40 and 1 <= len(choice) <= 80):
        raise InvalidMemoryInput("invalid preference key or value")
    return f"{key}={choice}"


def prepare_card(content, attributes, ref, memory_type, *, evidence=None, preference_scope=None):
    """Ground all labels in complete, non-hypothetical source spans before indexing."""
    if "session_id" not in ref:
        return
    identifier(ref["session_id"], "session_id")
    if "turn_id" in ref:
        turn = ref["turn_id"]
        identifier(str(turn) if type(turn) is int else turn, "turn_id")
    if "title" in attributes:
        title = identifier(attributes["title"], "title")
        aliases = attributes.get("aliases", [])
        if isinstance(aliases, list) and title not in aliases:
            attributes["aliases"] = [title, *aliases]
    if evidence is None:
        evidence = [] if tentative_quote(content, content) else [(content, content)]
    if "entities" in attributes:
        tags = entity_tags(attributes["entities"], (quote for quote, _ in evidence))
        attributes["entities"] = [{"type": kind, "name": name} for kind, name in tags]
    signal = attributes.pop("signal", None)
    attributes.pop("signal_evidence", None)
    attributes.pop("signal_updated", None)
    if signal and memory_type == "preference":
        checked = signal_text(signal)
        for quote, original in evidence:
            if personal_signal(checked, memory_type, quote, original):
                grounded = scoped_signal(checked, quote, preference_scope)
                if grounded:
                    attributes["signal"] = grounded
                    if enduring_change(quote, grounded):
                        attributes["signal_updated"] = True
                    # Different context attached to the same choice cannot manufacture support.
                    text = normalize(" ".join(quote.split()))
                    attributes["signal_evidence"] = hashlib.sha256(text.encode()).hexdigest()
                break
    structured_fields(attributes)


def index_card(uow, node, origin="note"):
    session = node.source_ref.get("session_id")
    if session is None and origin != "declared":
        return
    signal = node.attributes.get("signal", "") if node.scope == Scope.AGENT_PRIVATE else ""
    tags = tuple((tag["type"], tag["name"]) for tag in node.attributes.get("entities", ()))
    uow.cards.add(node, session or "", tags, signal, origin)
