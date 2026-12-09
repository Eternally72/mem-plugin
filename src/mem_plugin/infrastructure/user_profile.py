"""Persist the operator's short Markdown profile without rewriting unrelated content."""

import fcntl
import os
import re
from pathlib import Path
from tempfile import NamedTemporaryFile

from mem_plugin.engine.errors import (
    InvalidMemoryInput,
    MemoryAccessDenied,
    MemoryConflict,
    MemoryStorageError,
)

_HEADING = re.compile(r"^ {0,3}(#{1,6})[ \t]+(.+?)(?:[ \t]+#+)?[ \t]*$")
_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
_BULLET = re.compile(r"^[-*+][ \t]+(.+)$")
_RUN_LABEL = re.compile(r"trajectory:([a-z][a-z0-9_-]{0,39}):[a-f0-9]{16}")


def resolve_run_profile(root: Path, label: str, namespace: str) -> "UserProfileFile | None":
    match = _RUN_LABEL.fullmatch(label)
    if match is None or not re.fullmatch(r"client_[a-f0-9]{32}", namespace):
        return None
    return UserProfileFile(root / match[1] / "USER.md", owner=namespace)


def _editable_lines(lines: list[str]):
    fence = ""
    in_comment = False
    for index, raw_line in enumerate(lines):
        line = raw_line.rstrip("\r\n")
        match = _FENCE.match(line)
        if fence:
            if match and match[1].startswith(fence) and not match[2].strip():
                fence = ""
        elif in_comment:
            in_comment = "-->" not in line
        elif match:
            fence = match[1]
        elif line.lstrip(" ").startswith("<!--"):
            in_comment = "-->" not in line
        else:
            yield index, line
    if fence or in_comment:
        raise MemoryConflict("close the Markdown code block or comment before editing the profile")


def _has_continuation(lines: list[str], target: int, end: int) -> bool:
    for index in range(target + 1, end):
        line = lines[index].rstrip("\r\n")
        if not line.strip():
            continue
        if line.startswith(("  ", "\t")):
            return True
        return index == target + 1 and not (
            _BULLET.match(line) or _FENCE.match(line) or line.startswith("<!--")
        )
    return False


def _updated_markdown(
    markdown: str, section: str, action: str, content: str, old_content: str
) -> str:
    lines = markdown.splitlines(keepends=True)
    visible = list(_editable_lines(lines))
    headings = [
        (index, match[1], match[2])
        for index, line in visible
        if (match := _HEADING.match(line)) is not None
    ]
    sections = [
        index
        for index, (_, depth, title) in enumerate(headings)
        if depth == "##" and title == section
    ]
    newline = "\r\n" if "\r\n" in markdown else "\n"
    bullet = f"- {content}{newline}"
    if not sections:
        if action != "add":
            raise MemoryConflict("profile entry changed or is missing; read the profile again")
        existing = markdown or "# 用户画像"
        separator = newline if existing.endswith(newline) else newline * 2
        if existing.endswith(newline * 2):
            separator = ""
        return f"{existing}{separator}## {section}{newline}{newline}{bullet}"
    if len(sections) > 1:
        raise MemoryConflict("profile has duplicate section headings; edit the file first")

    index = sections[0]
    begin = headings[index][0]
    next_heading = headings[index + 1] if index + 1 < len(headings) else None
    end = next_heading[0] if next_heading else len(lines)
    entries = {
        index: match[1].strip()
        for index, line in visible
        if begin < index < end and (match := _BULLET.match(line)) is not None
    }
    if action == "add":
        if content in entries.values():
            return markdown
        insert_at = end
        while insert_at > begin + 1 and not lines[insert_at - 1].strip():
            insert_at -= 1
        if not lines[insert_at - 1].endswith(("\n", "\r")):
            lines[insert_at - 1] += newline
        if insert_at - 1 not in entries:
            bullet = newline + bullet
        lines.insert(insert_at, bullet)
    else:
        matches = [index for index, entry in entries.items() if entry == old_content]
        if len(matches) != 1:
            raise MemoryConflict("profile entry changed, is missing or ambiguous; read it again")
        target = matches[0]
        if _has_continuation(lines, target, end):
            raise MemoryConflict("edit multiline profile entries directly in USER.md")
        if action == "update":
            if content == old_content:
                return markdown
            if content in entries.values():
                raise MemoryConflict("profile already has the replacement entry")
            lines[target] = lines[target][0] + bullet[1:]
        else:
            del lines[target]
            has_subheading = next_heading is not None and len(next_heading[1]) > 2
            if not has_subheading and not any(line.strip() for line in lines[begin + 1 : end - 1]):
                del lines[begin : end - 1]
    return "".join(lines)


