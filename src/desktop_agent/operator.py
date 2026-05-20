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

        # Pre-action handle validation — catches stale / disabled / collapsed
        # handles BEFORE we try to drive them and crash on the COM exception.
        # We only validate actions that reference an element by index; raw
        # coordinate actions (click_xy / key) skip this path.
        target = _get_target_index(action)
        if target is not None and target >= 0:
            element = element_lookup.get(target)
            err = self._validate_handle(element, target)
            if err is not None:
                logger.warn("Pre-action validation failed: %s", err)
                return err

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
        if kind == "select":
            return self._do_select(action.target, action.text, element_lookup)
        if kind == "toggle":
            return self._do_toggle(action.target, element_lookup)
        return f"unsupported action: {kind}"

    # ── pre-action validation ────────────────────────────────────────────────

    @staticmethod
    def _validate_handle(element: UIAElement | None, target: int) -> str | None:
        """Return None when the element is safe to drive, else an error string.

        Probing the live UIA handle is the only reliable way to know whether
        it went stale between observe and execute — a closed window, a
        re-rendered list, or a navigation that recycled the control will
        cause `.Name` access to throw an OSError/COM error.
        """
        if element is None:
            return f"action skipped: no element [{target}] in current observation"
        handle = element.handle
        if handle is None:
            return f"action skipped: element [{target}] has no UIA handle"

        # Touch a cheap property — if the handle is stale this throws.
        try:
            _ = handle.Name
        except Exception as exc:  # noqa: BLE001
            return (
                f"action skipped: element [{target}] handle is stale "
                f"(re-observe to get fresh handles): {exc}"
            )

        try:
            if not bool(handle.IsEnabled):
                # MMC (and some Win32) tree/list controls report IsEnabled=False
                # for every item that is not the *currently selected* row.
                # The items are fully clickable — "disabled" here means
                # "not selected", not "not interactable".  Skipping them would
                # make the entire MMC tree inaccessible.
                if element.control_type not in {
                    "TreeItem", "ListItem", "TreeControl", "ListControl",
                }:
                    return f"action skipped: element [{target}] '{element.name}' is disabled"
        except Exception:  # noqa: BLE001
            # IsEnabled probe failing doesn't necessarily mean the handle is
            # dead — we already passed the Name probe. Fall through.
            pass

        try:
            if bool(handle.IsOffscreen):
                return f"action skipped: element [{target}] '{element.name}' is off-screen"
        except Exception:  # noqa: BLE001
            pass

        try:
            r = handle.BoundingRectangle
            if r is None:
                return f"action skipped: element [{target}] '{element.name}' has no bounding rect"
            w = r.right - r.left
            h = r.bottom - r.top
            if w < 2 or h < 2:
                return f"action skipped: element [{target}] '{element.name}' is collapsed (size {w}x{h})"
        except Exception:  # noqa: BLE001
            # Rect read failure is a soft signal — let the action try and fail
            # downstream if needed.
            pass

        return None

    # ── individual handlers ──────────────────────────────────────────────────

    def _do_invoke(self, target: int, lookup: dict[int, UIAElement]) -> str:
        element = lookup.get(target)
        if element is None:
            return f"invoke failed: no element [{target}]"

        # CheckBoxes: center-click via pyautogui misses the small box glyph.
        if element.control_type == "CheckBox":
            return self._do_toggle(target, lookup)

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

    def _do_toggle(self, target: int, lookup: dict[int, UIAElement]) -> str:
        """Check/uncheck a CheckBox or a checklist row (Roles dialog, etc.)."""
        element = lookup.get(target)
        if element is None:
            return f"toggle failed: no element [{target}]"

        drive_handle = self._find_checkbox_handle(element)
        label = element.name or "(unnamed)"
        ctrl = element.control_type

        # 1. TogglePattern on the CheckBox (or nested CheckBox in a ListItem row).
        if drive_handle is not None and self._try_uia_toggle_on_handle(drive_handle):
            self._sleep_after()
            return f"toggled [{target}] CheckBox '{label}' (TogglePattern)"

        # 2. Legacy DoDefaultAction — common on WinForms checklist rows.
        if drive_handle is not None and self._try_uia_legacy_on_handle(drive_handle):
            self._sleep_after()
            return f"toggled [{target}] CheckBox '{label}' (LegacyIAccessible)"

        if self._try_uia_legacy_default_action(element):
            self._sleep_after()
            return f"toggled [{target}] {ctrl} '{label}' (LegacyIAccessible)"

        # 3. SelectionItemPattern for ListItem rows without an exposed CheckBox.
        if element.control_type == "ListItem" and self._try_uia_selection_item(element):
            self._sleep_after()
            return f"toggled [{target}] ListItem '{label}' (SelectionItem)"

        # 4. Focus + Space (standard checkbox keyboard toggle).
        focus_handle = drive_handle or element.handle
        if focus_handle is not None and self._try_toggle_via_space(focus_handle):
            self._sleep_after()
            return f"toggled [{target}] '{label}' (Space)"

        # 5. Click the left edge of the box glyph, not the label center.
        if drive_handle is not None:
            x, y = self._checkbox_click_point_from_handle(drive_handle)
        else:
            x, y = self._checkbox_click_point(element)
        self._click_xy_raw(x, y)
        self._sleep_after()
        return f"toggled [{target}] {ctrl} '{label}' at ({x},{y}) (pyautogui fallback)"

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
            # 2. Keyboard fallback. Two-step focus to maximize the odds the
            #    field receives our keystrokes:
            #      (a) UIA SetFocus() — the framework-native focus call; works
            #          even when the element's visible click target is overlapped
            #          by a sibling chrome element.
            #      (b) Pixel click on the center as a backup AND to position the
            #          caret inside the text area.
            #    Then optional select-all+delete to replace existing content
            #    before typing the new value.
            focused_via_uia = False
            try:
                handle = element.handle
                if handle is not None:
                    handle.SetFocus()
                    focused_via_uia = True
                    time.sleep(0.08)
            except Exception as exc:  # noqa: BLE001
                logger.debug("SetFocus failed before keyboard fallback for [%d]: %s", target, exc)

            cx, cy = element.rect.center
            self._click_xy_raw(cx, cy)
            time.sleep(0.15)
            if clear_first:
                self._pyautogui.hotkey("ctrl", "a")  # type: ignore[union-attr]
                time.sleep(0.05)
                self._pyautogui.press("delete")  # type: ignore[union-attr]
                time.sleep(0.05)
            self._pyautogui.typewrite(text, interval=0.02)  # type: ignore[union-attr]
            path = (
                f"keyboard fallback ({len(text)} chars, "
                f"clear_first={clear_first}, uia_focus={focused_via_uia})"
            )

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
            # MMC TreeItems (SysTreeView32) must be *selected* before they will
            # respond to a double-click.  An unselected TreeItem reports
            # IsEnabled=False and often ignores double-click input entirely.
            # Strategy: single-click to select/focus first, brief pause, then
            # attempt the semantic DoDefaultAction; fall back to raw double-click.
            if element.control_type == "TreeItem":
                cx, cy = element.rect.center
                self._click_xy_raw(cx, cy)
                time.sleep(0.25)
                if self._try_uia_legacy_default_action(element):
                    self._sleep_after()
                    return (
                        f"double-clicked [{target}] '{element.name}' "
                        f"via click-select + LegacyIAccessible DoDefaultAction"
                    )
                self._double_click_xy_raw(cx, cy)
                self._sleep_after()
                return f"double-clicked [{target}] '{element.name}' via click-select + pyautogui"

            # For all other element types try the semantic UIA path first —
            # it is the correct equivalent of a double-click for ListItems and
            # hyperlinks in many Win32 applications.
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

    def _do_select(
        self,
        target: int,
        text: str,
        lookup: dict[int, UIAElement],
    ) -> str:
        """Select an option in a ComboBox / dropdown in one atomic step."""
        element = lookup.get(target)
        if element is None:
            return f"select failed: no element [{target}]"

        choice = text.strip()
        if not choice:
            return f"select failed: empty selection text for [{target}]"

        label = element.name.strip() or "(unlabeled)"

        if self._try_uia_combo_select(element, choice):
            self._refocus_after_select(element)
            self._sleep_after()
            confirmed = self._read_combo_selection(element)
            conf_note = f', confirmed="{confirmed}"' if confirmed else ""
            return (
                f"SELECTED '{choice}' in [{target}] ComboBox '{label}' (UIA){conf_note}. "
                f"Field is now SET — do NOT retry this field."
            )

        # Keyboard path — focus, open list, type-ahead, commit.
        try:
            handle = element.handle
            if handle is not None:
                handle.SetFocus()
                time.sleep(0.08)
        except Exception as exc:  # noqa: BLE001
            logger.debug("SetFocus before select failed for [%d]: %s", target, exc)

        cx, cy = element.rect.center
        self._click_xy_raw(cx, cy)
        time.sleep(0.15)

        py = self._pyautogui
        py.hotkey("alt", "down")  # type: ignore[union-attr]
        time.sleep(0.2)
        py.hotkey("ctrl", "a")  # type: ignore[union-attr]
        time.sleep(0.05)
        py.typewrite(choice, interval=0.03)  # type: ignore[union-attr]
        time.sleep(0.1)
        py.press("enter")  # type: ignore[union-attr]
        time.sleep(0.1)
        py.press("escape")  # type: ignore[union-attr]  # close list if still open

        self._refocus_after_select(element)
        self._sleep_after()
        confirmed = self._read_combo_selection(element)
        conf_note = f', confirmed="{confirmed}"' if confirmed else ""
        return (
            f"SELECTED '{choice}' in [{target}] ComboBox '{label}' (keyboard){conf_note}. "
            f"Field is now SET — do NOT retry this field."
        )

    def _refocus_after_select(self, element: UIAElement) -> None:
        """Re-activate the parent window after a UIA select.

        After SelectionItemPattern.Select() on a WPF child, the application
        window can lose foreground status (next observer step sees fg=0/0
        'Program Manager').  We walk UP to the nearest Window ancestor and
        call SetFocus there — NOT on the ComboBox itself, because SetFocus
        on a WPF combo can re-open the dropdown.
        """
        handle = element.handle
        if handle is None:
            return
        try:
            current = handle
            for _ in range(20):
                parent = current.GetParentControl()
                if parent is None:
                    break
                try:
                    ct = parent.ControlTypeName
                except Exception:  # noqa: BLE001
                    break
                if ct == "WindowControl":
                    parent.SetFocus()
                    time.sleep(0.1)
                    return
                current = parent
        except Exception:  # noqa: BLE001
            pass
        # Fallback: pixel click on the element itself to restore window focus.
        try:
            cx, cy = element.rect.center
            self._pyautogui.click(cx, cy)  # type: ignore[union-attr]
        except Exception:  # noqa: BLE001
            pass

    @staticmethod
    def _read_combo_selection(element: UIAElement) -> str:
        """Return the currently selected text from the live UIA handle (post-select)."""
        handle = element.handle
        if handle is None:
            return ""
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

    def _try_uia_combo_select(self, element: UIAElement, text: str) -> bool:
        """Select a ComboBox option using the best available UIA strategy.

        Strategy order (WPF-optimised based on UIA Inspect evidence):
          1. Direct children — WPF ComboBox exposes ListItem children even when
             collapsed. Selecting the matching child is the fastest/most reliable
             path: no visual Expand, no escape needed.
          2. ValuePattern.SetValue — editable/ToolStrip combos only.
          3. Expand then BFS — catches deeper or Win32 combos.
        """
        handle = element.handle
        if handle is None:
            return False

        needle = text.strip().lower()
        if not needle:
            return False

        # Strategy 1: direct children (WPF ComboBoxes have ListItems when collapsed).
        if self._select_direct_children(handle, needle):
            return True

        # Strategy 2: editable combo via ValuePattern.
        try:
            if handle.IsValuePatternAvailable():
                handle.SetFocus()
                handle.GetValuePattern().SetValue(text)
                return True
        except Exception as exc:  # noqa: BLE001
            logger.debug("Combo ValuePattern select failed: %s", exc)

        # Strategy 3: expand the dropdown first, then pick via BFS.
        try:
            if handle.IsExpandCollapsePatternAvailable():
                pattern = handle.GetExpandCollapsePattern()
                if int(pattern.ExpandCollapseState) == 0:
                    pattern.Expand()
                    time.sleep(0.3)
        except Exception as exc:  # noqa: BLE001
            logger.debug("Combo Expand failed: %s", exc)

        if self._select_list_item_bfs(handle, needle):
            time.sleep(0.1)
            try:
                self._pyautogui.press("escape")  # type: ignore[union-attr]
            except Exception:  # noqa: BLE001
                pass
            return True

        return False

    def _select_direct_children(self, handle, needle: str) -> bool:
        """Select a WPF ComboBox child ListItem whose Name matches needle.

        WPF ComboBoxes expose their ListItem children in the UIA tree even
        when the dropdown is collapsed. Using SelectionItemPattern on the child
        commits the selection silently, no Expand/Escape needed.
        """
        try:
            children = list(handle.GetChildren())
        except Exception:  # noqa: BLE001
            return False

        for child in children:
            try:
                child_name = (child.Name or "").strip().lower()
            except Exception:  # noqa: BLE001
                continue
            if child_name == needle or needle in child_name:
                try:
                    if child.IsSelectionItemPatternAvailable():
                        child.GetSelectionItemPattern().Select()
                        time.sleep(0.15)
                        return True
                except Exception as exc:  # noqa: BLE001
                    logger.debug("Direct child SelectionItem failed: %s", exc)
                try:
                    if child.IsInvokePatternAvailable():
                        child.GetInvokePattern().Invoke()
                        time.sleep(0.15)
                        return True
                except Exception as exc:  # noqa: BLE001
                    logger.debug("Direct child Invoke failed: %s", exc)
        return False

    def _select_list_item_bfs(self, root, needle: str, *, max_depth: int = 10) -> bool:
        """Walk descendants and select the first ListItem matching `needle`."""
        stack: list[tuple[object, int]] = [(root, 0)]
        while stack:
            node, depth = stack.pop()
            if depth > max_depth:
                continue
            try:
                name = (node.Name or "").strip().lower()
                ctype = node.ControlTypeName
            except Exception:  # noqa: BLE001
                continue

            if ctype == "ListItemControl" and needle in name:
                try:
                    if node.IsSelectionItemPatternAvailable():
                        node.GetSelectionItemPattern().Select()
                        return True
                except Exception:  # noqa: BLE001
                    pass
                try:
                    if node.IsInvokePatternAvailable():
                        node.GetInvokePattern().Invoke()
                        return True
                except Exception:  # noqa: BLE001
                    pass
                try:
                    cx = int((node.BoundingRectangle.left + node.BoundingRectangle.right) / 2)
                    cy = int((node.BoundingRectangle.top + node.BoundingRectangle.bottom) / 2)
                    self._click_xy_raw(cx, cy)
                    return True
                except Exception:  # noqa: BLE001
                    pass

            if depth < max_depth:
                try:
                    children = list(node.GetChildren())
                except Exception:  # noqa: BLE001
                    children = []
                for child in reversed(children):
                    stack.append((child, depth + 1))
        return False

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
        if self._try_uia_toggle_on_handle(handle):
            return True
        try:
            if handle.IsExpandCollapsePatternAvailable():
                handle.SetFocus()
                handle.GetExpandCollapsePattern().Expand()
                return True
            if handle.IsSelectionItemPatternAvailable():
                handle.SetFocus()
                handle.GetSelectionItemPattern().Select()
                return True
        except Exception as exc:  # noqa: BLE001
            logger.debug("Expand/Select pattern failed on '%s': %s", element.name, exc)
        return False

    @staticmethod
    def _try_uia_toggle_on_handle(handle: object) -> bool:
        try:
            if handle.IsTogglePatternAvailable():  # type: ignore[union-attr]
                handle.SetFocus()  # type: ignore[union-attr]
                handle.GetTogglePattern().Toggle()  # type: ignore[union-attr]
                return True
        except Exception as exc:  # noqa: BLE001
            logger.debug("TogglePattern failed: %s", exc)
        return False

    @staticmethod
    def _try_uia_legacy_on_handle(handle: object) -> bool:
        try:
            if handle.IsLegacyIAccessiblePatternAvailable():  # type: ignore[union-attr]
                handle.SetFocus()  # type: ignore[union-attr]
                handle.GetLegacyIAccessiblePattern().DoDefaultAction()  # type: ignore[union-attr]
                return True
        except Exception as exc:  # noqa: BLE001
            logger.debug("LegacyIAccessible on handle failed: %s", exc)
        return False

    def _try_uia_selection_item(self, element: UIAElement) -> bool:
        handle = element.handle
        if handle is None:
            return False
        try:
            if handle.IsSelectionItemPatternAvailable():
                handle.SetFocus()
                handle.GetSelectionItemPattern().Select()
                return True
        except Exception as exc:  # noqa: BLE001
            logger.debug("SelectionItemPattern failed on '%s': %s", element.name, exc)
        return False

    def _try_toggle_via_space(self, handle: object) -> bool:
        try:
            handle.SetFocus()  # type: ignore[union-attr]
            time.sleep(0.08)
            self._pyautogui.press("space")  # type: ignore[union-attr]
            return True
        except Exception as exc:  # noqa: BLE001
            logger.debug("Space toggle failed: %s", exc)
        return False

    def _find_checkbox_handle(self, element: UIAElement, *, max_depth: int = 4) -> object | None:
        """Return a CheckBox UIA handle within `element` (or self if already CheckBox)."""
        if element.control_type == "CheckBox" and element.handle is not None:
            return element.handle
        root = element.handle
        if root is None:
            return None
        stack: list[tuple[object, int]] = [(root, 0)]
        while stack:
            node, depth = stack.pop()
            if depth > max_depth:
                continue
            try:
                if node.ControlTypeName == "CheckBoxControl":  # type: ignore[union-attr]
                    return node
                children = list(node.GetChildren())  # type: ignore[union-attr]
            except Exception:  # noqa: BLE001
                children = []
            for child in reversed(children):
                stack.append((child, depth + 1))
        return None

    @staticmethod
    def _checkbox_click_point(element: UIAElement) -> tuple[int, int]:
        """Click near the left edge where the box glyph usually sits."""
        r = element.rect
        w = max(1, r.width)
        h = max(1, r.height)
        if w > 40:
            x = r.left + min(14, max(10, w // 6))
        else:
            x = r.left + w // 2
        y = (r.top + r.bottom) // 2
        return int(x), int(y)

    @staticmethod
    def _checkbox_click_point_from_handle(handle: object) -> tuple[int, int]:
        try:
            r = handle.BoundingRectangle  # type: ignore[union-attr]
            left, top, right, bottom = int(r.left), int(r.top), int(r.right), int(r.bottom)
        except Exception:  # noqa: BLE001
            return 0, 0
        w = max(1, right - left)
        h = max(1, bottom - top)
        if w > 40:
            x = left + min(14, max(10, w // 6))
        else:
            x = left + w // 2
        y = top + h // 2
        return int(x), int(y)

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


# ── module-level helpers ─────────────────────────────────────────────────────


def _get_target_index(action: Action) -> int | None:
    """Return the element index this action references, or None.

    Actions like `key` and `click_xy` don't bind to an element. Coordinate
    fallbacks (`double_click` with `target == -1`, `scroll` with `target == -1`)
    don't either — those callers pass the raw (x, y) directly.
    """
    kind = action.kind
    if kind in {"invoke", "type", "select", "toggle"}:
        return action.target
    if kind in {"double_click", "scroll"}:
        # target >= 0 means an element index; -1 means raw coordinates.
        return action.target if action.target >= 0 else None
    return None
