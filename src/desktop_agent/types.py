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

# Legend marker when a ComboBox has no readable UIA/OCR display value.
COMBO_VALUE_UNREADABLE = "(unreadable)"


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

    # ── hierarchical context ─────────────────────────────────────────────────
    # Captured at harvest time so the legend can render
    #     "[7] Edit \"Username\" (in 'Login Form')"
    parent_name: str = ""
    parent_type: str = ""
    depth: int = 0  # depth in the UIA tree under its top-level window

    # ── current state (filled by enrichment phase) ───────────────────────────
    # Each field is None when the corresponding UIA pattern wasn't available,
    # so the legend builder can distinguish "no pattern" from "empty value".
    current_value: str | None = None  # ValuePattern.Value
    toggle_state: str | None = None  # "checked" / "unchecked" / "indeterminate"
    expand_state: str | None = None  # "expanded" / "collapsed" / "partially" / "leaf"
    is_selected: bool | None = None  # SelectionItemPattern.IsSelected
    range_value: tuple[float, float, float] | None = None  # (value, min, max)

    # ── pattern availability (cheap booleans, used by ranker + operator) ─────
    has_invoke_pattern: bool = False
    has_value_pattern: bool = False
    has_toggle_pattern: bool = False
    has_expand_collapse_pattern: bool = False
    has_selection_item_pattern: bool = False

    # ── window priority ──────────────────────────────────────────────────────
    # True when this element belongs to the foreground (active) top-level window.
    # The ranker reserves cap slots for these before background sidebar noise.
    is_foreground_window: bool = False
    top_level_window_name: str = ""  # e.g. "Add User", "cosmosEMR"

    # ── ranking / sourcing metadata ──────────────────────────────────────────
    # 1.0 = UIA-native label, <1.0 = OCR fallback or other low-confidence source.
    confidence_score: float = 1.0
    # Final ranking score from the observer's scoring pass — surfaced for debug.
    rank_score: float = 0.0


# ── Observation metadata (scroll awareness + filter stats) ───────────────────


@dataclass
class ObservationMetadata:
    """Side-channel info the observer surfaces alongside the element list.

    Lives on `Observation.metadata` so prompts.py and the agent loop can read
    it without scanning every element.
    """

    # Raw element counts at each pipeline stage — useful for tuning thresholds.
    raw_count: int = 0  # nodes visited
    after_harvest_count: int = 0  # passed stage-1 filters
    after_cleanup_count: int = 0  # passed stage-2 dedupe / disabled drop
    final_count: int = 0  # made it into the legend after stage-3 cap

    # Scroll awareness — populated when scrollable containers exist on screen.
    has_scrollable_below_fold: bool = False
    clipped_elements_count: int = 0
    scroll_hint: str = ""  # human-readable hint appended to the legend footer

    # Element-set diff from the previous observation (set by agent loop).
    new_elements_since_last: int = 0
    removed_elements_since_last: int = 0

    # Foreground window — which top-level window won cap reservation.
    foreground_window_name: str = ""
    foreground_element_count: int = 0
    background_element_count: int = 0


# ── Annotated observation that gets sent to the model ────────────────────────


@dataclass
class Observation:
    """One pass of the Observe phase — screenshot + element catalog."""

    screenshot_png: bytes  # original screenshot for archival
    annotated_png: bytes  # annotated copy that the model sees
    elements: list[UIAElement]
    screen_width: int  # physical screen width
    screen_height: int  # physical screen height
    metadata: ObservationMetadata = field(default_factory=ObservationMetadata)

    def element_text_map(self) -> str:
        """Build a flat text legend (kept for back-compat / quick debugging).

        For the rich grouped legend used in prompts, see `prompts.build_legend`.
        """
        if not self.elements:
            return "(no interactable elements detected on screen)"
        lines = []
        for el in self.elements:
            label = el.name.strip() or el.automation_id or el.class_name or "(unnamed)"
            disabled = "" if el.is_enabled else " [DISABLED]"
            lines.append(f'[{el.index}] {el.control_type} "{label}"{disabled}')
        return "\n".join(lines)


# ── Post-action verification outcome ─────────────────────────────────────────


@dataclass
class ActionOutcome:
    """Classification of what happened after operator.execute().

    Produced by verification.py; consumed by the agent loop to drive earlier
    stuck-detection and richer history entries.
    """

    classification: Literal[
        "success",
        "no_change",
        "major_change",
        "partial",
        "unknown",
    ]
    similarity: float  # 0.0–1.0, 1.0 = identical screens
    element_count_delta: int = 0
    notes: str = ""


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
class ActionToggle:
    """Check or uncheck a CheckBox, or toggle a row in a checklist dialog.

    Use for modal pickers like Roles (Nurse, Administrator, …) and any
    standalone CheckBox. Prefer this over `invoke` on CheckBoxes — invoke
    clicks the center of the rect and often misses the small box glyph.
    """

    kind: Literal["toggle"] = "toggle"
    target: int = 0  # CheckBox or ListItem index from the legend
    reason: str = ""


@dataclass
class ActionSelect:
    """Pick a value in a ComboBox / dropdown by targeting the ComboBox [N].

    Opens the control and commits `text` via UIA or keyboard (Alt+Down, type,
    Enter). Use instead of `invoke` on ComboBoxes — invoke only clicks and
    leaves the dropdown open without a reliable selection.
    """

    kind: Literal["select"] = "select"
    target: int = 0  # the ComboBox element index from the legend
    text: str = ""  # visible option text, e.g. "doctor", "Cardiology"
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
    | ActionSelect
    | ActionToggle
    | ActionDone
    | ActionError
)
