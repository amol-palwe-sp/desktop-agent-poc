"""Capture the desktop state: screenshot + UIA accessibility tree.

The Observer is the "eyes" of the agent. It runs a three-stage pipeline:

  Stage 1 — Harvest:  iterative DFS over each top-level window with
                      depth limit + subtree pruning. Skips known-noise
                      control types (ScrollBar, Thumb, Separator, etc.)
                      and the Windows taskbar / notification area outright.

  Stage 2 — Cleanup:  dedupe overlapping captures (same name + type +
                      >80% rect overlap), drop disabled controls unless
                      the goal mentions them, drop fully off-screen items.

  Stage 3 — Rank+Cap: score every survivor by goal relevance, pattern
                      availability, and emptiness; sort by score; apply
                      a screen-complexity-aware cap; then re-sort the
                      kept set in reading order for stable [N] numbering.

Each kept element is enriched with its parent group context and current
state (ValuePattern, TogglePattern, ExpandCollapsePattern, ...) so the
legend can show `Edit "Username" (value="admin")` instead of a bare name.
"""

from __future__ import annotations

import io
import re
import time
from typing import Iterable

import mss
from PIL import Image

from . import logger
from .types import (
    COMBO_VALUE_UNREADABLE,
    BoundingRect,
    Observation,
    ObservationMetadata,
    UIAElement,
)

_MAX_COMBO_OCR_PER_OBSERVE = 12


# ── UIA ControlType filter ───────────────────────────────────────────────────
#
# Anything that survives Stage 1 *and* has one of these control types is a
# candidate to make it into the legend. Containers (Pane, Group, Tab, Window)
# are walked into for parent context but never captured themselves.
_INTERACTABLE_CONTROL_TYPES: frozenset[str] = frozenset({
    "ButtonControl",
    "CheckBoxControl",
    "ComboBoxControl",
    "EditControl",
    "HyperlinkControl",
    "ListControl",
    "ListItemControl",
    "MenuItemControl",
    "RadioButtonControl",
    "TabControl",
    "TabItemControl",
    "TreeControl",      # SysTreeView32 in MMC (the tree container itself)
    "TreeItemControl",
    "TextControl",
    "DocumentControl",
    "SplitButtonControl",
    "ToolBarControl",
    "CustomControl",
    "DateTimeControl",
    "SliderControl",
    "SpinnerControl",
})

# Control types that use a relaxed minimum-size threshold so that MMC
# SysTreeView32 / SysListView32 rows (which can be as short as 4px in UIA)
# are not filtered out by the default 8px floor.
_SMALL_ELEMENT_CONTROL_TYPES: frozenset[str] = frozenset({
    "TreeItemControl",
    "TreeControl",
    "ListItemControl",
    "ListControl",
})
_MMC_MIN_ELEMENT_SIZE = 4

# Control types that count as "interactable for ranking" (excludes static Text)
_HIGH_VALUE_TYPES: frozenset[str] = frozenset({
    "Button",
    "CheckBox",
    "ComboBox",
    "Edit",
    "Hyperlink",
    "MenuItem",
    "RadioButton",
    "TabItem",
    "TreeItem",
    "Custom",
    "SplitButton",
    "DateTime",
    "Slider",
    "Spinner",
})

# Stage-1: don't even capture these control types — they are pure chrome.
_NOISE_CAPTURE: frozenset[str] = frozenset({
    "ScrollBarControl",
    "ThumbControl",
    "SeparatorControl",
    "TitleBarControl",
    "ImageControl",
    "ToolTipControl",
})

# Stage-1: don't recurse into these subtrees — they never contain anything
# the agent should click. ScrollBar etc. occasionally have child Buttons
# (the up/down arrows) but they are noise for desktop automation.
_NOISE_RECURSE: frozenset[str] = frozenset({
    "ScrollBarControl",
    "ThumbControl",
    "SeparatorControl",
    "TitleBarControl",
    "ToolTipControl",
})

# Stage-1: skip the entire subtree if the top-level window's name / classname
# matches any of these. The taskbar and notification chevron are not part of
# the user's task and pollute the legend with dozens of useless entries.
_SKIP_WINDOW_CLASSES: frozenset[str] = frozenset({
    "Shell_TrayWnd",
    "Shell_SecondaryTrayWnd",
    "NotifyIconOverflowWindow",
    "WorkerW",
    "Progman",  # the desktop itself
})

_SKIP_WINDOW_NAME_PREFIXES: tuple[str, ...] = (
    "Taskbar",
    "Notification Chevron",
    "Running applications",
    "User Promoted Notification Area",
    "System Promoted Notification Area",
    "Microsoft Text Input Application",
    "Search",  # Win11 search overlay
)

# Group/container control types that we'll use as a "parent" anchor for the
# hierarchical context in the legend. We pick the nearest ancestor of one of
# these types that has a non-empty Name.
_PARENT_ANCHOR_TYPES: frozenset[str] = frozenset({
    "GroupControl",
    "PaneControl",
    "TabItemControl",
    "WindowControl",
    "ToolBarControl",
    "DataGridControl",
    "TableControl",
    "HeaderControl",
})

