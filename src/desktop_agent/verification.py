"""Post-action verification — classify what happened after an action.

The agent runs `Observer → Bedrock → Operator` each step. Without verification,
the model only knows the action succeeded *at the OS level* — but the action
may have been a no-op (greyed-out button, focused field that swallowed
keystrokes, etc). The next observation is the only feedback signal, and the
model has to infer "did anything change?" by comparing screenshots itself.

This module gives the agent loop an explicit, cheap answer:

  - **success**       — the screen visibly changed in the target region OR a
                        typed value matches what was requested.
  - **partial**       — typed value is a prefix / truncation of the request.
  - **no_change**     — overall screen is >98% identical to before the action.
  - **major_change**  — screen is <70% similar (navigation / nav-away).
  - **unknown**       — we don't have enough info to classify.

The outcome feeds into the agent's stuck-detection logic: a `no_change`
result lets us bail out after a single failed action instead of waiting for
three identical repeats.
"""

from __future__ import annotations

import io
import time
from dataclasses import dataclass
from typing import Optional

from PIL import Image, ImageChops

from . import logger
from .observer import _looks_like_combo_selection, _read_combo_children_text
from .types import COMBO_VALUE_UNREADABLE, Action, ActionOutcome, ActionToggle, BoundingRect, UIAElement


# Comparison resolution — 192x108 gives a stable similarity number in <5ms
# and is plenty for "did the screen change" detection. Going lower (96x54)
# starts missing small dialog popups; going higher costs latency for no gain.
_COMPARE_W, _COMPARE_H = 192, 108

# Thresholds for classification (similarity is 0.0–1.0, higher = more similar).
_NO_CHANGE_SIMILARITY = 0.98
_MAJOR_CHANGE_SIMILARITY = 0.70

# `type` verification operates on the target's bounding rect, where text is
# a much larger fraction of the compared pixels than at full-screen scale.
# Empirically a successful 4–6 character type drops region similarity into
# the ~0.85–0.96 band; we set the success threshold conservatively at 0.97
# so faint single-character changes still register as "something happened".
_TYPE_REGION_SUCCESS_THRESHOLD = 0.97


@dataclass
class _PreState:
    """What we captured before the action ran."""
    screenshot_png: bytes
    element_count: int
    target_value: Optional[str] = None  # ValuePattern read before, when relevant
    target_rect: Optional[BoundingRect] = None  # used for localized region diff on `type`
    target_toggle_state: Optional[str] = None  # checked / unchecked before `toggle`


