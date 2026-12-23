"""
SYSFOX :: small JSON files on disk, written so a crash can't ruin them
"""

from __future__ import annotations

import json
import logging
import os
import time
from typing import Any

log = logging.getLogger("sysfox")


def load_json(path: str) -> tuple[dict[str, Any], str]:
    """Return (data, problem). A file that can't be read is moved aside rather
    than left in place, because the next save would overwrite it for good."""
    try:
        with open(path, "r", encoding="utf-8") as fh:
            loaded = json.load(fh)
        if isinstance(loaded, dict):
            return loaded, ""
        reason = "not a JSON object"
    except FileNotFoundError:
        return {}, ""
    except (OSError, ValueError) as exc:
        reason = type(exc).__name__

    kept = f"{path}.unreadable-{int(time.time())}"
    try:
        os.replace(path, kept)
    except OSError:
        log.exception("Could not move %s aside", path)
        kept = "nothing, the old file could not be moved"
    problem = f"{path} could not be read ({reason}), so it was started fresh. Old copy: {kept}"
    log.error(problem)
    return {}, problem


def save_json(path: str, data: dict[str, Any]) -> None:
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = f"{path}.tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2)
        fh.flush()
        os.fsync(fh.fileno())  # or a power cut can leave an empty file behind
    os.replace(tmp, path)  # atomic on POSIX
