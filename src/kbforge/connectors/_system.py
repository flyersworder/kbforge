"""The optional `system` key the built-in connectors share."""

from __future__ import annotations

import re

# The rule kbforge-mcp and kbforge-sql apply to their own `system`: it is part of
# every doc_id (so no `:`) and of the `sync/<system>` branch (so nothing git
# refuses in a ref). `\Z`, not `$`, which also matches before a trailing newline.
_SYSTEM_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]*\Z")


def system_problems(config: dict) -> list[str]:
    """Absent is fine (the connector's default); present must be usable, so a
    bare `system:` key is an error rather than a silent default."""
    if "system" not in config:
        return []
    system = config["system"]
    if isinstance(system, str) and _SYSTEM_NAME.match(system):
        return []
    return [
        "config 'system' must be a short identifier -- letters, digits, '_' "
        "and '-', starting with a letter or digit -- because it is part of "
        f"every doc_id and the publish branch: {system!r}"
    ]
