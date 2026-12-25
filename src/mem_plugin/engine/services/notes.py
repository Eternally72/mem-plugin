"""Explicit node writes and graph/version rules, independent of database and transport."""

import hashlib
import json
from dataclasses import replace
from datetime import UTC, datetime
from uuid import UUID, uuid4

from mem_plugin.engine.errors import (
    ArchiveError,
    InvalidMemoryInput,
    MemoryAccessDenied,
    MemoryConflict,
    MemoryNotFound,
)
from mem_plugin.engine.models import (
    AccessContext,
    FeedbackResult,
    MemoryNode,
    MemoryTask,
    MemoryVersion,
    RecallResult,
    Scope,
    SearchFilters,
    SemanticRelation,
)
from mem_plugin.engine.policies import note_text, structured_fields
from mem_plugin.engine.ports import UnitOfWork, UnitOfWorkFactory
from mem_plugin.engine.services.derived import can_derive, persist_derived
from mem_plugin.engine.services.evidence import current_sources
from mem_plugin.engine.services.forget import forget_in_transaction
from mem_plugin.engine.services.graph import refresh_contexts
from mem_plugin.engine.services.retrieval import RetrievalService
from mem_plugin.engine.services.tasks import dirty
from mem_plugin.engine.session.capture import batch
from mem_plugin.engine.session.cards import index_card, prepare_card, signal_text
from mem_plugin.engine.session.profiles import resolve, review
from mem_plugin.observability.models import AuditEvent, TraceContext
from mem_plugin.observability.tracing import Tracer


def _identifier(value: UUID | str) -> UUID:
    try:
        return UUID(str(value))
    except ValueError as exc:
        raise InvalidMemoryInput("invalid memory ID") from exc


