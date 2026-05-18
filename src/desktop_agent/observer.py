"""Capture the desktop state: screenshot + UIA accessibility tree.

The Observer is the "eyes" of the agent. It produces an `Observation` that
combines a raw screenshot with a flat catalog of UIA elements that are
visible, enabled, and large enough to be worth clicking.
"""

from __future__ import annotations

import io
from typing import Iterable

import mss
from PIL import Image

from . import logger
from .types import BoundingRect, Observation, UIAElement


# ── UIA ControlType filter ───────────────────────────────────────────────────
#
# UIA exposes hundreds of control types. We keep only the ones a user would
# typically interact with. Static text ("Text") is included because labels are
# often the only way to identify nearby fields ("the input below 'Email'").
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
    "TreeItemControl",
    "TextControl",
    "DocumentControl",
    "SplitButtonControl",
    "ToolBarControl",
    # WPF/custom controls: DatePicker text boxes, masked-input fields, and any
    # other control that doesn't map to a standard UIA type appear here.
    # Including them ensures they show up in the legend as typed elements rather
    # than forcing the model to guess pixel coordinates.
    "CustomControl",
    "DateTimeControl",
})


class Observer:
    """Takes a screenshot of the primary monitor and walks the UIA tree."""

    def __init__(self, *, min_element_size: int, max_elements: int) -> None:
        self.min_element_size = min_element_size
        self.max_elements = max_elements

    # ── public API ───────────────────────────────────────────────────────────

    def observe(self) -> Observation:
        screenshot_bytes, width, height = self._screenshot_primary()
        elements = self._scan_uia(width=width, height=height)
        logger.info("Observer: %d interactable elements (screen %dx%d)", len(elements), width, height)
        return Observation(
            screenshot_png=screenshot_bytes,
            annotated_png=screenshot_bytes,  # placeholder — annotator replaces this
            elements=elements,
            screen_width=width,
            screen_height=height,
        )

    # ── screenshot via mss (fast, full-screen) ───────────────────────────────

    @staticmethod
    def _screenshot_primary() -> tuple[bytes, int, int]:
        with mss.mss() as sct:
            # monitor index 1 is the primary display; 0 is the union of all displays
            mon = sct.monitors[1]
            shot = sct.grab(mon)
            img = Image.frombytes("RGB", shot.size, shot.bgra, "raw", "BGRX")
            buf = io.BytesIO()
            img.save(buf, format="PNG", optimize=False, compress_level=1)
            return buf.getvalue(), shot.width, shot.height

    # ── UIA tree walk ────────────────────────────────────────────────────────

    def _scan_uia(self, *, width: int, height: int) -> list[UIAElement]:
        """Walk every top-level window and collect interactable descendants.

        We do an iterative BFS rather than recursion because the UIA tree can
        be deep (10k+ nodes in big apps like Excel) and Python's default
        recursion limit will trip on it.
        """

        # Lazy import — uiautomation is Windows-only.
        try:
            import uiautomation as auto  # type: ignore
        except ImportError:
            logger.warn("uiautomation not installed; UIA scan returns empty list (non-Windows or missing dep)")
            return []
        except Exception as exc:  # noqa: BLE001
            logger.warn("uiautomation init failed: %s", exc)
            return []

        screen_bounds = BoundingRect(left=0, top=0, right=width, bottom=height)
        collected: list[UIAElement] = []
        seen_signatures: set[tuple] = set()

        try:
            root = auto.GetRootControl()
            top_windows = list(root.GetChildren())
        except Exception as exc:  # noqa: BLE001
            logger.warn("Failed to enumerate root UIA controls: %s", exc)
            return []

        for window in top_windows:
            try:
                if not self._is_window_visible(window):
                    continue
                self._walk_window(
                    window=window,
                    screen_bounds=screen_bounds,
                    collected=collected,
                    seen_signatures=seen_signatures,
                )
                if len(collected) >= self.max_elements:
                    break
            except Exception as exc:  # noqa: BLE001 — never let one window kill the scan
                logger.debug("UIA walk failed for window: %s", exc)
                continue

        # Sort top-to-bottom, left-to-right — gives stable numbering across runs
        collected.sort(key=lambda el: (el.rect.top, el.rect.left))

        # Assign 1-based indices in sorted order
        for i, el in enumerate(collected[: self.max_elements], start=1):
            el.index = i

        return collected[: self.max_elements]

    def _walk_window(
        self,
        *,
        window,
        screen_bounds: BoundingRect,
        collected: list[UIAElement],
        seen_signatures: set[tuple],
    ) -> None:
        """Iterative BFS over one top-level window's descendants."""
        queue = [window]
        while queue and len(collected) < self.max_elements:
            node = queue.pop(0)

            element = self._try_capture(node, screen_bounds, seen_signatures)
            if element is not None:
                collected.append(element)

            # Cap descent depth implicitly via element budget; we still need
            # children of containers to find the actual buttons/inputs inside.
            try:
                queue.extend(node.GetChildren())
            except Exception:  # noqa: BLE001
                continue

    def _try_capture(
        self,
        node,
        screen_bounds: BoundingRect,
        seen_signatures: set[tuple],
    ) -> UIAElement | None:
        """Return a `UIAElement` if this node looks interactable, else None."""
        try:
            control_type = node.ControlTypeName  # e.g. "ButtonControl"
        except Exception:  # noqa: BLE001
            return None

        if control_type not in _INTERACTABLE_CONTROL_TYPES:
            return None

        try:
            r = node.BoundingRectangle  # uiautomation.Rect
        except Exception:  # noqa: BLE001
            return None

        if r is None:
            return None

        rect = BoundingRect(left=int(r.left), top=int(r.top), right=int(r.right), bottom=int(r.bottom))

        if rect.width < self.min_element_size or rect.height < self.min_element_size:
            return None

        # Off-screen / negative coords (e.g. minimized windows)
        if rect.right <= screen_bounds.left or rect.bottom <= screen_bounds.top:
            return None
        if rect.left >= screen_bounds.right or rect.top >= screen_bounds.bottom:
            return None

        try:
            is_offscreen = bool(node.IsOffscreen)
        except Exception:  # noqa: BLE001
            is_offscreen = False
        if is_offscreen:
            return None

        try:
            name = (node.Name or "").strip()
            automation_id = (node.AutomationId or "").strip()
            class_name = (node.ClassName or "").strip()
            is_enabled = bool(node.IsEnabled)
        except Exception:  # noqa: BLE001
            return None

        # De-dupe — UIA sometimes reports the same control via multiple paths
        signature = (control_type, rect.left, rect.top, rect.right, rect.bottom, name)
        if signature in seen_signatures:
            return None
        seen_signatures.add(signature)

        # Strip the "Control" suffix for cleaner display
        friendly_type = control_type[:-7] if control_type.endswith("Control") else control_type

        return UIAElement(
            index=0,  # assigned later in _scan_uia after sorting
            name=name,
            control_type=friendly_type,
            automation_id=automation_id,
            class_name=class_name,
            rect=rect,
            is_enabled=is_enabled,
            handle=node,
        )

    @staticmethod
    def _is_window_visible(window) -> bool:
        try:
            if not window.BoundingRectangle:
                return False
            r = window.BoundingRectangle
            if r.width() <= 0 or r.height() <= 0:
                return False
            return not bool(window.IsOffscreen)
        except Exception:  # noqa: BLE001
            return True  # be permissive — better to scan than skip
