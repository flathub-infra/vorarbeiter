import re

_COMMAND_PATTERN = re.compile(r"^/unarchive repo=(?:flathub/)?([\w.-]+)\s*$")


def parse_unarchive_command(comment: str) -> str | None:
    lines = comment.splitlines()
    if not lines:
        return None

    matched = _COMMAND_PATTERN.match(lines[0].strip())
    return matched.group(1) if matched else None
