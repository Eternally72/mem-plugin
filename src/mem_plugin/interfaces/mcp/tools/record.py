"""Save explicit facts through the shared NoteAPI."""

from datetime import datetime

from fastmcp import FastMCP
from fastmcp.exceptions import ToolError

from mem_plugin.engine.api import NoteAPI
from mem_plugin.engine.errors import MemoryError
from mem_plugin.engine.models import Scope
from mem_plugin.interfaces.mcp.context import ToolIdentity
from mem_plugin.interfaces.mcp.schemas import MemoryResponse


def register(server: FastMCP, memory: NoteAPI, identity: ToolIdentity) -> None:
    @server.tool(name="memory.record")
    def memory_record(
        content: str,
        namespace: str | None = None,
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
        related_ids: list[str] | None = None,
        session_id: str | None = None,
        turn_id: str | None = None,
    ) -> MemoryResponse:
        """Record one contextual L0 card. Preserve the source, time, plan and qualifications.

        Use the actual session_id and turn_id supplied by the host. Omit unknown IDs.
        Use attributes.title and attributes.entities, e.g. [{"type":"project","name":"Atlas"}].
        Types are project, person, place, organization and work. Only name literal entities.
        For an exact first-person preference use memory_type=preference and attributes.signal
        as key=value. An agent cannot declare or approve a preference.
        Keep research notes concise. Separate observed results from decisions and hypotheses.
        """
        try:
            source_ref = dict(source_ref or {})
            for key, value in (("session_id", session_id), ("turn_id", turn_id)):
                if value is not None:
                    if key in source_ref and source_ref[key] != value:
                        raise ToolError(f"invalid_input: conflicting {key}")
                    source_ref[key] = value
            node = memory.record(
                identity.access(namespace),
                content,
                scope=scope,
                domain=domain,
                memory_type=memory_type,
                idempotency_key=idempotency_key,
                attributes=attributes,
                domain_payload=domain_payload,
                source_ref=source_ref,
                occurred_at=occurred_at,
                valid_from=valid_from,
                valid_until=valid_until,
                expires_at=expires_at,
                related_ids=related_ids,
            )
            return MemoryResponse.from_memory(node)
        except MemoryError as exc:
            raise ToolError(f"{exc.code}: {exc}") from exc
