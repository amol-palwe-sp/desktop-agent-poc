"""Shared dataclasses passed between observer, annotator, agent, and operator."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal


@dataclass(frozen=True)
class BoundingRect:
    """Pixel-space rectangle (left/top inclusive, right/bottom exclusive)."""

    left: int
    top: int
    right: int
    bottom: int

    @property
    def width(self) -> int:
        return self.right - self.left

    @property
    def height(self) -> int:
        return self.bottom - self.top

    @property
    def center(self) -> tuple[int, int]:
        return ((self.left + self.right) // 2, (self.top + self.bottom) // 2)


# ── UIA element snapshot ─────────────────────────────────────────────────────


# Subset of UIA ControlTypes we care about. Anything else is filtered out.
InteractableControlType = Literal[
    "Button",
    "CheckBox",
    "ComboBox",
    "Edit",
    "Hyperlink",
    "List",
    "ListItem",
    "MenuItem",
    "RadioButton",
    "Tab",
    "TabItem",
    "TreeItem",
    "Text",
]


@dataclass
class UIAElement:
    """A single accessible UI element captured from the live UIA tree.

    `handle` holds the live `uiautomation` Control reference so we can invoke
    UIA patterns directly (no need to re-find by coordinates).
    """

    index: int  # the [N] number we'll draw on the screenshot
    name: str  # element.Name — usually the visible label
    control_type: str  # e.g. "Button", "Edit"
    automation_id: str  # element.AutomationId — stable id when present
    class_name: str  # element.ClassName — Win32 class hint
    rect: BoundingRect  # screen-space bounds (physical pixels)
    is_enabled: bool
    handle: object | None = field(default=None, repr=False)  # uiautomation Control


# ── Annotated observation that gets sent to the model ────────────────────────


@dataclass
class Observation:
    """One pass of the Observe phase — screenshot + element catalog."""

    screenshot_png: bytes  # original screenshot for archival
    annotated_png: bytes  # annotated copy that the model sees
    elements: list[UIAElement]
    screen_width: int  # physical screen width
    screen_height: int  # physical screen height

    def element_text_map(self) -> str:
        """Build the text legend Claude sees alongside the annotated image."""
        if not self.elements:
            return "(no interactable elements detected on screen)"
        lines = []
        for el in self.elements:
            label = el.name.strip() or el.automation_id or el.class_name or "(unnamed)"
            disabled = "" if el.is_enabled else " [DISABLED]"
            lines.append(f'[{el.index}] {el.control_type} "{label}"{disabled}')
        return "\n".join(lines)


# ── Actions the model can request ────────────────────────────────────────────


@dataclass
class ActionInvoke:
    kind: Literal["invoke"] = "invoke"
    target: int = 0  # the [N] from the element map
    reason: str = ""


@dataclass
class ActionType:
    kind: Literal["type"] = "type"
    target: int = 0
    text: str = ""
    # Clear the existing content first (Ctrl+A, Delete). Recommended default —
    # without it, repeated `type` actions concatenate into "notepadnotepad..."
    clear_first: bool = True
    # Press Enter after the text is typed. Use for search boxes, the Win+R Run
    # dialog, address bars, etc — anything where typing should commit.
    submit: bool = False
    reason: str = ""


@dataclass
class ActionKey:
    kind: Literal["key"] = "key"
    keys: str = ""  # e.g. "ctrl+s", "enter", "tab"
    reason: str = ""


@dataclass
class ActionClickXY:
    """Raw-pixel fallback when no UIA element matches (e.g. legacy / Citrix)."""

    kind: Literal["click_xy"] = "click_xy"
    x: int = 0
    y: int = 0
    reason: str = ""


@dataclass
class ActionDoubleClick:
    """Double-click a numbered element or a raw (x, y) position.

    Needed for TreeItems, list rows, file icons, and any control where a single
    click selects and a double-click opens/activates. Prefer targeting a numbered
    element over raw coordinates when the element appears in the legend.
    """

    kind: Literal["double_click"] = "double_click"
    # Target element index from the legend.  Set to -1 to use raw coordinates.
    target: int = -1
    # Raw coordinates — only used when target == -1.
    x: int = 0
    y: int = 0
    reason: str = ""


@dataclass
class ActionScroll:
    kind: Literal["scroll"] = "scroll"
    target: int = -1  # -1 = scroll at cursor / center
    direction: Literal["up", "down"] = "down"
    amount: int = 3
    reason: str = ""


@dataclass
class ActionDone:
    kind: Literal["done"] = "done"
    message: str = ""


@dataclass
class ActionError:
    kind: Literal["error"] = "error"
    message: str = ""


Action = (
    ActionInvoke
    | ActionType
    | ActionKey
    | ActionClickXY
    | ActionDoubleClick
    | ActionScroll
    | ActionDone
    | ActionError
)