class Verifier:
    """Compare pre/post action state and classify the outcome."""

    def __init__(self, *, enabled: bool = True) -> None:
        self.enabled = enabled

    # ── pre-state capture ───────────────────────────────────────────────────

    def capture_pre(
        self,
        *,
        screenshot_png: bytes,
        elements: list[UIAElement],
        action: Action,
        lookup: dict[int, UIAElement],
    ) -> _PreState:
        """Snapshot the things we'll need to compare against post-action.

        Cheap: just a reference to the already-taken screenshot + the
        target's current Value (for value-match verification) + the target's
        rect (for localized region-diff fallback when ValuePattern is absent).
        """
        action = _normalize_action_for_verify(action, lookup)
        target_value: Optional[str] = None
        target_rect: Optional[BoundingRect] = None
        target_toggle_state: Optional[str] = None
        if action.kind in {"type", "select"}:
            element = lookup.get(getattr(action, "target", -1))
            if element is not None:
                if action.kind == "select" and element.control_type == "ComboBox":
                    target_value = _read_combo_selection_live(element)
                else:
                    target_value = _read_element_value(element)
                target_rect = element.rect
        if action.kind == "toggle":
            element = lookup.get(getattr(action, "target", -1))
            if element is not None:
                target_toggle_state = _read_toggle_state(element)
                target_rect = element.rect
        return _PreState(
            screenshot_png=screenshot_png,
            element_count=len(elements),
            target_value=target_value,
            target_rect=target_rect,
            target_toggle_state=target_toggle_state,
        )

    # ── post-state verification ─────────────────────────────────────────────

    def verify(
        self,
        *,
        pre: _PreState,
        post_screenshot_png: bytes,
        post_elements: list[UIAElement],
        action: Action,
        lookup: dict[int, UIAElement],
    ) -> ActionOutcome:
        if not self.enabled:
            return ActionOutcome(classification="unknown", similarity=0.0)

        action = _normalize_action_for_verify(action, lookup)
        sim = _image_similarity(pre.screenshot_png, post_screenshot_png)
        delta = len(post_elements) - pre.element_count

        # Special-case `select` on a ComboBox — use SelectionPattern live read
        # to verify immediately; no screenshot diff needed.
        if action.kind == "select":
            element = lookup.get(getattr(action, "target", -1))
            if element is not None and element.control_type == "ComboBox":
                return self._verify_combo_select(
                    action=action,
                    element=element,
                    full_screen_similarity=sim,
                    element_count_delta=delta,
                    pre=pre,
                    post_screenshot_png=post_screenshot_png,
                )

        # Special-case `type` — typing 5 characters into a field changes <0.1%
        # of the screen, which trivially looks like "no change" at 192x108.
        # We must NOT mark that as no_change or stuck detection fires falsely.
        if action.kind in {"type", "select"}:
            return self._verify_type(
                pre=pre,
                post_screenshot_png=post_screenshot_png,
                action=action,
                lookup=lookup,
                full_screen_similarity=sim,
                element_count_delta=delta,
            )

        if action.kind == "toggle":
            return self._verify_toggle(
                pre=pre,
                post_screenshot_png=post_screenshot_png,
                action=action,
                lookup=lookup,
                full_screen_similarity=sim,
                element_count_delta=delta,
            )

        # Generic image-similarity classification for everything else.
        if sim >= _NO_CHANGE_SIMILARITY:
            return ActionOutcome(
                classification="no_change",
                similarity=sim,
                element_count_delta=delta,
                notes="screen is essentially unchanged",
            )
        if sim < _MAJOR_CHANGE_SIMILARITY:
            return ActionOutcome(
                classification="major_change",
                similarity=sim,
                element_count_delta=delta,
                notes="screen changed substantially (likely navigation)",
            )
        return ActionOutcome(
            classification="success",
            similarity=sim,
            element_count_delta=delta,
            notes="screen updated",
        )

    # ── type-specific verification path ─────────────────────────────────────

    @staticmethod
    def _verify_type(
        *,
        pre: _PreState,
        post_screenshot_png: bytes,
        action: Action,
        lookup: dict[int, UIAElement],
        full_screen_similarity: float,
        element_count_delta: int,
    ) -> ActionOutcome:
        """Type verification ladder — prefer ValuePattern, fall back to region diff.

        Importantly, the worst-case verdict here is `unknown` (which the
        agent loop treats as "no signal"), never `no_change`. Many real-world
        Edit controls (WinForms, Cosmos's WPF, Citrix-published apps) don't
        expose ValuePattern, and a successful keyboard-fallback type still
        only nudges a tiny fraction of total screen pixels.
        """
        element = lookup.get(getattr(action, "target", -1))
        requested = getattr(action, "text", "").strip()
        is_select = action.kind == "select"

        # Path 1: ValuePattern / ComboBox display — definitive when readable.
        current = _read_element_value(element) if element is not None else None
        if current is not None and current.strip() and current != COMBO_VALUE_UNREADABLE:
            if current == requested:
                return ActionOutcome(
                    classification="success",
                    similarity=full_screen_similarity,
                    element_count_delta=element_count_delta,
                    notes=f'value confirmed: "{_truncate(current)}"',
                )
            if requested and current.endswith(requested):
                # `clear_first=False` append path — typed text landed at end.
                return ActionOutcome(
                    classification="success",
                    similarity=full_screen_similarity,
                    element_count_delta=element_count_delta,
                    notes=f'value contains request: "{_truncate(current)}"',
                )
            if requested and current.startswith(requested[: max(1, len(requested) - 2)]):
                return ActionOutcome(
                    classification="partial",
                    similarity=full_screen_similarity,
                    element_count_delta=element_count_delta,
                    notes=f'value partial: got "{_truncate(current)}", wanted "{_truncate(requested)}"',
                )
            if is_select and requested and current.lower() == requested.lower():
                return ActionOutcome(
                    classification="success",
                    similarity=full_screen_similarity,
                    element_count_delta=element_count_delta,
                    notes=f'value confirmed (case-insensitive): "{_truncate(current)}"',
                )
            # Genuine mismatch — Ctrl+A failed, focus went elsewhere, etc.
            return ActionOutcome(
                classification="no_change",
                similarity=full_screen_similarity,
                element_count_delta=element_count_delta,
                notes=f'value mismatch: got "{_truncate(current)}", wanted "{_truncate(requested)}"',
            )

        # Path 2: ValuePattern unavailable — region pixel diff over the field.
        if pre.target_rect is not None:
            region_sim = _region_similarity(
                pre.screenshot_png, post_screenshot_png, pre.target_rect,
            )
            if region_sim < _TYPE_REGION_SUCCESS_THRESHOLD:
                return ActionOutcome(
                    classification="success",
                    similarity=region_sim,
                    element_count_delta=element_count_delta,
                    notes=f"field region changed (region_sim={region_sim:.3f})",
                )
            if is_select and _combo_value_unreadable(element):
                return ActionOutcome(
                    classification="success",
                    similarity=region_sim,
                    element_count_delta=element_count_delta,
                    notes=(
                        "ComboBox value unreadable via UIA; region unchanged after "
                        "select — assume applied if screenshot shows the option"
                    ),
                )
            # Region unchanged AND we couldn't read ValuePattern — we genuinely
            # don't know if typing worked. Stay neutral; do not feed stuck-detection.
            return ActionOutcome(
                classification="unknown",
                similarity=region_sim,
                element_count_delta=element_count_delta,
                notes=(
                    f"no ValuePattern and field region looks unchanged "
                    f"(region_sim={region_sim:.3f}); model should rely on the screenshot"
                ),
            )

        # Path 3: no rect captured (rare — pre-state lost the element).
        return ActionOutcome(
            classification="unknown",
            similarity=full_screen_similarity,
            element_count_delta=element_count_delta,
            notes="no ValuePattern and no target rect to region-diff",
        )

    @staticmethod
    def _verify_combo_select(
        *,
        action: Action,
        element: UIAElement,
        full_screen_similarity: float,
        element_count_delta: int,
        pre: _PreState,
        post_screenshot_png: bytes,
    ) -> ActionOutcome:
        """Verify a ComboBox select using SelectionPattern (live read, no screenshot).

        WPF ComboBoxes (IsValuePatternAvailable=false) expose the selected item
        via SelectionPattern.GetSelection().  Reading it right after the action
        gives a definitive answer without needing any pixel comparison.
        """
        requested = getattr(action, "text", "").strip()
        actual = _read_combo_selection_live(element)

        if actual:
            if actual.lower() == requested.lower() or requested.lower() in actual.lower():
                return ActionOutcome(
                    classification="success",
                    similarity=full_screen_similarity,
                    element_count_delta=element_count_delta,
                    notes=f'ComboBox confirmed via SelectionPattern: "{actual}"',
                )
            # SelectionPattern says something different — genuine mismatch.
            return ActionOutcome(
                classification="no_change",
                similarity=full_screen_similarity,
                element_count_delta=element_count_delta,
                notes=f'SelectionPattern mismatch: got "{actual}", wanted "{requested}"',
            )

        # SelectionPattern unavailable — fall back to region diff.
        if pre.target_rect is not None:
            region_sim = _region_similarity(
                pre.screenshot_png, post_screenshot_png, pre.target_rect,
            )
            if region_sim < _TYPE_REGION_SUCCESS_THRESHOLD:
                return ActionOutcome(
                    classification="success",
                    similarity=region_sim,
                    element_count_delta=element_count_delta,
                    notes=f"combo region changed (region_sim={region_sim:.3f})",
                )

        # No SelectionPattern, no region change — treat as success rather than
        # no_change to avoid false stuck detection on WPF combos that don't
        # visually update the tiny thumbnail.
        return ActionOutcome(
            classification="success",
            similarity=full_screen_similarity,
            element_count_delta=element_count_delta,
            notes="select executed; could not confirm via pattern — trust the screenshot",
        )

    @staticmethod
    def _verify_toggle(
        *,
        pre: _PreState,
        post_screenshot_png: bytes,
        action: Action,
        lookup: dict[int, UIAElement],
        full_screen_similarity: float,
        element_count_delta: int,
    ) -> ActionOutcome:
        """Toggle verification — prefer TogglePattern state, else region diff.

        Never classify as `no_change` from full-screen similarity alone; a
        checkbox flip is a tiny pixel change.
        """
        element = lookup.get(getattr(action, "target", -1))
        current = _read_toggle_state(element) if element is not None else None

        if pre.target_toggle_state is not None and current is not None:
            if current != pre.target_toggle_state:
                return ActionOutcome(
                    classification="success",
                    similarity=full_screen_similarity,
                    element_count_delta=element_count_delta,
                    notes=f"toggle state: {pre.target_toggle_state} -> {current}",
                )
            return ActionOutcome(
                classification="no_change",
                similarity=full_screen_similarity,
                element_count_delta=element_count_delta,
                notes=f"toggle state unchanged: {current}",
            )

        if pre.target_rect is not None:
            region_sim = _region_similarity(
                pre.screenshot_png, post_screenshot_png, pre.target_rect,
            )
            if region_sim < _TYPE_REGION_SUCCESS_THRESHOLD:
                return ActionOutcome(
                    classification="success",
                    similarity=region_sim,
                    element_count_delta=element_count_delta,
                    notes=f"checkbox region changed (region_sim={region_sim:.3f})",
                )

        if current == "checked":
            return ActionOutcome(
                classification="success",
                similarity=full_screen_similarity,
                element_count_delta=element_count_delta,
                notes="toggle state is checked",
            )

        return ActionOutcome(
            classification="unknown",
            similarity=full_screen_similarity,
            element_count_delta=element_count_delta,
            notes="could not confirm toggle; check legend for [Checked]",
        )


