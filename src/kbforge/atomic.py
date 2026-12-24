"""One atomic text write, for every file under the state directory that a crash
must not tear."""

from __future__ import annotations

import os
import secrets
from pathlib import Path


def write_text_atomic(path: Path, text: str) -> None:
    """Through a unique temp file in the same directory, so a process killed
    mid-write leaves the old file or the new one, never a truncated one, and two
    writers never `os.replace` each other's half-written file.

    Not `mkstemp`: it creates the file 0600, and `os.replace` would carry that
    onto a slot other users of a shared state directory could read before. The
    `.tmp` suffix keeps an orphan from a hard kill out of every `*.json` glob."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{secrets.token_hex(8)}.tmp")
    try:
        with tmp.open("x", encoding="utf-8") as handle:
            handle.write(text)
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)
