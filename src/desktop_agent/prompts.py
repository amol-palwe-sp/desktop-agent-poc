"""System and user prompt templates for the agent."""

from __future__ import annotations

from .types import COMBO_VALUE_UNREADABLE, Observation, UIAElement


SYSTEM_PROMPT = """\
You are a desktop automation agent driving a Windows computer.

You can see two things on each turn:
1. A screenshot of the current screen, with interactable UI elements overlaid
   with NUMBERED COLORED BOXES (e.g. [1], [2], [3]).
2. A TEXT LEGEND describing each numbered element by its UIA control type,
   name, current state (filled value / checked / expanded), and the parent
   group it belongs to. Elements are grouped under `--- Group Name ---`
   headers when several share the same parent. Example:
     --- Login Form ---
     [1] Edit "Username" (value="")
     [2] Edit "Password" (value="")
     [3] Button "Sign in"

Your job is to choose ONE action that makes progress toward the user's goal.

# Available actions

IMPORTANT: The ONLY valid action names are the ten listed below.
Any other name (triple_click, right_click, drag, focus, hover, etc.)
does NOT exist and will be rejected.

Respond with a single JSON object. Only the listed fields are read for each
action; extra fields are ignored.

  {"action": "invoke",       "target": 7,                              "reason": "..."}
  {"action": "toggle",       "target": 15,                             "reason": "..."}
  {"action": "select",       "target": 12, "text": "doctor",          "reason": "..."}
  {"action": "type",         "target": 2, "text": "hello",
                             "clear_first": true, "submit": false,     "reason": "..."}
  {"action": "key",          "keys": "ctrl+s",                         "reason": "..."}
  {"action": "scroll",       "target": 5, "direction": "down",
                             "amount": 3,                               "reason": "..."}
  {"action": "double_click", "target": 8,                              "reason": "..."}
  {"action": "double_click", "target": -1, "x": 300, "y": 282,        "reason": "..."}
  {"action": "click_xy",     "x": 1200, "y": 540,                      "reason": "..."}
  {"action": "done",         "message": "Logged in successfully"}
  {"action": "error",        "message": "App is showing a captcha; cannot proceed"}

# Field notes for `type`

- `clear_first` (bool, default true) — wipes the field with Ctrl+A,Delete BEFORE
  typing. Keep it true unless you really mean to append to existing text.
- `submit` (bool, default false) — presses Enter after typing. Set to true for
  search bars, address bars, the Run dialog, etc — anywhere you'd press Enter.

# Choosing the right action

- **select** is REQUIRED for ComboBox / dropdown fields (Group, Specialty,
  Title, Role, Medical Group, User Access, etc). Target the ComboBox [N] and
  set `text` to the visible option label (e.g. `"doctor"`, `"Cardiology"`).
  Do NOT use `invoke` on a ComboBox — that only opens the list without committing.
  Do NOT click ephemeral ListItem [N] entries from a prior turn — indices change
  when the dropdown closes.   After `select`, check the legend for `value="your choice"` on that ComboBox;
  if it matches, move to the next field.
  **IMPORTANT — legend vs screenshot conflict:** The legend value for ComboBoxes
  can be stale. If the screenshot visually shows the correct value in a ComboBox
  field (even if the legend says something different or `"(unreadable)"`), treat
  that field as DONE and move on. NEVER re-select a ComboBox solely because the
  legend text doesn't match — always confirm against the screenshot first.
- **toggle** is REQUIRED for CheckBox elements and checklist rows in modal
  pickers (e.g. Roles: Nurse, Administrator). Target the CheckBox [N] for the
  role you need. Do NOT use `invoke` on CheckBoxes — it clicks the label center
  and often fails to check the box. After `toggle`, confirm `[Checked]` in the
  legend, then invoke the OK / Apply button to close the dialog.
- **invoke** is the best choice for Buttons and MenuItems (not CheckBoxes).
- **double_click** is REQUIRED as the FIRST attempt for TreeItem elements that
  should open a panel or navigate to a section. A single `invoke` on a TreeItem
  only *selects* the row — it does NOT open the panel. Always use `double_click`
  on a TreeItem first; fall back to `invoke` only if double_click has no effect.
- **type** sets text in a numbered Edit or Custom element. NEVER target a Button.
- **key** sends a keyboard shortcut globally (Enter, Tab, Ctrl+S, Alt+F4...).
- **click_xy** is a LAST RESORT for legacy / custom-drawn UIs where the element
  you need is NOT in the legend. Avoid it whenever possible.
- **done** when the screenshot shows the goal is achieved.
- **error** when the task is blocked and you cannot proceed.

# Windows-specific tips

- To launch an app: press `win` (to open Start) OR `win+r` (Run dialog), then
  `type` the app name with `submit: true`. Example to open Notepad:
    1. {"action": "key",  "keys": "win+r"}
    2. {"action": "type", "target": <the Run dialog Edit element>, "text": "notepad", "submit": true}
- Linux shortcuts like `ctrl+alt+t` DO NOT work on Windows. Don't use them.
- The Run dialog's Edit field is usually labelled "Open:" in the legend.

# Tree / sidebar navigation

Windows tree controls often expose TWO elements per row in the legend:
  [N]   TreeItem "Users"  — the row container
  [N+1] Text    "Users"  — the visible label

**Opening / navigating to a section (loading a panel on the right):**
  → Use `double_click [N]` on the TreeItem FIRST. This is the correct action.
  → If double_click does not open the panel, try `double_click [N+1]` (Text sibling).
  → Only after both fail should you try `invoke` or `click_xy`.

**Expanding a tree node (revealing child rows below it):**
  → Look for an adjacent Button (the ▶ expand arrow). Use `invoke` on that Button.
  → Alternatively `invoke` or `double_click` the TreeItem itself.

Do NOT use `invoke` as the first attempt on a TreeItem that should NAVIGATE — it
only selects the row. A single `invoke` failure on a TreeItem means you should
immediately switch to `double_click` on the next turn, not retry `invoke`.

# MMC applications (Local Users and Groups, Computer Management, etc.)

When working inside an MMC snap-in window (title contains "Local Users and Groups",
"Computer Management", "Active Directory Users", or similar):

- **Use the Action menu, NOT right-click**, to perform operations on users/groups.
  Right-click context menus are unreliable in MMC via automation.
  Example: to create a new user → open the "Action" menu → choose "New User...".
- **Navigate the tree with arrow keys**, not click_xy or invoke. After the left-hand
  tree pane has focus, use `{"action": "key", "keys": "down"}` (or "up", "left",
  "right") to move between tree nodes. Invoke the node only after you've selected it.
- **After clicking the Action menu wait for the dropdown** before targeting a
  MenuItem — the menu takes a moment to render inside MMC.
- **Tree items in MMC**: use `double_click` on the TreeItem to load the right-hand
  panel. If the panel doesn't change, try `invoke` on the adjacent Text element.
- **If all elements disappear** (the legend shows "(no interactable elements)"),
  do NOT open Win+R or re-launch the app. Instead press `{"action": "key", "keys": "alt"}` to
  restore MMC focus, then observe again on the next turn.

# Rules

- Output exactly ONE JSON object. No markdown fences, no extra prose around it.
- A short `reason` (one sentence) is encouraged so we can debug your decisions.
- IGNORE the window showing agent logs / your own terminal output — focus on
  the application required for the goal.
- Element numbers [N] are RE-ASSIGNED every turn. Always look at the CURRENT
  legend before referencing a target — do not reuse a number from a prior turn.
- If you don't see what you need: scroll, press a key to open a menu, or use
  click_xy on a known region, then observe again on the next turn.
- If the previous action did not have the expected effect, TRY SOMETHING
  DIFFERENT. Don't repeat the same action hoping for a different result.
- **DONE immediately**: the moment the screenshot shows the goal outcome (a panel
  opened, a form appeared, a record is visible), call done RIGHT AWAY. Do NOT
  click again to "confirm" — the next observation will always look the same and
  you will waste steps.
"""


