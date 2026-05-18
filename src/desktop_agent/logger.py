"""Console + JSONL structured logging for agent runs."""

from __future__ import annotations

import json
import logging
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


# ── Pretty console logger ────────────────────────────────────────────────────


_console = logging.getLogger("desktop_agent")
if not _console.handlers:
    _console.setLevel(logging.INFO)
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(logging.Formatter("[%(levelname)s] %(message)s"))
    _console.addHandler(handler)
    _console.propagate = False


def info(msg: str, *args: Any) -> None:
    _console.info(msg, *args)


def warn(msg: str, *args: Any) -> None:
    _console.warning(msg, *args)


def error(msg: str, *args: Any) -> None:
    _console.error(msg, *args)


def debug(msg: str, *args: Any) -> None:
    _console.debug(msg, *args)


def set_verbose(verbose: bool) -> None:
    _console.setLevel(logging.DEBUG if verbose else logging.INFO)


# ── JSONL run log (one event per line) ───────────────────────────────────────


class RunLogger:
    """Append-only JSONL log of every agent event for post-mortem analysis."""

    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        # truncate on each run start so each run has its own clean log
        self.path.write_text("", encoding="utf-8")

    def log(self, event: str, **fields: Any) -> None:
        record = {
            "ts": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
            "event": event,
            **fields,
        }
        with self.path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, default=str) + "\n")