# ── helpers ──────────────────────────────────────────────────────────────────


def _image_similarity(png_a: bytes, png_b: bytes) -> float:
    """Return 1.0 - normalized_mean_pixel_diff in [0.0, 1.0]."""
    try:
        a = Image.open(io.BytesIO(png_a)).convert("RGB").resize((_COMPARE_W, _COMPARE_H), Image.BILINEAR)
        b = Image.open(io.BytesIO(png_b)).convert("RGB").resize((_COMPARE_W, _COMPARE_H), Image.BILINEAR)
    except Exception as exc:  # noqa: BLE001
        logger.debug("Image similarity decode failed: %s", exc)
        return 0.0
    return _pixel_similarity(a, b)


def _region_similarity(
    pre_png: bytes,
    post_png: bytes,
    rect: BoundingRect,
    *,
    padding: int = 2,
) -> float:
    """Compare just the target element's bounding rect (with light padding).

    Used for `type` verification when ValuePattern is unavailable — text in
    an Edit control is a much larger fraction of the rect than of the full
    screen, so this catches changes a 192x108 thumbnail diff would miss.

    Returns 1.0 if the rect is unreadable / out-of-bounds (caller treats
    that as "unknown" rather than "no change", so this is safe).
    """
    try:
        pre = Image.open(io.BytesIO(pre_png)).convert("RGB")
        post = Image.open(io.BytesIO(post_png)).convert("RGB")
    except Exception as exc:  # noqa: BLE001
        logger.debug("Region similarity decode failed: %s", exc)
        return 1.0

    # Defensive bounds — different mss configurations occasionally hand back
    # screenshots a few pixels smaller than the rect we captured.
    left = max(0, rect.left - padding)
    top = max(0, rect.top - padding)
    right = min(min(pre.width, post.width), rect.right + padding)
    bottom = min(min(pre.height, post.height), rect.bottom + padding)
    if right - left < 4 or bottom - top < 4:
        return 1.0

    pre_crop = pre.crop((left, top, right, bottom))
    post_crop = post.crop((left, top, right, bottom))
    return _pixel_similarity(pre_crop, post_crop)