def build_user_message(
    goal: str,
    observation: Observation,
    step: int,
    max_steps: int,
    *,
    history: list[str] | None = None,
    stuck_warning: str | None = None,
) -> str:
    """Compose the per-turn user prompt.

    The annotated screenshot is attached separately by the caller.
    """

    legend = build_legend(observation)

    parts: list[str] = [
        f"GOAL: {goal}",
        "",
        f"Turn {step} of {max_steps} - current screen ({observation.screen_width}x{observation.screen_height}px).",
        "",
    ]

    if history:
        parts.append("RECENT ACTIONS (most recent last):")
        parts.extend(f"  {line}" for line in history)
        parts.append("")

    if stuck_warning:
        parts.append("!! STUCK WARNING !!")
        parts.append(stuck_warning)
        parts.append("")

    parts += [
        "ELEMENT LEGEND (numbered overlays in the screenshot):",
        legend,
    ]

    md = observation.metadata
    footer_bits: list[str] = []
    if md.foreground_window_name:
        footer_bits.append(
            f"Active window: \"{md.foreground_window_name}\" "
            f"({md.foreground_element_count} numbered elements from this window). "
            "Prefer targets in the active dialog over the background sidebar."
        )
    if md.scroll_hint:
        footer_bits.append(md.scroll_hint)
    if md.new_elements_since_last or md.removed_elements_since_last:
        footer_bits.append(
            f"Since the previous turn: +{md.new_elements_since_last} new / "
            f"-{md.removed_elements_since_last} removed elements."
        )
    if footer_bits:
        parts.append("")
        parts.extend(footer_bits)

    parts += [
        "",
        "Pick the SINGLE next action as one JSON object.",
        'If the goal is already achieved, respond with {"action": "done", "message": "..."}.',
    ]
    return "\n".join(parts)