class UserProfileFile:
    def __init__(self, path: Path, *, owner: str | None = None) -> None:
        self.path = path
        self.owner = owner

    def _check_run_path(self) -> None:
        if self.owner is not None and any(
            path.is_symlink() for path in (self.path.parent.parent, self.path.parent, self.path)
        ):
            raise MemoryAccessDenied("run profile path cannot contain a symlink")

    def _check_owner(self, *, claim: bool = False) -> bool:
        if self.owner is None:
            return True
        self._check_run_path()
        marker = self.path.with_name(".namespace")
        if marker.is_symlink():
            raise MemoryAccessDenied("run profile owner cannot be a symlink")
        try:
            owner = marker.read_text(encoding="utf-8")
        except FileNotFoundError:
            if self.path.exists():
                raise MemoryAccessDenied("existing run profile has no owner") from None
            if not claim:
                return False
            with NamedTemporaryFile(dir=marker.parent) as stream:
                stream.write(self.owner.encode("utf-8"))
                stream.flush()
                os.fsync(stream.fileno())
                os.link(stream.name, marker)
            return True
        if owner != self.owner:
            raise MemoryAccessDenied("run profile belongs to another credential")
        return True

    def read(self) -> str:
        try:
            if not self._check_owner():
                return ""
            return self.path.read_bytes().decode("utf-8")
        except FileNotFoundError:
            return ""
        except (OSError, UnicodeError) as exc:
            raise MemoryStorageError("unable to read USER.md") from exc

    def patch(
        self,
        section: str,
        action: str,
        *,
        content: str | None,
        old_content: str | None,
    ) -> tuple[str, bool]:
        if action not in {"add", "update", "remove"}:
            raise InvalidMemoryInput("unknown profile action")
        new = content.strip() if content else ""
        previous = old_content.strip() if old_content else ""
        for label, value, required in (
            ("content", new, action in {"add", "update"}),
            ("old_content", previous, action in {"update", "remove"}),
        ):
            if required and not value:
                raise InvalidMemoryInput(f"{label} is required for {action}")
            if value and not required:
                raise InvalidMemoryInput(f"{label} is not accepted for {action}")
            if len(value.splitlines()) > 1:
                raise InvalidMemoryInput(f"{label} must be one line")

        try:
            self._check_run_path()
            self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            lock_path = self.path.with_name(f"{self.path.name}.lock")
            fd = os.open(lock_path, os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600)
            with os.fdopen(fd, "a", encoding="utf-8") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                self._check_owner(claim=True)
                original = self.read()
                updated = _updated_markdown(original, section, action, new, previous)
                if self.owner is not None and len(updated) > 4000:
                    raise InvalidMemoryInput("run profile must be at most 4000 characters")
                if original == updated:
                    return original, False
                self._replace(original, updated)
        except OSError as exc:
            raise MemoryStorageError("unable to write USER.md") from exc
        return updated, True

    def _replace(self, original: str, updated: str) -> None:
        with NamedTemporaryFile(dir=self.path.parent, delete=False) as stream:
            temporary = Path(stream.name)
            try:
                stream.write(updated.encode("utf-8"))
                stream.flush()
                os.fsync(stream.fileno())
                stream.close()
                if self.read() != original:
                    raise MemoryConflict("USER.md changed during the edit; read the profile again")
                os.replace(temporary, self.path)
            finally:
                temporary.unlink(missing_ok=True)
