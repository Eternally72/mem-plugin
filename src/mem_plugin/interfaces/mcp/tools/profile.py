"""Expose personal and run-specific profiles over authenticated MCP."""

from collections.abc import Callable

from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.server.dependencies import get_access_token

from mem_plugin.engine.api import ProfileAction, ProfileSection, RunProfileResolver, UserProfileAPI
from mem_plugin.engine.errors import MemoryError


def _require_operator() -> None:
    token = get_access_token()
    if token is None or token.claims.get("personal_profile") is not True:
        raise ToolError("access_denied: the personal profile requires the operator credential")


def register(server: FastMCP, profile: UserProfileAPI) -> None:
    def authorized() -> UserProfileAPI:
        _require_operator()
        return profile

    _register(
        server,
        "memory.profile",
        authorized,
        "Edit one durable preference only when the user explicitly requests it.",
    )


def register_run_profile(server: FastMCP, resolve: RunProfileResolver) -> None:
    def authorized() -> UserProfileAPI:
        token = get_access_token()
        if token is not None:
            label = token.claims.get("memory_label")
            namespace = token.claims.get("memory_namespace")
            if isinstance(label, str) and isinstance(namespace, str):
                profile = resolve(label, namespace)
                if profile is not None:
                    return profile
        raise ToolError("access_denied: a trajectory credential is required for this run profile")

    _register(
        server,
        "memory.run_profile",
        authorized,
        "Summarize an evidenced long-term user preference into this run's USER.md.",
    )


def _register(
    server: FastMCP, prefix: str, authorized: Callable[[], UserProfileAPI], edit_description: str
) -> None:
    @server.tool(name=f"{prefix}.get")
    def profile_get() -> dict[str, str]:
        """Read the current USER.md as profile context. Missing files return an empty profile."""
        try:
            return {"markdown": authorized().read()}
        except MemoryError as exc:
            raise ToolError(f"{exc.code}: {exc}") from exc

    @server.tool(
        name=f"{prefix}.patch",
        description=(
            edit_description + " For add, send content. For update, send both old_content and "
            "content. For remove, send old_content. Match the full previous bullet without its "
            "Markdown marker. Keep each field to one line."
        ),
    )
    def profile_patch(
        section: ProfileSection,
        action: ProfileAction,
        content: str | None = None,
        old_content: str | None = None,
    ) -> dict[str, str | bool]:
        try:
            markdown, changed = authorized().patch(
                section, action, content=content, old_content=old_content
            )
            return {"markdown": markdown, "changed": changed}
        except MemoryError as exc:
            raise ToolError(f"{exc.code}: {exc}") from exc