def _pixel_similarity(a: Image.Image, b: Image.Image) -> float:
    """Shared core — mean per-channel diff inverted to a 0–1 similarity score."""
    if a.size != b.size:
        # Resize the second to match the first so the diff at least makes sense.
        try:
            b = b.resize(a.size, Image.BILINEAR)
        except Exception:  # noqa: BLE001
            return 0.0
    diff = ImageChops.difference(a, b)
    if diff.getbbox() is None:
        return 1.0
    stats = _channel_means(diff)
    mean = sum(stats) / max(1, len(stats))
    return max(0.0, 1.0 - (mean / 255.0))


def _channel_means(img: Image.Image) -> list[float]:
    """PIL's ImageStat has a numpy dep on some installs; do it by hand."""
    histograms = img.histogram()  # 256 buckets per channel
    means: list[float] = []
    channels = len(img.getbands())
    for c in range(channels):
        h = histograms[c * 256 : (c + 1) * 256]
        total = sum(i * h[i] for i in range(256))
        count = sum(h) or 1
        means.append(total / count)
    return means


def _read_value_pattern(element: UIAElement | None) -> Optional[str]:
    if element is None or element.handle is None:
        return None
    try:
        handle = element.handle
        if not handle.IsValuePatternAvailable():
            return None
        v = handle.GetValuePattern().Value
        return str(v) if v is not None else ""
    except Exception:  # noqa: BLE001
        return None


