import re

_COMMAND_PATTERN = re.compile(
    r"^/set-default-branch repo=(?:flathub/)?([\w.-]+) branch=([\w.-]+(?:/[\w.-]+)*)\s*$"
)


def parse_set_default_branch_command(comment: str) -> tuple[str, str] | None:
    lines = comment.splitlines()
    if not lines:
        return None

    matched = _COMMAND_PATTERN.match(lines[0].strip())
    return (matched.group(1), matched.group(2)) if matched else None
