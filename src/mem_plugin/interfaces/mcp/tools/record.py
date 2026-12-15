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
    ) -> MemoryResponse:
        """Save one independently usable fact, event or decision with its necessary context.

        Use one to three sentences per research note, usually at most 300 characters.
        Rewrite drafts over 400 characters before calling. Record formal results, research
        findings and decisions in separate calls. Keep each decision with its key reason,
        and group related metrics from one evaluation. Use source_ref for the evidence
        location and keep trade details and parameter sweeps in the research log.
        Use attributes.aliases for exact names, attributes.topics for topic labels,
        source_ref.turn_id for the original turn. Only link known related facts by related_ids.
        Record final results once observed. Embedding may be pending after the commit.
        """
        try:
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