def _normalize_action_for_verify(action: Action, lookup: dict[int, UIAElement]) -> Action:
    """Invoke on CheckBox is executed as toggle — verify it the same way."""
    if action.kind != "invoke":
        return action
    element = lookup.get(action.target)
    if element is not None and element.control_type == "CheckBox":
        return ActionToggle(target=action.target, reason=getattr(action, "reason", ""))
    return action


def _read_combo_selection_live(element: UIAElement | None) -> str:
    """Read the currently selected value from a ComboBox via SelectionPattern.

    Returns empty string when unavailable (caller falls back to pixel diff).
    """
    if element is None or element.handle is None:
        return ""
    handle = element.handle
    try:
        if handle.IsSelectionPatternAvailable():
            items = handle.GetSelectionPattern().GetSelection()
            if items:
                return (items[0].Name or "").strip()
    except Exception:  # noqa: BLE001
        pass
    try:
        if handle.IsValuePatternAvailable():
            v = handle.GetValuePattern().Value
            return (v or "").strip()
    except Exception:  # noqa: BLE001
        pass
    return ""


def _read_toggle_state(element: UIAElement | None) -> Optional[str]:
    if element is None:
        return None
    handle = element.handle
    if handle is not None:
        try:
            if handle.IsTogglePatternAvailable():
                state = handle.GetTogglePattern().ToggleState
                return {0: "unchecked", 1: "checked", 2: "indeterminate"}.get(int(state))
        except Exception:  # noqa: BLE001
            pass
    return element.toggle_state


def _combo_value_unreadable(element: UIAElement | None) -> bool:
    if element is None:
        return True
    if element.current_value == COMBO_VALUE_UNREADABLE:
        return True
    if element.control_type != "ComboBox":
        return False
    v = _read_element_value(element)
    return v is None or not str(v).strip()


def _read_element_value(element: UIAElement | None) -> Optional[str]:
    """Read Edit or ComboBox display value for post-action verification."""
    if element is None or element.handle is None:
        return None
    v = _read_value_pattern(element)
    if v is not None and v.strip():
        return v
    if element.control_type != "ComboBox":
        return v
    if element.current_value and element.current_value != COMBO_VALUE_UNREADABLE:
        return element.current_value
    handle = element.handle
    try:
        if handle.IsLegacyIAccessiblePatternAvailable():
            leg = handle.GetLegacyIAccessiblePattern()
            for attr in ("Value", "CurrentName"):
                try:
                    raw = getattr(leg, attr, None)
                except Exception:  # noqa: BLE001
                    raw = None
                if raw is not None:
                    s = str(raw).strip()
                    if _looks_like_combo_selection(s):
                        return s
    except Exception:  # noqa: BLE001
        pass
    try:
        name = (handle.Name or "").strip()
        if _looks_like_combo_selection(name):
            return name
    except Exception:  # noqa: BLE001
        pass
    child = _read_combo_children_text(handle)
    if child:
        return child
    return v


def _truncate(s: str, n: int = 40) -> str:
    return s if len(s) <= n else s[: n - 3] + "..."
