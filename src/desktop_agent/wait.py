"""Smart wait — block until the UI stops changing after an action.

Without this, the observer often catches a transitional frame: half-loaded
panels, mid-animation menus, focus rings still appearing. The model then
plans against a snapshot of *the wrong screen* and we burn a step.

The algorithm is deliberately simple and dependency-free:

  1. Take a raw-pixel screenshot, hash it.
  2. Poll every `poll_ms`. Each poll re-hashes the screen.
  3. When the hash stays the same for `stable_ms` cumulative, the UI has
     stabilized — return.
  4. If `timeout_sec` elapses first, return anyway with a warning. We never
     want the wait to dominate step latency.

We hash raw BGRA bytes from mss rather than re-encoding PNGs each poll —
that knocks per-poll cost from ~80ms to ~5ms on a 1920x1080 screen.
"""

from __future__ import annotations

import hashlib
import time
from dataclasses import dataclass

from . import logger
from .observer import Observer
from .types import Action


@dataclass
class WaitResult:
    stabilized: bool  # False = we timed out before the screen settled
    elapsed_ms: int
    polls: int


class SmartWait:
    """Block the agent loop until the screen stops changing."""

    def __init__(
        self,
        *,
        timeout_sec: float = 3.0,
        stable_ms: int = 300,
        poll_ms: int = 100,
        min_wait_ms: int = 200,
    ) -> None:
        self.timeout_sec = max(0.1, timeout_sec)
        self.stable_ms = max(0, stable_ms)
        self.poll_ms = max(20, poll_ms)
        self.min_wait_ms = max(0, min_wait_ms)

    def wait(self, *, action: Action | None = None) -> WaitResult:
        """Wait for the UI to stabilize. Tuned faster for plain key actions.

        Returns timing info even on timeout — the agent loop logs it.
        """
        timeout = self.timeout_sec
        # Fast-path: tab / enter / arrow keys usually resolve in <1s, so cap
        # the timeout aggressively to avoid eating the step budget waiting on
        # a screen that simply isn't going to change much.
        if action is not None and getattr(action, "kind", None) == "key":
            keys = getattr(action, "keys", "").strip().lower()
            if keys in {"tab", "enter", "return", "esc", "escape", "space"}:
                timeout = min(timeout, 1.5)

        # Always sleep a minimum first — some apps repaint in <100ms but the
        # UIA tree hasn't caught up yet. mss screenshots ahead of UIA gives
        # misleading "stable" reads.
        if self.min_wait_ms > 0:
            time.sleep(self.min_wait_ms / 1000)

        prev_hash = _hash_screen()
        stable_counter_ms = 0
        polls = 0
        started = time.monotonic()
        while True:
            if (time.monotonic() - started) >= timeout:
                logger.debug("SmartWait: timeout after %.2fs (polls=%d)", timeout, polls)
                return WaitResult(
                    stabilized=False,
                    elapsed_ms=int((time.monotonic() - started) * 1000) + self.min_wait_ms,
                    polls=polls,
                )
            time.sleep(self.poll_ms / 1000)
            polls += 1
            current_hash = _hash_screen()
            if current_hash == prev_hash and current_hash is not None:
                stable_counter_ms += self.poll_ms
                if stable_counter_ms >= self.stable_ms:
                    elapsed = int((time.monotonic() - started) * 1000) + self.min_wait_ms
                    logger.debug("SmartWait: stable after %dms (polls=%d)", elapsed, polls)
                    return WaitResult(stabilized=True, elapsed_ms=elapsed, polls=polls)
            else:
                stable_counter_ms = 0
                prev_hash = current_hash


def _hash_screen() -> str | None:
    """Cheap content hash of the primary monitor — None on failure."""
    shot = Observer.screenshot_raw_rgb()
    if shot is None:
        return None
    raw, _w, _h = shot
    # md5 of raw bytes is ~10-15ms on 1080p; faster than a CRC32 in pure Python.
    return hashlib.md5(raw).hexdigest()