# Goal-keyword stop words (cheap heuristic — we want nouns, not verbs / glue).
# Ranking: foreground window elements must outrank background sidebar chrome.
_FOREGROUND_SCORE_BOOST = 150.0
# Background navigation chrome that steals cap slots on busy EHR screens.
_BACKGROUND_TREE_TEXT_PENALTY = 35.0
# Modal / dialog parent names (case-insensitive substring).
_DIALOG_PARENT_HINTS: tuple[str, ...] = (
    "add user",
    "edit user",
    "new user",
    "dialog",
    "wizard",
    "popup",
)

_GOAL_STOP_WORDS: frozenset[str] = frozenset({
    "the", "a", "an", "to", "and", "or", "in", "on", "with", "for", "of",
    "by", "at", "from", "into", "as", "is", "are", "be", "click", "open",
    "navigate", "go", "fill", "enter", "type", "press", "select", "choose",
    "set", "use", "show", "display", "find", "search", "make", "do", "run",
    "start", "stop", "close", "save", "load", "submit", "send", "perform",
    "this", "that", "these", "those", "it", "then", "next", "after", "before",
})


class Observer:
    """Takes a screenshot of the primary monitor and walks the UIA tree."""

    def __init__(
        self,
        *,
        min_element_size: int,
        max_elements: int,
        hard_max_elements: int = 120,
        depth_limit: int = 15,
        skip_disabled: bool = True,
        dynamic_cap: bool = True,
        filter_profile: str = "default",
        ocr_enabled: bool = False,
        ocr_max_calls: int = 10,
    ) -> None:
        self.min_element_size = min_element_size
        self.max_elements = max_elements
        self.hard_max_elements = hard_max_elements
        self.depth_limit = depth_limit
        self.skip_disabled = skip_disabled
        self.dynamic_cap = dynamic_cap
        self.filter_profile = filter_profile
        self.ocr_enabled = ocr_enabled
        self.ocr_max_calls = ocr_max_calls

        # Lazy OCR helper — only built if enabled and on first use.
        self._ocr = None

        # REQ-4: last-known foreground window for MMC focus-loss fallback.
        # After any action in an MMC snap-in, GetForegroundControl() can
        # transiently return the Desktop (Progman), making all MMC elements
        # appear as background and causing the dynamic cap to drop them.
        # We remember the last real foreground so we can reinstate it when
        # the Desktop steals the foreground momentarily.
        self._last_fg_top = None  # UIA control object
        self._last_fg_window_name: str = ""

    # ── public API ───────────────────────────────────────────────────────────

    def observe(self, *, goal: str | None = None) -> Observation:
        """Snapshot the desktop and return a filtered, ranked element list.

        `goal` is used purely for ranking — pass it whenever you have it so
        relevant elements get priority in the dynamic cap.
        """
        t0 = time.perf_counter()
        screenshot_bytes, width, height = self.screenshot()
        screen_bounds = BoundingRect(left=0, top=0, right=width, bottom=height)

        # Stage 1: harvest (filter at the source)
        harvested, raw_count, fg_window_name = self._harvest(screen_bounds=screen_bounds)

        # Stage 2: cleanup (dedupe, drop disabled, drop containers w/o value)
        keywords = _extract_goal_keywords(goal or "")
        cleaned = self._cleanup(harvested, goal_keywords=keywords)

        # Stage 3: enrich + rank + cap
        self._enrich_all(cleaned)
        self._combo_display_fill(cleaned, screenshot_bytes)
        fg_count = sum(1 for el in cleaned if el.is_foreground_window)
        cap = self._dynamic_cap(len(cleaned), foreground_count=fg_count)
        ranked = self._rank_and_cap(cleaned, cap=cap, goal_keywords=keywords,
                                    screen_area=width * height)

        # Optional P1: OCR fallback for unnamed interactables
        if self.ocr_enabled:
            self._ocr_fill(ranked, screenshot_bytes)

        # Final pass: re-sort by reading order so [N] is intuitive.
        ranked.sort(key=lambda el: (el.rect.top, el.rect.left))
        for i, el in enumerate(ranked, start=1):
            el.index = i

        # Scroll / viewport awareness — populate metadata footer hint.
        fg_kept = sum(1 for el in ranked if el.is_foreground_window)
        metadata = ObservationMetadata(
            raw_count=raw_count,
            after_harvest_count=len(harvested),
            after_cleanup_count=len(cleaned),
            final_count=len(ranked),
            foreground_window_name=fg_window_name,
            foreground_element_count=fg_kept,
            background_element_count=len(ranked) - fg_kept,
        )
        self._detect_scroll_awareness(harvested, cleaned, ranked, metadata)

        dt_ms = (time.perf_counter() - t0) * 1000
        logger.info(
            "Observer: %d kept (raw=%d harvest=%d cleanup=%d cap=%d fg=%d/%d '%s') in %.0fms (screen %dx%d)",
            len(ranked), raw_count, len(harvested), len(cleaned), cap,
            fg_kept, fg_count, fg_window_name or "(none)", dt_ms, width, height,
        )

        return Observation(
            screenshot_png=screenshot_bytes,
            annotated_png=screenshot_bytes,
            elements=ranked,
            screen_width=width,
            screen_height=height,
            metadata=metadata,
        )

    # ── screenshot ───────────────────────────────────────────────────────────

    @staticmethod
    def screenshot() -> tuple[bytes, int, int]:
        """Grab the primary monitor as PNG bytes + (width, height).

        Exposed as a static method so wait.py / verification.py can poll
        screenshots without instantiating an Observer.
        """
        with mss.mss() as sct:
            mon = sct.monitors[1]
            shot = sct.grab(mon)
            img = Image.frombytes("RGB", shot.size, shot.bgra, "raw", "BGRX")
            buf = io.BytesIO()
            img.save(buf, format="PNG", optimize=False, compress_level=1)
            return buf.getvalue(), shot.width, shot.height

    @staticmethod
    def screenshot_raw_rgb() -> tuple[bytes, int, int] | None:
        """Fast path for the smart-wait poll loop — raw BGRA bytes, no PNG.

        Returns None if the screenshot fails for any reason (we don't want
        the wait loop to crash).
        """
        try:
            with mss.mss() as sct:
                mon = sct.monitors[1]
                shot = sct.grab(mon)
                return bytes(shot.bgra), shot.width, shot.height
        except Exception:  # noqa: BLE001
            return None

    # ── Stage 1: harvest ─────────────────────────────────────────────────────

    def _harvest(
        self, *, screen_bounds: BoundingRect,
    ) -> tuple[list[UIAElement], int, str]:
        """Walk every visible top-level window, returning candidate elements
        plus the raw count of nodes we *visited* (for the metadata footer).
        """
        try:
            import uiautomation as auto  # type: ignore  # noqa: F401
        except ImportError:
            logger.warn("uiautomation not installed; UIA scan returns empty list (non-Windows or missing dep)")
            return [], 0, ""
        except Exception as exc:  # noqa: BLE001
            logger.warn("uiautomation init failed: %s", exc)
            return [], 0, ""

        try:
            import uiautomation as auto  # type: ignore
            root = auto.GetRootControl()
            top_windows = list(root.GetChildren())
        except Exception as exc:  # noqa: BLE001
            logger.warn("Failed to enumerate root UIA controls: %s", exc)
            return [], 0, ""

        fg_top, fg_window_name = _resolve_foreground_top_level(auto)

        # REQ-4: MMC focus-loss fallback.
        # When the Desktop (Progman/WorkerW) becomes the "foreground" after an
        # MMC action, treat the last known real window as foreground — provided
        # it is still visible on screen.
        if _is_desktop_foreground(fg_top) and self._last_fg_top is not None:
            if _is_window_still_visible(self._last_fg_top):
                logger.debug(
                    "Foreground is Desktop — reinstating last known fg window: '%s'",
                    self._last_fg_window_name,
                )
                fg_top = self._last_fg_top
                fg_window_name = self._last_fg_window_name
            else:
                # Previous window is gone; clear stale cache.
                self._last_fg_top = None
                self._last_fg_window_name = ""
        elif fg_top is not None and fg_window_name:
            # Update cache with the current real foreground.
            self._last_fg_top = fg_top
            self._last_fg_window_name = fg_window_name

        collected: list[UIAElement] = []
        visited = 0
        for window in top_windows:
            try:
                if self._should_skip_window(window):
                    continue
                is_fg = _is_same_top_level_window(window, fg_top)
                visited += self._walk_window(
                    window=window,
                    screen_bounds=screen_bounds,
                    collected=collected,
                    top_level_window_name=_window_title(window),
                    is_foreground_window=is_fg,
                )
            except Exception as exc:  # noqa: BLE001
                logger.debug("UIA walk failed for window: %s", exc)
                continue
        return collected, visited, fg_window_name

    def _walk_window(
        self,
        *,
        window,
        screen_bounds: BoundingRect,
        collected: list[UIAElement],
        top_level_window_name: str = "",
        is_foreground_window: bool = False,
    ) -> int:
        """Iterative DFS over one top-level window.

        Stack entries are (node, depth, parent_name, parent_type).
        We track the nearest *named* group ancestor — that's what shows up in
        the legend's "(in 'Login Form')" suffix.

        Returns the number of nodes visited (for metadata).
        """
        visited = 0
        # The window itself counts as the outermost parent anchor; below it
        # we look for nearer Group/Pane/Tab parents.
        try:
            root_name = (window.Name or "").strip()
            root_type = _friendly_type(window.ControlTypeName)
        except Exception:  # noqa: BLE001
            root_name, root_type = "", ""

        stack: list[tuple[object, int, str, str]] = [(window, 0, root_name, root_type)]
        while stack:
            node, depth, parent_name, parent_type = stack.pop()
            visited += 1

            try:
                control_type = node.ControlTypeName
            except Exception:  # noqa: BLE001
                continue

            # Stage-1 hard skips: known-noise control types
            if control_type in _NOISE_RECURSE:
                continue

            # Capture this node (or not) BEFORE deciding whether to recurse,
            # so containers like GroupControl still get walked into.
            captured = self._try_capture(
                node=node,
                control_type=control_type,
                screen_bounds=screen_bounds,
                depth=depth,
                parent_name=parent_name,
                parent_type=parent_type,
                top_level_window_name=top_level_window_name,
                is_foreground_window=is_foreground_window,
            )
            if captured is not None:
                collected.append(captured)

            # Depth limit guards against pathological WPF trees with 50+ nested panels.
            if depth >= self.depth_limit:
                continue

            try:
                children = list(node.GetChildren())
            except Exception:  # noqa: BLE001
                continue

            # If this node is a meaningful named group, it becomes the new
            # parent context for its children.
            next_parent_name, next_parent_type = parent_name, parent_type
            if control_type in _PARENT_ANCHOR_TYPES:
                try:
                    nm = (node.Name or "").strip()
                except Exception:  # noqa: BLE001
                    nm = ""
                if nm:
                    next_parent_name = nm
                    next_parent_type = _friendly_type(control_type)

            # Push children in reverse so DFS order matches reading order.
            for child in reversed(children):
                stack.append((child, depth + 1, next_parent_name, next_parent_type))
        return visited

    def _try_capture(
        self,
        *,
        node,
        control_type: str,
        screen_bounds: BoundingRect,
        depth: int,
        parent_name: str,
        parent_type: str,
        top_level_window_name: str = "",
        is_foreground_window: bool = False,
    ) -> UIAElement | None:
        """Return a `UIAElement` if this node passes Stage 1, else None."""
        if control_type in _NOISE_CAPTURE:
            return None
        if control_type not in _INTERACTABLE_CONTROL_TYPES:
            return None

        try:
            r = node.BoundingRectangle
        except Exception:  # noqa: BLE001
            return None
        if r is None:
            return None

        rect = BoundingRect(
            left=int(r.left), top=int(r.top), right=int(r.right), bottom=int(r.bottom),
        )

        # Degenerate rect (0,0,0,0) — common in MMC SysTreeView32/SysListView32.
        # Try the parent control's rect as a fallback instead of discarding.
        if rect.width <= 0 or rect.height <= 0:
            try:
                pr = node.GetParentControl().BoundingRectangle
                if pr is not None and pr.width() > 0 and pr.height() > 0:
                    rect = BoundingRect(
                        left=int(pr.left), top=int(pr.top),
                        right=int(pr.right), bottom=int(pr.bottom),
                    )
                else:
                    return None
            except Exception:  # noqa: BLE001
                return None

        # Relaxed minimum size for MMC tree/list controls whose UIA rows are
        # reported smaller than the general 8px floor.
        min_size = (
            _MMC_MIN_ELEMENT_SIZE
            if control_type in _SMALL_ELEMENT_CONTROL_TYPES
            else self.min_element_size
        )
        if rect.width < min_size or rect.height < min_size:
            return None

        # Fully off the primary monitor
        if rect.right <= screen_bounds.left or rect.bottom <= screen_bounds.top:
            return None
        if rect.left >= screen_bounds.right or rect.top >= screen_bounds.bottom:
            return None

        try:
            if bool(node.IsOffscreen):
                return None
        except Exception:  # noqa: BLE001
            pass

        try:
            name = (node.Name or "").strip()
            automation_id = (node.AutomationId or "").strip()
            class_name = (node.ClassName or "").strip()
            is_enabled = bool(node.IsEnabled)
        except Exception:  # noqa: BLE001
            return None

        return UIAElement(
            index=0,
            name=name,
            control_type=_friendly_type(control_type),
            automation_id=automation_id,
            class_name=class_name,
            rect=rect,
            is_enabled=is_enabled,
            handle=node,
            parent_name=parent_name,
            parent_type=parent_type,
            depth=depth,
            is_foreground_window=is_foreground_window,
            top_level_window_name=top_level_window_name,
        )

    def _should_skip_window(self, window) -> bool:
        try:
            class_name = (window.ClassName or "").strip()
            name = (window.Name or "").strip()
        except Exception:  # noqa: BLE001
            return False

        if class_name in _SKIP_WINDOW_CLASSES:
            return True
        for prefix in _SKIP_WINDOW_NAME_PREFIXES:
            if name.startswith(prefix):
                return True

        # Off-screen / zero-size windows
        try:
            r = window.BoundingRectangle
            if r is None:
                return True
            if r.width() <= 0 or r.height() <= 0:
                return True
            if bool(window.IsOffscreen):
                return True
        except Exception:  # noqa: BLE001
            return False
        return False

    # ── Stage 2: cleanup ─────────────────────────────────────────────────────

    def _cleanup(
        self,
        elements: list[UIAElement],
        *,
        goal_keywords: list[str],
    ) -> list[UIAElement]:
        """Dedupe overlapping captures and drop disabled noise."""
        # Sort by (depth, area DESC) so when we dedupe we keep the shallower/
        # larger one first — those tend to be the "real" element.
        elements.sort(key=lambda el: (el.depth, -el.rect.width * el.rect.height))

        result: list[UIAElement] = []
        # Bucket by (control_type, normalized_name) so the O(n²) IoU check
        # only runs within tiny buckets, not across the full list.
        buckets: dict[tuple[str, str], list[UIAElement]] = {}
        for el in elements:
            # Skip disabled unless the goal explicitly references this element.
            # Exception: tree/list items in MMC (and many Win32 apps) report
            # IsEnabled=False for every unselected row — they ARE clickable.
            # Never drop them based on enabled state alone.
            if self.skip_disabled and not el.is_enabled:
                if el.control_type in {
                    "TreeItem", "ListItem", "TreeControl", "ListControl",
                }:
                    pass  # always keep — "disabled" here means "not selected"
                elif not _is_goal_relevant(el, goal_keywords):
                    continue

            key = (el.control_type, el.name.lower())
            kept_for_key = buckets.get(key, [])
            if any(_iou(el.rect, prev.rect) > 0.8 for prev in kept_for_key):
                continue
            kept_for_key.append(el)
            buckets[key] = kept_for_key
            result.append(el)
        return result

    # ── Stage 3a: enrichment ─────────────────────────────────────────────────

    def _enrich_all(self, elements: list[UIAElement]) -> None:
        """Read live UIA pattern state into each element.

        Pattern probes are wrapped in broad try/except — UIA throws on stale
        handles, COM hiccups, and disconnected processes. We never let one
        bad probe drop an entire element from the legend.
        """
        for el in elements:
            self._enrich_one(el)

    @staticmethod
    def _enrich_one(el: UIAElement) -> None:
        handle = el.handle
        if handle is None:
            return

        # Pattern availability is cheap — single boolean probe.
        try:
            el.has_invoke_pattern = bool(handle.IsInvokePatternAvailable())
        except Exception:  # noqa: BLE001
            pass
        try:
            el.has_value_pattern = bool(handle.IsValuePatternAvailable())
        except Exception:  # noqa: BLE001
            pass
        try:
            el.has_toggle_pattern = bool(handle.IsTogglePatternAvailable())
        except Exception:  # noqa: BLE001
            pass
        try:
            el.has_expand_collapse_pattern = bool(handle.IsExpandCollapsePatternAvailable())
        except Exception:  # noqa: BLE001
            pass
        try:
            el.has_selection_item_pattern = bool(handle.IsSelectionItemPatternAvailable())
        except Exception:  # noqa: BLE001
            pass

        # ComboBox display text — use SelectionPattern first (reflects actual live
        # selection even when ValuePattern.Value is stale), then fall back to
        # LegacyIAccessible / ValuePattern / children.
        if el.control_type == "ComboBox":
            _read_combo_selection_value(el, handle)
            if not _combo_has_readable_value(el):
                _read_combo_display_value(el, handle)

        # Now pull the live state if the pattern is there (non-ComboBox paths).
        if el.control_type != "ComboBox" and el.has_value_pattern and el.current_value is None:
            try:
                value = handle.GetValuePattern().Value
                el.current_value = str(value) if value is not None else ""
            except Exception:  # noqa: BLE001
                el.current_value = None

        if el.has_toggle_pattern:
            try:
                state = handle.GetTogglePattern().ToggleState
                # uiautomation returns 0 (off), 1 (on), 2 (indeterminate)
                el.toggle_state = {0: "unchecked", 1: "checked", 2: "indeterminate"}.get(int(state), None)
            except Exception:  # noqa: BLE001
                el.toggle_state = None

        if el.has_expand_collapse_pattern:
            try:
                state = handle.GetExpandCollapsePattern().ExpandCollapseState
                # 0=collapsed, 1=expanded, 2=partially, 3=leaf
                el.expand_state = {
                    0: "collapsed", 1: "expanded", 2: "partially", 3: "leaf",
                }.get(int(state), None)
            except Exception:  # noqa: BLE001
                el.expand_state = None

        if el.has_selection_item_pattern:
            try:
                el.is_selected = bool(handle.GetSelectionItemPattern().IsSelected)
            except Exception:  # noqa: BLE001
                el.is_selected = None

        # RangeValuePattern — sliders, scrollbars (some apps).
        try:
            if handle.IsRangeValuePatternAvailable():
                p = handle.GetRangeValuePattern()
                el.range_value = (float(p.Value), float(p.Minimum), float(p.Maximum))
        except Exception:  # noqa: BLE001
            pass

    # ── Stage 3b: rank + cap ─────────────────────────────────────────────────

    def _dynamic_cap(self, n: int, *, foreground_count: int = 0) -> int:
        """Pick a cap based on screen complexity (see R6 in the spec)."""
        if not self.dynamic_cap:
            return self.max_elements
        if n <= 40:
            base = n
        elif n <= 80:
            base = min(70, self.hard_max_elements)
        elif n <= 120:
            base = min(90, self.hard_max_elements)
        elif n <= 200:
            base = min(110, self.hard_max_elements)
        else:
            base = self.hard_max_elements

        # When a modal/dialog is open, many form fields compete with the
        # background tree — use the full hard cap so foreground reservation
        # has enough room.
        if foreground_count >= 25:
            base = max(base, self.hard_max_elements)
        elif foreground_count >= 12:
            base = max(base, min(self.hard_max_elements, base + 20))
        return base

    def _rank_and_cap(
        self,
        elements: list[UIAElement],
        *,
        cap: int,
        goal_keywords: list[str],
        screen_area: int,
    ) -> list[UIAElement]:
        """Score elements and apply cap with foreground-window reservation.

        Background sidebar TreeItems often outnumber a dialog's Edit fields.
        A single global sort lets chrome "win" slots 1–120 while License
        Number never gets a label. We keep every foreground element that fits
        in `cap`, then fill any remaining slots from the background list.
        """
        for el in elements:
            el.rank_score = _score_element(
                el, goal_keywords=goal_keywords, screen_area=screen_area,
            )

        sort_key = lambda el: (-el.rank_score, el.rect.top, el.rect.left)  # noqa: E731

        foreground = [el for el in elements if el.is_foreground_window]
        background = [el for el in elements if not el.is_foreground_window]
        foreground.sort(key=sort_key)
        background.sort(key=sort_key)

        if foreground:
            if len(foreground) <= cap:
                remaining = cap - len(foreground)
                return foreground + background[:remaining]
            return foreground[:cap]

        return sorted(elements, key=sort_key)[:cap]

    # ── Stage 3c: scroll awareness (P1) ─────────────────────────────────────

    def _detect_scroll_awareness(
        self,
        harvested: list[UIAElement],
        cleaned: list[UIAElement],
        kept: list[UIAElement],
        metadata: ObservationMetadata,
    ) -> None:
        """Surface a "there's more below the fold" hint when we can detect one.

        Two signals:
          1. Elements that were captured but dropped because they're clipped
             outside their scroll container's bounds.
          2. UIA ScrollPattern on container elements with VerticalScrollPercent < 100.
        """
        # Count captured elements that didn't survive Stage 2/3 — those are
        # "potentially missed" elements. We only mention it if it's a lot
        # bigger than the kept set (otherwise it's just normal dedup).
        dropped = len(harvested) - len(kept)
        if dropped <= max(20, len(kept) // 4):
            return

        kept_set = {id(el) for el in kept}
        clipped = sum(1 for el in cleaned if id(el) not in kept_set)
        metadata.clipped_elements_count = clipped

        if clipped >= 10:
            metadata.has_scrollable_below_fold = True
            metadata.scroll_hint = (
                f"~{clipped} more elements were detected but dropped by the cap. "
                "If you can't find a target, try scrolling or refining the screen."
            )

    # ── ComboBox display value (children + OCR + unreadable marker) ─────────

    def _combo_display_fill(self, elements: list[UIAElement], screenshot_png: bytes) -> None:
        """Ensure every ComboBox has current_value set for the legend.

        Runs child-text reads (in enrich), then OCR on still-empty combos, then
        marks the remainder as COMBO_VALUE_UNREADABLE so the model does not
        interpret missing data as an empty field.
        """
        need_ocr = [
            el for el in elements
            if el.control_type == "ComboBox" and not _combo_has_readable_value(el)
        ]
        if need_ocr:
            if self._ocr is None:
                try:
                    from .ocr_helper import OCRHelper
                    self._ocr = OCRHelper()
                except Exception as exc:  # noqa: BLE001
                    logger.debug("OCR helper unavailable for combos: %s", exc)
                    self._ocr = False
            if self._ocr is not False:
                try:
                    img = Image.open(io.BytesIO(screenshot_png)).convert("RGB")
                except Exception:  # noqa: BLE001
                    img = None
                if img is not None:
                    need_ocr.sort(
                        key=lambda el: (el.is_foreground_window, el.rect.width * el.rect.height),
                        reverse=True,
                    )
                    for el in need_ocr[:_MAX_COMBO_OCR_PER_OBSERVE]:
                        if _combo_has_readable_value(el):
                            continue
                        text = self._ocr.read_rect(img, el.rect)  # type: ignore[union-attr]
                        if text and _looks_like_combo_selection(text):
                            el.current_value = text.strip()

        for el in elements:
            if el.control_type == "ComboBox" and not _combo_has_readable_value(el):
                el.current_value = COMBO_VALUE_UNREADABLE

    # ── P1: OCR fallback for unnamed interactables ──────────────────────────

    def _ocr_fill(self, elements: list[UIAElement], screenshot_png: bytes) -> None:
        """Run OCR over unnamed Button/Edit/Custom elements (cost-capped)."""
        if self._ocr is None:
            try:
                from .ocr_helper import OCRHelper
                self._ocr = OCRHelper()
            except Exception as exc:  # noqa: BLE001
                logger.debug("OCR helper unavailable: %s", exc)
                self._ocr = False  # sentinel: don't try again
                return
        if self._ocr is False:
            return

        candidates = [
            el for el in elements
            if el.name == ""
            and el.control_type in _HIGH_VALUE_TYPES
            and (el.has_invoke_pattern or el.has_value_pattern)
        ]
        if not candidates:
            return

        # Largest first — gives the user-visible buttons priority within budget.
        # Foreground unnamed fields first — dialog inputs beat background chrome.
        candidates.sort(
            key=lambda el: (el.is_foreground_window, el.rect.width * el.rect.height),
            reverse=True,
        )
        budget = max(0, self.ocr_max_calls)

        try:
            img = Image.open(io.BytesIO(screenshot_png)).convert("RGB")
        except Exception:  # noqa: BLE001
            return

        for el in candidates[:budget]:
            text = self._ocr.read_rect(img, el.rect)
            if text:
                el.name = f"[OCR] {text}"
                el.confidence_score = 0.7


# ── helpers (module-level) ──────────────────────────────────────────────────


def _read_combo_selection_value(el: UIAElement, handle) -> None:
    """Read the live selected item via SelectionPattern (most accurate for WinForms/WPF).

    SelectionPattern.GetSelection() returns the currently highlighted ListItem,
    which is updated immediately after SelectionItemPattern.Select() or a
    keyboard commit — whereas ValuePattern.Value is often stale.
    """
    try:
        if handle.IsSelectionPatternAvailable():
            items = handle.GetSelectionPattern().GetSelection()
            if items:
                name = (items[0].Name or "").strip()
                if _looks_like_combo_selection(name):
                    el.current_value = name
                    return
    except Exception:  # noqa: BLE001
        pass


def _combo_has_readable_value(el: UIAElement) -> bool:
    v = el.current_value
    return bool(v and v.strip() and v != COMBO_VALUE_UNREADABLE)


def _looks_like_combo_selection(text: str) -> bool:
    s = text.strip()
    if not s or len(s) > 80:
        return False
    low = s.lower()
    return low not in {"combo", "combobox", "dropdown", ""}


def _read_combo_display_value(el: UIAElement, handle) -> None:
    """Populate `current_value` for ComboBox from LegacyIAccessible / ValuePattern.

    NOTE: _read_combo_children_text is intentionally NOT used here.
    WPF ComboBoxes expose ALL their ListItem children in the UIA tree even
    when collapsed, so walking descendants and returning the longest text
    picks unselected options (e.g. "Obstetrics/Gynecology" beats "Cardiology")
    and poisons the legend. SelectionPattern (called before this function) is
    the only reliable source for which item is currently selected.
    """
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
                        el.current_value = s
                        return
    except Exception:  # noqa: BLE001
        pass
    try:
        if handle.IsValuePatternAvailable():
            v = handle.GetValuePattern().Value
            if v is not None:
                s = str(v).strip()
                if _looks_like_combo_selection(s):
                    el.current_value = s
                    return
    except Exception:  # noqa: BLE001
        pass
    try:
        name = (handle.Name or "").strip()
        if _looks_like_combo_selection(name):
            el.current_value = name
            return
    except Exception:  # noqa: BLE001
        pass


def _read_combo_children_text(handle, *, max_depth: int = 4) -> str | None:
    """Read visible selection text from Text/Edit descendants of a ComboBox."""
    stack: list[tuple[object, int]] = [(handle, 0)]
    candidates: list[str] = []
    while stack:
        node, depth = stack.pop()
        if depth > max_depth:
            continue
        try:
            ct = node.ControlTypeName  # type: ignore[union-attr]
            if ct in ("TextControl", "EditControl"):
                for attr in ("Name", "Value"):
                    try:
                        raw = getattr(node, attr, None)
                    except Exception:  # noqa: BLE001
                        raw = None
                    if raw is not None:
                        s = str(raw).strip()
                        if _looks_like_combo_selection(s):
                            candidates.append(s)
            children = list(node.GetChildren())  # type: ignore[union-attr]
        except Exception:  # noqa: BLE001
            children = []
        for child in reversed(children):
            stack.append((child, depth + 1))
    if not candidates:
        return None
    return max(candidates, key=len)


def _window_title(window) -> str:
    try:
        return (window.Name or "").strip()
    except Exception:  # noqa: BLE001
        return ""


def _resolve_foreground_top_level(auto) -> tuple[object | None, str]:
    """Return (top_level_control, title) for the active foreground window."""
    try:
        fg = auto.GetForegroundControl()
    except Exception:  # noqa: BLE001
        return None, ""
    if fg is None:
        return None, ""
    try:
        top = fg.GetTopLevelControl()
    except Exception:  # noqa: BLE001
        top = fg
    if top is None:
        return None, ""
    return top, _window_title(top)


# Desktop / shell class names that indicate the foreground is not a real app
# window but the Windows shell surface (Progman = desktop wallpaper process,
# WorkerW = background worker, Program Manager = taskbar/desktop manager).
_DESKTOP_CLASS_NAMES: frozenset[str] = frozenset({
    "Progman",
    "WorkerW",
    "Shell_TrayWnd",
    "Shell_SecondaryTrayWnd",
})
_DESKTOP_WINDOW_NAMES: frozenset[str] = frozenset({
    "Program Manager",
    "Desktop",
})


def _is_desktop_foreground(fg_top) -> bool:
    """Return True if the foreground control is the Windows shell desktop surface."""
    if fg_top is None:
        return True  # no foreground at all — treat as "desktop stole focus"
    try:
        cls = (fg_top.ClassName or "").strip()
        name = (fg_top.Name or "").strip()
        return cls in _DESKTOP_CLASS_NAMES or name in _DESKTOP_WINDOW_NAMES
    except Exception:  # noqa: BLE001
        return False


def _is_window_still_visible(window) -> bool:
    """Return True if `window` is a live, on-screen, non-offscreen UIA control."""
    try:
        if bool(window.IsOffscreen):
            return False
        r = window.BoundingRectangle
        if r is None:
            return False
        return r.width() > 0 and r.height() > 0
    except Exception:  # noqa: BLE001
        return False


def _is_same_top_level_window(window, fg_top) -> bool:
    """True if `window` is the same top-level HWND as the foreground window."""
    if fg_top is None:
        return False
    try:
        h1 = window.NativeWindowHandle
        h2 = fg_top.NativeWindowHandle
        if h1 and h2:
            return int(h1) == int(h2)
    except Exception:  # noqa: BLE001
        pass
    try:
        return _window_title(window) == _window_title(fg_top) and (
            (window.ClassName or "") == (fg_top.ClassName or "")
        )
    except Exception:  # noqa: BLE001
        return False


def _friendly_type(control_type: str) -> str:
    """Strip the 'Control' suffix for cleaner display."""
    if not control_type:
        return ""
    return control_type[:-7] if control_type.endswith("Control") else control_type


def _iou(a: BoundingRect, b: BoundingRect) -> float:
    """Intersection-over-union of two rects."""
    ix1 = max(a.left, b.left)
    iy1 = max(a.top, b.top)
    ix2 = min(a.right, b.right)
    iy2 = min(a.bottom, b.bottom)
    iw = max(0, ix2 - ix1)
    ih = max(0, iy2 - iy1)
    inter = iw * ih
    if inter == 0:
        return 0.0
    area_a = max(0, a.right - a.left) * max(0, a.bottom - a.top)
    area_b = max(0, b.right - b.left) * max(0, b.bottom - b.top)
    union = area_a + area_b - inter
    if union <= 0:
        return 0.0
    return inter / union


_WORD_RE = re.compile(r"[A-Za-z0-9_]+")


def _extract_goal_keywords(goal: str) -> list[str]:
    """Lower-case content words from the goal, with stop words removed."""
    if not goal:
        return []
    words = [w.lower() for w in _WORD_RE.findall(goal)]
    return [w for w in words if w not in _GOAL_STOP_WORDS and len(w) > 1]


def _is_goal_relevant(el: UIAElement, goal_keywords: Iterable[str]) -> bool:
    """True if any goal keyword appears in the element's name / id / parent."""
    if not goal_keywords:
        return False
    haystack = " ".join((
        el.name, el.automation_id, el.parent_name,
    )).lower()
    return any(kw in haystack for kw in goal_keywords if kw)


def _score_element(
    el: UIAElement,
    *,
    goal_keywords: list[str],
    screen_area: int,
) -> float:
    """Return a relevance score for ranking — higher = more likely target."""
    score = 0.0

    name_lower = el.name.lower()
    parent_lower = el.parent_name.lower()
    top_lower = el.top_level_window_name.lower()

    if el.is_foreground_window:
        score += _FOREGROUND_SCORE_BOOST

    for hint in _DIALOG_PARENT_HINTS:
        if hint in parent_lower or hint in top_lower:
            score += 80.0
            break

    # Goal keyword match — primary driver. Match in name OR parent group.
    for kw in goal_keywords:
        if not kw:
            continue
        if kw in name_lower:
            score += 50
            break
        if kw in parent_lower:
            # Parent match still moves the needle, but less than a direct hit.
            score += 25
            break

    # Pattern bonuses (R2)
    if el.has_value_pattern:
        score += 25
    if el.has_invoke_pattern:
        score += 20
    if el.has_toggle_pattern:
        score += 15

    if el.name:
        score += 10
    if el.automation_id:
        score += 5
    if el.is_enabled:
        score += 10

    # Empty editable field — boost so login forms get attention before the
    # surrounding chrome does.
    if el.has_value_pattern and (el.current_value or "") == "":
        score += 15

    # Penalize giant containers (>25% of the screen) — usually a scroll panel
    # masquerading as an interactable Custom control.
    if screen_area > 0:
        area = el.rect.width * el.rect.height
        if area > 0.25 * screen_area:
            score -= 20

    # Penalize static text vs. real controls
    if el.control_type == "Text":
        score -= 5

    # Background navigation chrome — deprioritize when a dialog is open.
    if not el.is_foreground_window and el.control_type in {"TreeItem", "Text"}:
        score -= _BACKGROUND_TREE_TEXT_PENALTY

    return score
