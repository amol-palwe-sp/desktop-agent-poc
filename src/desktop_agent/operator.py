"""Execute actions on the real desktop.

Preferred path: UIA patterns on the live element handle (InvokePattern for
buttons, ValuePattern for inputs, etc). This is faster, more reliable, and
doesn't move the mouse around.

Fallback path: pyautogui pixel-level clicks for elements that don't expose
an action pattern (legacy Win32, custom-drawn controls, Citrix windows).
"""

from __future__ import annotations

import time

from . import logger
from .types import Action, UIAElement


class Operator:
    """OS-level action dispatcher. Stateless aside from a small key alias map."""

    def __init__(self, *, post_action_delay_sec: float = 0.4) -> None:
        self.post_action_delay_sec = post_action_delay_sec

        # Lazy attributes — set in _ensure_libs() on first execute() call.
        # We don't import at module load so the file is importable on macOS for
        # type-checking / linting without pulling Windows-only deps.
        self._auto = None
        self._pyautogui = None

    # ── public dispatch ──────────────────────────────────────────────────────

    def execute(
        self,
        action: Action,
        element_lookup: dict[int, UIAElement],
    ) -> str:
        """Run one action. Returns a short human-readable result string."""
        self._ensure_libs()

        kind = action.kind
        if kind == "invoke":
            return self._do_invoke(action.target, element_lookup)
        if kind == "type":
            return self._do_type(
                action.target,
                action.text,
                element_lookup,
                clear_first=action.clear_first,
                submit=action.submit,
            )
        if kind == "key":
            return self._do_key(action.keys)
        if kind == "click_xy":
            return self._do_click_xy(action.x, action.y)
        if kind == "double_click":
            return self._do_double_click(action.target, action.x, action.y, element_lookup)
        if kind == "scroll":
            return self._do_scroll(action.target, action.direction, action.amount, element_lookup)
        return f"unsupported action: {kind}"

    # ── individual handlers ──────────────────────────────────────────────────

    def _do_invoke(self, target: int, lookup: dict[int, UIAElement]) -> str:
        element = lookup.get(target)
        if element is None:
            return f"invoke failed: no element [{target}]"

        # 1. Try UIA InvokePattern (the canonical "click this button" call)
        if self._try_uia_invoke(element):
            self._sleep_after()
            return f"invoked [{target}] {element.control_type} '{element.name}' (UIA)"

        # 2. Try toggle/expand patterns for checkboxes, comboboxes, etc.
        if self._try_uia_toggle_or_expand(element):
            self._sleep_after()
            return f"toggled [{target}] {element.control_type} '{element.name}' (UIA)"

        # 3. Last resort: synthesize a real mouse click at the center
        cx, cy = element.rect.center
        self._click_xy_raw(cx, cy)
        self._sleep_after()
        return f"clicked [{target}] {element.control_type} at ({cx},{cy}) (pyautogui fallback)"

    def _do_type(
        self,
        target: int,
        text: str,
        lookup: dict[int, UIAElement],
        *,
        clear_first: bool = True,
        submit: bool = False,
    ) -> str:
        element = lookup.get(target)
        if element is None:
            return f"type failed: no element [{target}]"

        path: str

        # 1. Try UIA ValuePattern — atomic replace, no per-char timing.
        #    SetValue() already overwrites existing content, so `clear_first`
        #    is implicit on this path.
        used_value_pattern = False
        try:
            handle = element.handle
            if handle is not None and handle.IsValuePatternAvailable():
                pattern = handle.GetValuePattern()
                handle.SetFocus()
                pattern.SetValue(text)
                used_value_pattern = True
        except Exception as exc:  # noqa: BLE001
            logger.debug("ValuePattern failed for [%d]: %s", target, exc)

        if used_value_pattern:
            path = "ValuePattern"
        else:
            # 2. Keyboard fallback — click to focus, optionally select-all+delete
            #    so we replace instead of appending, then type the characters.
            cx, cy = element.rect.center
            self._click_xy_raw(cx, cy)
            time.sleep(0.15)
            if clear_first:
                self._pyautogui.hotkey("ctrl", "a")  # type: ignore[union-attr]
                time.sleep(0.05)
                self._pyautogui.press("delete")  # type: ignore[union-attr]
                time.sleep(0.05)
            self._pyautogui.typewrite(text, interval=0.02)  # type: ignore[union-attr]
            path = f"keyboard fallback ({len(text)} chars, clear_first={clear_first})"

        if submit:
            time.sleep(0.1)
            self._pyautogui.press("enter")  # type: ignore[union-attr]
            path += " + Enter"

        self._sleep_after()
        return f"typed into [{target}] via {path}"

    def _do_key(self, keys: str) -> str:
        """Send a key combo like 'enter', 'ctrl+s', 'alt+tab'."""
        if not keys.strip():
            return "key failed: empty keys"
        tokens = [k.strip().lower() for k in keys.split("+") if k.strip()]
        pyautogui = self._pyautogui
        if len(tokens) == 1:
            pyautogui.press(tokens[0])  # type: ignore[union-attr]
        else:
            pyautogui.hotkey(*tokens)  # type: ignore[union-attr]
        self._sleep_after()
        return f"pressed keys: {keys}"

    def _do_click_xy(self, x: int, y: int) -> str:
        self._click_xy_raw(x, y)
        self._sleep_after()
        return f"clicked at ({x},{y}) [raw]"

    def _do_double_click(
        self,
        target: int,
        raw_x: int,
        raw_y: int,
        lookup: dict[int, UIAElement],
    ) -> str:
        """Double-click a numbered element (preferred) or raw coordinates."""
        element = lookup.get(target) if target >= 0 else None

        if element is not None:
            # Try UIA LegacyIAccessiblePattern.DoDefaultAction first — this is
            # the semantic equivalent of a double-click for TreeItems and ListItems
            # in many Win32 applications.
            if self._try_uia_legacy_default_action(element):
                self._sleep_after()
                return f"double-clicked [{target}] '{element.name}' via LegacyIAccessible DoDefaultAction"

            # Fall through to a real OS double-click at the element's center.
            cx, cy = element.rect.center
        else:
            cx, cy = raw_x, raw_y

        self._double_click_xy_raw(cx, cy)
        self._sleep_after()
        tag = f"[{target}] '{element.name}'" if element else f"({cx},{cy})"
        return f"double-clicked {tag} via pyautogui"

    def _do_scroll(
        self,
        target: int,
        direction: str,
        amount: int,
        lookup: dict[int, UIAElement],
    ) -> str:
        if target >= 0 and (element := lookup.get(target)) is not None:
            cx, cy = element.rect.center
            self._pyautogui.moveTo(cx, cy)  # type: ignore[union-attr]
        # negative values scroll down, positive scroll up in pyautogui
        ticks = max(1, amount) * 100
        if direction == "down":
            ticks = -ticks
        self._pyautogui.scroll(ticks)  # type: ignore[union-attr]
        self._sleep_after()
        return f"scrolled {direction} by {amount}"

    # ── UIA helpers ──────────────────────────────────────────────────────────

    def _try_uia_invoke(self, element: UIAElement) -> bool:
        handle = element.handle
        if handle is None:
            return False
        try:
            if handle.IsInvokePatternAvailable():
                handle.SetFocus()
                handle.GetInvokePattern().Invoke()
                return True
        except Exception as exc:  # noqa: BLE001
            logger.debug("InvokePattern failed on '%s': %s", element.name, exc)
        return False

    def _try_uia_toggle_or_expand(self, element: UIAElement) -> bool:
        handle = element.handle
        if handle is None:
            return False
        try:
            if handle.IsTogglePatternAvailable():
                handle.SetFocus()
                handle.GetTogglePattern().Toggle()
                return True
            if handle.IsExpandCollapsePatternAvailable():
                handle.SetFocus()
                handle.GetExpandCollapsePattern().Expand()
                return True
            if handle.IsSelectionItemPatternAvailable():
                handle.SetFocus()
                handle.GetSelectionItemPattern().Select()
                return True
        except Exception as exc:  # noqa: BLE001
            logger.debug("Toggle/Expand pattern failed on '%s': %s", element.name, exc)
        return False

    def _try_uia_legacy_default_action(self, element: UIAElement) -> bool:
        """Trigger LegacyIAccessiblePattern.DoDefaultAction — the semantic
        double-click for TreeItems, ListItems, and hyperlinks in Win32 apps."""
        handle = element.handle
        if handle is None:
            return False
        try:
            if handle.IsLegacyIAccessiblePatternAvailable():
                handle.SetFocus()
                handle.GetLegacyIAccessiblePattern().DoDefaultAction()
                return True
        except Exception as exc:  # noqa: BLE001
            logger.debug("LegacyIAccessible DoDefaultAction failed on '%s': %s", element.name, exc)
        return False

    # ── pyautogui helpers ───────────────────────────────────────────────────

    def _click_xy_raw(self, x: int, y: int) -> None:
        py = self._pyautogui
        py.moveTo(x, y, duration=0.05)  # type: ignore[union-attr]
        py.click(x, y)  # type: ignore[union-attr]

    def _double_click_xy_raw(self, x: int, y: int) -> None:
        py = self._pyautogui
        py.moveTo(x, y, duration=0.05)  # type: ignore[union-attr]
        # pyautogui.doubleClick sends two clicks with the correct OS inter-click
        # interval (~50ms on Windows). Using two separate py.click() calls is
        # NOT a double-click — the inter-click gap is too large.
        py.doubleClick(x, y)  # type: ignore[union-attr]

    def _sleep_after(self) -> None:
        time.sleep(self.post_action_delay_sec)

    # ── lazy import bootstrap ────────────────────────────────────────────────

    def _ensure_libs(self) -> None:
        if self._auto is not None and self._pyautogui is not None:
            return
        try:
            import uiautomation as auto  # type: ignore
            self._auto = auto
        except ImportError:
            # Non-Windows host — UIA paths will all bail to pyautogui fallback
            logger.warn("uiautomation unavailable; only pyautogui actions will work")
            self._auto = False  # sentinel: tried, missing

        import pyautogui  # type: ignore

        # Critical: disable the "fail-safe" abort that triggers when the mouse
        # is dragged to a screen corner. Otherwise long agent runs randomly
        # crash with FailSafeException when the model clicks near (0,0).
        pyautogui.FAILSAFE = False
        pyautogui.PAUSE = 0  # we control pacing ourselves via _sleep_after
        self._pyautogui = pyautogui