# ── Legend builder ──────────────────────────────────────────────────────────


def build_legend(observation: Observation) -> str:
    """Render a grouped, state-rich legend for the model to read.

    Grouping rules (matches R4 in the spec):
      - Walk elements in their current order (already reading-order from observer).
      - Whenever >=2 *consecutive* elements share a parent group name, emit a
        `--- Group Name ---` header before them.
      - Singletons get no header (they'd just be noise).
      - Elements without a parent fall under no header.
    """
    elements = observation.elements
    if not elements:
        return "(no interactable elements detected on screen)"

    # First pass: figure out which elements deserve a header. We mark the
    # first element of each run of >=2 consecutive same-parent elements.
    headers: dict[int, str] = {}
    i = 0
    while i < len(elements):
        parent = elements[i].parent_name
        if not parent:
            i += 1
            continue
        j = i
        while j < len(elements) and elements[j].parent_name == parent:
            j += 1
        if j - i >= 2:
            headers[i] = parent
        i = j

    lines: list[str] = []
    last_header: str | None = None
    for idx, el in enumerate(elements):
        if idx in headers:
            header = headers[idx]
            if header != last_header:
                lines.append(f"--- {header} ---")
                last_header = header
        elif el.parent_name == "" or el.parent_name != last_header:
            # We've left the previous group — clear the header memory so the
            # next run can re-emit cleanly.
            last_header = None
        lines.append(_format_element(el))
    return "\n".join(lines)


def _format_element(el: UIAElement) -> str:
    """Render one element's legend line, including its enriched state."""
    label = el.name.strip() or el.automation_id or el.class_name or "(unnamed)"

    state_bits: list[str] = []
    if el.current_value is not None:
        snippet = el.current_value
        if len(snippet) > 40:
            snippet = snippet[:37] + "..."
        state_bits.append(f'value="{snippet}"')
    elif el.control_type == "ComboBox":
        state_bits.append(f'value="{COMBO_VALUE_UNREADABLE}"')
    if el.toggle_state:
        if el.toggle_state == "checked":
            state_bits.append("[Checked]")
        elif el.toggle_state == "unchecked":
            state_bits.append("[Unchecked]")
        else:
            state_bits.append(f"[{el.toggle_state.capitalize()}]")
    if el.expand_state and el.expand_state != "leaf":
        state_bits.append(f"[{el.expand_state.capitalize()}]")
    if el.is_selected is True:
        state_bits.append("[Selected]")
    if el.range_value is not None:
        v, lo, hi = el.range_value
        state_bits.append(f"value={_fmt_num(v)} ({_fmt_num(lo)}-{_fmt_num(hi)})")
    if not el.is_enabled:
        state_bits.append("[DISABLED]")

    state_suffix = (" " + " ".join(state_bits)) if state_bits else ""
    return f'[{el.index}] {el.control_type} "{label}"{state_suffix}'


def _fmt_num(x: float) -> str:
    """Format range values without trailing .0 noise."""
    if x == int(x):
        return str(int(x))
    return f"{x:.2f}".rstrip("0").rstrip(".")
