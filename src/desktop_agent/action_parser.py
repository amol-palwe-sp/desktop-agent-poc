"""Parse Claude's JSON response into a typed Action dataclass.

We accept either:
  - a bare JSON object
  - a JSON object inside ```json ... ``` fences
  - text + JSON object somewhere in it (we grab the first balanced object)

The model is also instructed to prefix its reasoning before the JSON, so we
must tolerate prose surrounding the action.
"""

from __future__ import annotations

import json
import re
from typing import Any

from . import logger
from .types import (
    Action,
    ActionClickXY,
    ActionDoubleClick,
    ActionDone,
    ActionError,
    ActionInvoke,
    ActionKey,
    ActionScroll,
    ActionSelect,
    ActionToggle,
    ActionType,
)


_JSON_FENCE_RE = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.DOTALL | re.IGNORECASE)


def parse(raw: str) -> Action:
    """Best-effort JSON action extraction.

    Tries every JSON object in the response in order and returns the first one
    that maps to a *known* action.  This handles the pattern where the model
    first writes an unsupported action, notices its mistake inline (e.g.
    'triple_click is not available'), and then writes the correct action — we
    simply skip the bad one and use the second.

    Returns ActionError only when no usable action is found at all.
    """
    if not raw or not raw.strip():
        return ActionError(message="empty response from model")

    errors: list[str] = []
    for obj in _iter_json_objects(raw):
        action = _from_dict(obj, raw)
        if not isinstance(action, ActionError):
            return action
        # Skip model-reported "error" actions so we keep looking for real ones
        # (e.g. {"action":"error",...} followed by a valid action is unusual but
        # can happen when the model self-corrects)
        errors.append(action.message)

    if errors:
        return ActionError(message=errors[-1])
    return ActionError(message=f"no JSON action found in response: {raw[:200]}")


# ── JSON extraction ──────────────────────────────────────────────────────────


def _iter_json_objects(raw: str):
    """Yield every valid JSON object found in `raw`, in order of appearance.

    Checks fenced code blocks first, then falls back to scanning for bare
    balanced {...} blocks anywhere in the text.
    """
    yielded_spans: list[tuple[int, int]] = []

    # 1. Fenced blocks (```json ... ```) — highest priority
    for m in _JSON_FENCE_RE.finditer(raw):
        try:
            obj = json.loads(m.group(1))
            if isinstance(obj, dict):
                yielded_spans.append(m.span())
                yield obj
        except json.JSONDecodeError:
            pass

    # 2. Bare balanced {…} blocks anywhere in the text
    pos = 0
    while pos < len(raw):
        start = raw.find("{", pos)
        if start == -1:
            break
        depth = 0
        in_string = False
        escape = False
        end = -1
        for i in range(start, len(raw)):
            ch = raw[i]
            if escape:
                escape = False
                continue
            if ch == "\\":
                escape = True
                continue
            if ch == '"':
                in_string = not in_string
                continue
            if in_string:
                continue
            if ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    end = i
                    break
        if end == -1:
            break
        span = (start, end + 1)
        # Skip if already yielded via a fenced block that contains this range
        already = any(fs <= start and end + 1 <= fe for fs, fe in yielded_spans)
        if not already:
            try:
                obj = json.loads(raw[start : end + 1])
                if isinstance(obj, dict):
                    yield obj
            except json.JSONDecodeError:
                pass
        pos = end + 1


def _coerce_bool(value: Any) -> bool:
    """Accept Python bools, JSON booleans, or string variants like "true"/"yes"."""
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "y", "on"}
    return bool(value)


# ── dict → Action mapping ────────────────────────────────────────────────────


def _from_dict(obj: dict[str, Any], raw: str) -> Action:
    action_name = (obj.get("action") or obj.get("type") or "").strip().lower()
    reason = str(obj.get("reason") or obj.get("thought") or "")

    try:
        if action_name in {"invoke", "click", "press"}:
            return ActionInvoke(target=int(obj["target"]), reason=reason)

        if action_name in {"type", "set_value", "input"}:
            return ActionType(
                target=int(obj["target"]),
                text=str(obj.get("text", obj.get("value", ""))),
                clear_first=_coerce_bool(obj.get("clear_first", True)),
                submit=_coerce_bool(obj.get("submit", False)),
                reason=reason,
            )

        if action_name == "key" or action_name == "keys" or action_name == "hotkey":
            keys = obj.get("keys") or obj.get("text") or obj.get("key", "")
            return ActionKey(keys=str(keys), reason=reason)

        if action_name in {"click_xy", "click_at", "raw_click"}:
            return ActionClickXY(x=int(obj["x"]), y=int(obj["y"]), reason=reason)

        if action_name in {"double_click", "dblclick", "double_click_xy"}:
            target = int(obj.get("target", -1))
            x = int(obj.get("x", 0))
            y = int(obj.get("y", 0))
            return ActionDoubleClick(target=target, x=x, y=y, reason=reason)

        if action_name == "scroll":
            return ActionScroll(
                target=int(obj.get("target", -1)),
                direction=str(obj.get("direction", "down")).lower(),  # type: ignore[arg-type]
                amount=int(obj.get("amount", 3)),
                reason=reason,
            )

        if action_name in {"select", "choose", "pick", "dropdown"}:
            return ActionSelect(
                target=int(obj["target"]),
                text=str(obj.get("text", obj.get("value", obj.get("option", "")))),
                reason=reason,
            )

        if action_name in {"toggle", "check", "uncheck", "checkbox"}:
            return ActionToggle(
                target=int(obj["target"]),
                reason=reason,
            )

        if action_name in {"done", "finish", "complete", "stop"}:
            return ActionDone(message=str(obj.get("message", reason or "task complete")))

        if action_name in {"error", "fail", "abort"}:
            return ActionError(message=str(obj.get("message", reason or "model reported error")))

    except (KeyError, ValueError, TypeError) as exc:
        logger.warn("Action parse error: %s for %s", exc, obj)
        return ActionError(message=f"malformed action: {exc} in {obj}")

    return ActionError(message=f"unknown action '{action_name}' in {raw[:200]}")