class NoteService:
    def __init__(
        self,
        uow_factory: UnitOfWorkFactory,
        tracer: Tracer,
        *,
        retrieval: RetrievalService | None = None,
        max_note_characters: int = 16000,
        consolidation_enabled: bool = False,
        extractor=None,
        lifecycle=None,
    ):
        self._uow = uow_factory
        self._tracer = tracer
        self._retrieval = retrieval or RetrievalService(uow_factory, tracer)
        self._extractor = extractor
        self._session = self._retrieval.session
        self._max_note_characters = max_note_characters
        self._consolidation_enabled = consolidation_enabled
        self._lifecycle = lifecycle

    def _get(self, uow: UnitOfWork, node_id: UUID | str, *, lock: bool = False) -> MemoryNode:
        node = uow.nodes.get(_identifier(node_id), lock=lock)
        if node is None or (self._session and node.level):
            raise MemoryNotFound("memory not found in access scope")
        return node

    def _effects(
        self,
        uow: UnitOfWork,
        node: MemoryNode,
        trace: TraceContext,
        action: str,
        old_version: int | None = None,
    ) -> None:
        uow.audit.append(
            AuditEvent(
                uuid4(),
                node.id,
                node.agent_id,
                action,
                old_version,
                node.version,
                action,
                trace.trace_id,
            )
        )
        if node.embedding_status == "ready":
            return
        uow.outbox.append(
            MemoryTask(
                uuid4(),
                node.id,
                node.version,
                hashlib.sha256(node.content.encode()).hexdigest(),
                trace.trace_id,
                trace.span_id,
            )
        )

    def record(
        self,
        access: AccessContext,
        content: str,
        *,
        scope: Scope = Scope.AGENT_PRIVATE,
        domain: str = "general",
        memory_type: str = "event",
        idempotency_key: str | None = None,
        attributes: dict[str, object] | None = None,
        domain_payload: dict[str, object] | None = None,
        source_ref: dict[str, object] | None = None,
        occurred_at: datetime | None = None,
        valid_from: datetime | None = None,
        valid_until: datetime | None = None,
        expires_at: datetime | None = None,
        related_ids: list[UUID | str] | None = None,
    ) -> MemoryNode:
        with self._tracer.span(
            "record", access.user_id, access.namespace, access.agent_id
        ) as trace:
            content = note_text(content, self._max_note_characters)
            if idempotency_key is not None and (
                not isinstance(idempotency_key, str) or not idempotency_key.strip()
            ):
                raise InvalidMemoryInput("idempotency key must not be blank")
            try:
                scope = Scope(scope)
            except ValueError as exc:
                raise InvalidMemoryInput("invalid scope") from exc
            if scope == Scope.DOMAIN_SHARED and domain not in access.domains:
                raise MemoryAccessDenied("domain is not authorized")
            payload = {
                "content": content.strip(),
                "scope": str(scope),
                "domain": domain,
                "memory_type": memory_type,
            }
            if related_ids is not None and (
                not isinstance(related_ids, list) or len(related_ids) > 8
            ):
                raise InvalidMemoryInput("related_ids must contain at most 8 memory IDs")
            targets = sorted({_identifier(value) for value in related_ids or []})
            if targets:
                payload["related_ids"] = [str(value) for value in targets]
            extra = {
                "attributes": structured_fields(attributes),
                "domain_payload": structured_fields(domain_payload),
                "source_ref": structured_fields(source_ref),
            }
            dates = {
                "occurred_at": occurred_at,
                "valid_from": valid_from,
                "valid_until": valid_until,
                "expires_at": expires_at,
            }
            for value in dates.values():
                if value is not None and (
                    not isinstance(value, datetime) or value.utcoffset() is None
                ):
                    raise InvalidMemoryInput("timestamps must include a timezone")
            payload.update({key: value for key, value in extra.items() if value})
            payload.update(
                {key: value.isoformat() for key, value in dates.items() if value is not None}
            )
            digest = hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()
            if self._session:
                prepare_card(content, extra["attributes"], extra["source_ref"], memory_type)
            node = MemoryNode(
                user_id=access.user_id,
                agent_id=access.agent_id,
                namespace=access.namespace,
                content=content.strip(),
                scope=scope,
                domain=domain,
                memory_type=memory_type,
                idempotency_key=idempotency_key,
                request_hash=digest,
                **extra,
                **dates,
            )
            with self._uow(access) as uow:
                if targets:
                    uow.graph.lock_scope()
                saved = uow.nodes.insert(node)
                if saved.request_hash != digest:
                    raise MemoryConflict("idempotency key was used for different input")
                if saved.id == node.id:
                    if self._session:
                        index_card(uow, saved)
                    for target_id in targets:
                        target = self._get(uow, target_id)
                        if target.level or target.lifecycle_status != "active":
                            raise InvalidMemoryInput("related_ids require active atomic memories")
                        uow.graph.semantic(saved, target, "related_event")
                    self._effects(uow, saved, trace, "created")
                uow.commit()
                return saved

    def _require_session(self):
        if not self._session:
            raise InvalidMemoryInput("session architecture is disabled")

    def profiles(self, access, *, user_text=""):
        self._require_session()
        with self._uow(access) as uow:
            uow.read_snapshot()
            return resolve(uow.cards, datetime.now(UTC), user_text)

    def review_profile(self, access, profile_id, action):
        self._require_session()
        with self._uow(access) as uow:
            uow.graph.lock_scope()
            review(uow.cards, datetime.now(UTC), profile_id, action)
            uow.commit()

    def declare(self, access, signal):
        self._require_session()
        signal = signal_text(signal)
        node = MemoryNode(
            user_id=access.user_id,
            agent_id=access.agent_id,
            namespace=access.namespace,
            content=signal,
            valid_from=datetime.now(UTC),
            memory_type="preference",
            attributes={"signal": signal},
        )
        return self._save_cards(access, [node], "declared")[0]

    def consolidate(self, access, session_id, turns, *, episodes=None):
        """Import completed user turns via a trusted host, never a model-facing tool."""
        self._require_session()
        # Model I/O and source validation precede the write transaction.
        nodes = batch(
            access, session_id, turns, episodes, self._extractor, self._max_note_characters
        )
        return self._save_cards(access, nodes, "user")

    def _save_cards(self, access, nodes, origin):
        saved = []
        with self._tracer.span(
            "session.save", access.user_id, access.namespace, access.agent_id
        ) as trace:
            with self._uow(access) as uow:
                uow.graph.lock_scope()
                for node in nodes:
                    result = uow.nodes.insert(node)
                    if result.request_hash != node.request_hash:
                        raise MemoryConflict("source already belongs to a different card")
                    if result.id == node.id:
                        index_card(uow, node, origin)
                        self._effects(uow, node, trace, "created")
                    saved.append(result)
                uow.commit()
        return tuple(saved)

    def get(self, access: AccessContext, node_id: UUID | str) -> MemoryNode:
        with self._tracer.span("get", access.user_id, access.namespace, access.agent_id):
            with self._uow(access) as uow:
                node = self._get(uow, node_id)
                if node.level == 3:
                    now = datetime.now(UTC)
                    if not uow.nodes.eligible(
                        (node.id,), SearchFilters(as_of=now)
                    ) or not current_sources(uow, [node], now):
                        raise MemoryAccessDenied(
                            "profile requires current evidence and local approval"
                        )
                return node

    def search(self, access: AccessContext, query: str, limit: int = 20) -> list[MemoryNode]:
        with self._tracer.span("search", access.user_id, access.namespace, access.agent_id):
            if not isinstance(query, str) or not query.strip():
                raise InvalidMemoryInput("query must not be blank")
            if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 100:
                raise InvalidMemoryInput("limit must be 1..100")
            with self._uow(access) as uow:
                now = datetime.now(UTC)
                nodes = uow.nodes.search(
                    query.strip(),
                    limit,
                    SearchFilters(as_of=now, level=0 if self._session else None),
                )
                sources = current_sources(uow, nodes, now)
                return [n for n in nodes if not n.level or n.id in sources]

    def recall(
        self,
        access: AccessContext,
        query: str,
        limit: int = 20,
        filters: SearchFilters | None = None,
        mode: str = "hybrid",
        *,
        user_text="",
    ) -> RecallResult:
        return self._retrieval.recall(access, query, limit, filters, mode, user_text=user_text)

    def relations(self, access: AccessContext, node_id: UUID | str) -> tuple[SemanticRelation, ...]:
        with self._tracer.span("relations", access.user_id, access.namespace, access.agent_id):
            with self._uow(access) as uow:
                node = self._get(uow, node_id)
                return uow.graph.relations(node.id)

    def archive(self, access, node_id, *, repair=False):
        if self._lifecycle is None:
            raise ArchiveError("archive storage is not configured")
        if self._session:
            self.get(access, node_id)
        return self._lifecycle.archive(access, node_id, repair=repair)

    def restore(self, access, node_id):
        if self._lifecycle is None:
            raise ArchiveError("archive storage is not configured")
        if self._session:
            self.get(access, node_id)
        return self._lifecycle.restore(access, node_id)

    def _require_legacy(self):
        if self._session:
            raise InvalidMemoryInput("this operation requires legacy memory")

    def pending_profiles(self, access: AccessContext) -> list[MemoryNode]:
        self._require_legacy()
        with self._uow(access) as uow:
            return uow.nodes.pending_profiles()

    def feedback(
        self,
        access: AccessContext,
        node_id: UUID | str,
        action: str,
        content: str | None = None,
        idempotency_key: str | None = None,
        *,
        expected_version: int | None = None,
    ) -> FeedbackResult:
        with self._tracer.span(
            "feedback", access.user_id, access.namespace, access.agent_id
        ) as trace:
            if action not in {"confirm", "reject", "correct"}:
                raise InvalidMemoryInput("feedback action must be confirm, reject or correct")
            if action == "correct" and (not isinstance(content, str) or not content.strip()):
                raise InvalidMemoryInput("correction content must not be blank")
            if action == "correct":
                content = note_text(content, self._max_note_characters)
            if action != "correct" and content is not None:
                raise InvalidMemoryInput("content is only accepted for a correction")
            if idempotency_key is not None and (
                not isinstance(idempotency_key, str) or not idempotency_key.strip()
            ):
                raise InvalidMemoryInput("idempotency key must not be blank")
            with self._uow(access) as uow:
                uow.graph.lock_scope()
                old = self._get(uow, node_id, lock=True)
                if expected_version is not None and (
                    old.level != 3
                    or type(expected_version) is not int
                    or old.version != expected_version
                ):
                    raise MemoryConflict("profile version changed")
                if old.level == 3:
                    if expected_version is None:
                        raise MemoryAccessDenied(
                            "review inferred profiles locally with profile-review"
                        )
                    if (
                        old.lifecycle_status != "active"
                        or old.is_dirty
                        or (
                            old.last_confirmed_at
                            and old.last_confirmed_at >= old.updated_at
                            and not old.needs_review
                        )
                    ):
                        raise MemoryConflict("profile is no longer pending")
                    if action == "confirm" and not current_sources(uow, [old], datetime.now(UTC)):
                        raise MemoryConflict("profile needs two independent, current sources")
                    if action == "reject":
                        uow.consolidation.suppress(old.id)
                replacement = None
                if action == "confirm":
                    uow.nodes.confirm(old.id)
                else:
                    if action == "correct":
                        if old.level != 0:
                            raise InvalidMemoryInput(
                                "correct an original fact rather than overwriting a derived summary"
                            )
                        digest = hashlib.sha256(
                            json.dumps(
                                {"corrects": str(old.id), "content": content.strip()},
                                sort_keys=True,
                            ).encode()
                        ).hexdigest()
                        attributes = {
                            key: old.attributes[key]
                            for key in ("aliases", "topics")
                            if key in old.attributes
                        }
                        reference = old.source_ref
                        if self._session and "session_id" in old.source_ref:
                            # A replacement is no longer a verbatim quote of the previous turn.
                            reference = {
                                "session_id": old.source_ref["session_id"],
                                "corrects": str(old.id),
                            }
                            attributes = {"entities": old.attributes.get("entities", [])}
                            prepare_card(content, attributes, reference, old.memory_type)
                        candidate = MemoryNode(
                            user_id=access.user_id,
                            namespace=access.namespace,
                            agent_id=access.agent_id,
                            scope=old.scope,
                            domain=old.domain,
                            memory_type=old.memory_type,
                            source_ref=reference,
                            attributes=attributes,
                            content=content.strip(),
                            idempotency_key=idempotency_key,
                            request_hash=digest,
                        )
                        replacement = uow.nodes.insert(candidate)
                        if replacement.request_hash != digest:
                            raise MemoryConflict("idempotency key was used for different input")
                        if replacement.id != candidate.id:
                            return FeedbackResult(action, old, replacement)
                        if old.lifecycle_status != "active":
                            raise MemoryConflict(
                                "correction target is no longer active; read its replacement"
                            )
                        if self._session:
                            index_card(uow, replacement)
                        uow.graph.semantic(replacement, old, "supersedes")
                        if self._consolidation_enabled:
                            for parent in uow.graph.parents(old.id):
                                self._hierarchy(uow, replacement, parent)
                        self._effects(uow, replacement, trace, "created")
                    affected = uow.graph.ancestors((old.id,))
                    neighbors = uow.graph.context_neighbors(affected)
                    uow.nodes.invalidate(affected)
                    dirty(
                        uow, affected, access.agent_id, trace, schedule=self._consolidation_enabled
                    )
                    refresh_contexts(
                        uow,
                        tuple(set(neighbors) | set(affected)),
                        access.agent_id,
                        trace.trace_id,
                        schedule=self._consolidation_enabled,
                    )
                uow.audit.append(
                    AuditEvent(
                        uuid4(),
                        old.id,
                        access.agent_id,
                        {"confirm": "confirmed", "reject": "rejected", "correct": "corrected"}[
                            action
                        ],
                        old.version,
                        old.version,
                        action,
                        trace.trace_id,
                    )
                )
                current = self._get(uow, old.id)
                uow.commit()
                return FeedbackResult(action, current, replacement)

    def forget(self, access: AccessContext, node_id: UUID | str) -> bool:
        with self._tracer.span(
            "forget", access.user_id, access.namespace, access.agent_id
        ) as trace:
            with self._uow(access) as uow:
                uow.graph.lock_scope()
                try:
                    target = self._get(uow, node_id, lock=True)
                except MemoryNotFound:
                    return False
                forget_in_transaction(
                    uow,
                    target,
                    access,
                    trace,
                    purge=self._lifecycle.purge if self._lifecycle else None,
                    schedule=self._consolidation_enabled,
                )
                uow.commit()
                return True

    def forget_all(self, access: AccessContext) -> int:
        """Explicit operator use; never registered as an Agent tool. No database reset."""
        count = 0
        with self._tracer.span(
            "forget_all", access.user_id, access.namespace, access.agent_id
        ) as trace:
            while True:
                with self._uow(access) as uow:
                    uow.graph.lock_scope()
                    ids = uow.nodes.ids(100)
                    if not ids:
                        uow.cards.clear_reviews()
                        uow.commit()
                        break
                    for node_id in ids:
                        node = uow.nodes.get(node_id, lock=True)
                        if node is not None:
                            count += forget_in_transaction(
                                uow,
                                node,
                                access,
                                trace,
                                purge=self._lifecycle.purge if self._lifecycle else None,
                                schedule=False,
                                reason="explicit namespace cleanup",
                            )
                    uow.commit()
            trace.attributes["deleted_count"] = count
        return count

    def link_hierarchy(
        self, access: AccessContext, child_id: UUID | str, parent_id: UUID | str
    ) -> None:
        self._require_legacy()
        with self._tracer.span(
            "link_hierarchy", access.user_id, access.namespace, access.agent_id
        ) as trace:
            with self._uow(access) as uow:
                uow.graph.lock_scope()
                child, parent = self._get(uow, child_id), self._get(uow, parent_id)
                changed = self._hierarchy(uow, child, parent)
                if changed:
                    uow.audit.append(
                        AuditEvent(
                            uuid4(),
                            parent.id,
                            access.agent_id,
                            "linked",
                            None,
                            parent.version,
                            "member_of",
                            trace.trace_id,
                        )
                    )
                    if self._consolidation_enabled:
                        dirty(
                            uow,
                            uow.graph.ancestors((parent.id,)),
                            access.agent_id,
                            trace,
                            schedule=True,
                        )
                uow.commit()

    def _hierarchy(self, uow: UnitOfWork, child: MemoryNode, parent: MemoryNode) -> bool:
        if parent.level != child.level + 1:
            raise InvalidMemoryInput("hierarchy connects only adjacent ascending levels")
        if not can_derive(child, parent):
            raise MemoryAccessDenied("derived memory cannot widen source visibility")
        return uow.graph.hierarchy(child, parent)

    def link_semantic(
        self,
        access: AccessContext,
        source_id: UUID | str,
        target_id: UUID | str,
        relation: str = "semantic",
    ) -> None:
        if relation not in {
            "semantic",
            "same_entity",
            "temporal",
            "causal",
            "contradicts",
            "supersedes",
            "related_event",
        }:
            raise InvalidMemoryInput("invalid semantic relation")
        with self._tracer.span(
            "link_semantic", access.user_id, access.namespace, access.agent_id
        ) as trace:
            with self._uow(access) as uow:
                uow.graph.lock_scope()
                source, target = self._get(uow, source_id), self._get(uow, target_id)
                changed = uow.graph.semantic(source, target, relation)
                if changed:
                    uow.audit.append(
                        AuditEvent(
                            uuid4(),
                            source.id,
                            access.agent_id,
                            "linked",
                            None,
                            source.version,
                            relation,
                            trace.trace_id,
                        )
                    )
                uow.commit()

    def derive(
        self,
        access: AccessContext,
        content: str,
        level: int,
        source_ids: tuple[UUID, ...],
        *,
        scope: Scope = Scope.AGENT_PRIVATE,
        domain: str = "general",
    ) -> MemoryNode:
        self._require_legacy()
        with self._tracer.span(
            "derive", access.user_id, access.namespace, access.agent_id
        ) as trace:
            if isinstance(level, bool) or level not in (1, 2, 3):
                raise InvalidMemoryInput("derived level must be 1..3")
            node = MemoryNode(
                user_id=access.user_id,
                agent_id=access.agent_id,
                namespace=access.namespace,
                content=note_text(content, self._max_note_characters),
                level=level,
                scope=scope,
                domain=domain,
            )
            if node.scope == Scope.DOMAIN_SHARED and domain not in access.domains:
                raise MemoryAccessDenied("domain is not authorized")
            with self._uow(access) as uow:
                uow.graph.lock_scope()
                node = persist_derived(
                    uow,
                    node,
                    source_ids,
                    "initial derivation",
                    trace,
                    access.agent_id,
                    schedule=self._consolidation_enabled,
                )
                uow.commit()
                return node

    def publish(
        self,
        access: AccessContext,
        node_id: UUID | str,
        expected_version: int,
        content: str,
        source_ids: tuple[UUID, ...],
        reason: str,
    ) -> MemoryNode:
        self._require_legacy()
        with self._tracer.span(
            "publish", access.user_id, access.namespace, access.agent_id
        ) as trace:
            if (
                isinstance(expected_version, bool)
                or not isinstance(expected_version, int)
                or expected_version < 1
            ):
                raise InvalidMemoryInput("expected version must be a positive integer")
            with self._uow(access) as uow:
                uow.graph.lock_scope()
                old = self._get(uow, node_id, lock=True)
                if old.level == 0:
                    raise InvalidMemoryInput(
                        "atomic facts require an explicit correction, not overwrite"
                    )
                if old.lifecycle_status == "archived":
                    raise MemoryConflict("restore archived memory before publishing")
                if old.version != expected_version:
                    raise MemoryConflict("memory version changed")
                if not isinstance(reason, str) or not reason.strip():
                    raise InvalidMemoryInput("change reason is required")
                node = replace(
                    old,
                    content=note_text(content, self._max_note_characters),
                    version=old.version + 1,
                    updated_at=datetime.now(UTC),
                    embedding_status="pending",
                )
                node = persist_derived(
                    uow,
                    node,
                    source_ids,
                    reason,
                    trace,
                    access.agent_id,
                    old=old,
                    schedule=self._consolidation_enabled,
                )
                uow.commit()
                return node

    def version(self, access: AccessContext, node_id: UUID | str, version: int) -> MemoryVersion:
        self._require_legacy()
        with self._tracer.span("version", access.user_id, access.namespace, access.agent_id):
            with self._uow(access) as uow:
                node = self._get(uow, node_id)
                result = uow.versions.get(node.id, version)
                if result is None:
                    raise MemoryNotFound("memory version not found")
                for source in result.source_ids:
                    self._get(uow, source)
                return result
