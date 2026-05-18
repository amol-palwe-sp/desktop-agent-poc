# Desktop Agent POC — Developer Guide

A guide for engineers joining this project. It answers **what** we are building, **why** we made the key choices we made, and **how** the code works end-to-end.

---

## What are we building?

A **Windows desktop automation agent** powered by AWS Bedrock (Claude Sonnet 4.6).

Given a plain-English goal like:

> "Log into Cosmos with admin / password, navigate to Settings > Users, open the Users panel, click New User, and fill in the form."

The agent figures out every click and keystroke autonomously — no scripts, no selectors, no recorded macros. It works on any Windows GUI app regardless of the technology stack (WPF, WinForms, legacy Win32, etc.).

---

## The core insight: Set-of-Marks (SoM)

### Why not just ask the AI to click at (x, y)?

This is what we tried first (Node.js + nut-js). It failed badly.

Vision models like Claude are **not trained to output pixel coordinates**. When asked "where is the Login button?", the model guesses. On a 1920×1080 screen it would hallucinate positions, click on its own terminal window, and get trapped in loops. Raw coordinates from a language model are fundamentally unreliable.

Anthropic does offer a `computer_use` API that handles the coordinate problem — but it is not available on AWS Bedrock for Claude Sonnet 4.6, which is the model we have access to.

### The SoM approach

Instead of asking the model *where* to click, we tell it *what* is on the screen in advance and ask it to **pick a number**.

```
1. Scan the Windows accessibility tree (UIA) → get bounding rects for every button, field, menu item, etc.
2. Draw numbered colored boxes [1], [2], [3] ... on top of the screenshot.
3. Build a text legend: [1] Button "Login"  [2] Edit "Username" ...
4. Send: goal + annotated screenshot + legend → Claude
5. Claude replies: {"action": "invoke", "target": 1, "reason": "Click Login button"}
6. We look up element [1] in our UIA tree memory → execute via native API.
```

This transforms the problem from "visual grounding" (hard for LLMs) to "label classification" (trivial for LLMs). The coordinate problem moves entirely into deterministic code — UIA already knows exactly where every element is because Windows reports it.

---

## Architecture

```
┌─────────────────── Agent Loop (Observe → Plan → Act) ───────────────────┐
│                                                                          │
│  ┌──────────┐    ┌──────────┐    ┌────────────────┐    ┌────────────┐  │
│  │ Observer │───▶│Annotator │───▶│ BedrockClient  │───▶│  Operator  │  │
│  │          │    │          │    │                │    │            │  │
│  │ mss      │    │ Pillow   │    │ boto3 +        │    │ UIA        │  │
│  │ screenshot│   │ numbered │    │ Claude Sonnet  │    │ patterns   │  │
│  │ +        │    │ boxes    │    │ 4.6 (vision)   │    │ +          │  │
│  │ UIA tree │    │ on image │    │                │    │ pyautogui  │  │
│  └──────────┘    └──────────┘    └────────────────┘    └────────────┘  │
│                                                                          │
│  Repeat until {"action": "done"} or max steps reached.                  │
└──────────────────────────────────────────────────────────────────────────┘
```

| Component | File | What it does |
|---|---|---|
| **Observer** | `observer.py` | Takes a screenshot with `mss`. Walks the UIA accessibility tree via `uiautomation`. Filters, sorts, and caps the element list. |
| **Annotator** | `annotator.py` | Uses `Pillow` to draw numbered colored rectangles on top of the screenshot. |
| **BedrockClient** | `bedrock_client.py` | Sends the system prompt + user message + annotated PNG to Claude via `boto3 bedrock-runtime.invoke_model`. |
| **ActionParser** | `action_parser.py` | Extracts the JSON action from Claude's raw text response. Handles fenced code blocks, bare JSON, and mixed prose. Tries every JSON object in the response — if the first is invalid, it falls through to the next. |
| **Operator** | `operator.py` | Executes the action on the real desktop. Prefers UIA semantic patterns (`InvokePattern`, `ValuePattern`, `ExpandCollapsePattern`). Falls back to `pyautogui` mouse/keyboard for controls that don't expose those patterns. |
| **Agent** | `agent.py` | Orchestrates the loop. Tracks action history, detects stuck loops, and injects warning prompts when the model repeats itself. |
| **Prompts** | `prompts.py` | Defines the system prompt (action vocabulary, rules, Windows tips) and builds the per-turn user message. |

---

## Action vocabulary

Claude can output exactly **eight actions**. No others are accepted.

```jsonc
// Preferred — uses native UIA accessibility APIs. Works on any named element.
{"action": "invoke",       "target": 7,                              "reason": "..."}

// Double-click — required for TreeItem navigation (single click only selects).
{"action": "double_click", "target": 8,                              "reason": "..."}
{"action": "double_click", "target": -1, "x": 300, "y": 282,        "reason": "..."}

// Type text into a numbered Edit/Custom control.
// clear_first: wipe existing content first (Ctrl+A, Del). submit: press Enter after.
{"action": "type",         "target": 2, "text": "hello",
                           "clear_first": true, "submit": false,     "reason": "..."}

// Global keyboard shortcut (Enter, Ctrl+S, Alt+F4, Win+R...).
{"action": "key",          "keys": "ctrl+s",                         "reason": "..."}

// Scroll a numbered element or the current focus.
{"action": "scroll",       "target": 5, "direction": "down",
                           "amount": 3,                               "reason": "..."}

// Last resort: raw pixel click for non-UIA / Citrix / Java apps.
{"action": "click_xy",     "x": 1200, "y": 540,                      "reason": "..."}

// Terminal actions.
{"action": "done",  "message": "Created user successfully"}
{"action": "error", "message": "CAPTCHA appeared, cannot proceed"}
```

`click_xy` is intentionally the fallback of last resort. Every other action uses a `[N]` index from the element legend, which maps directly to a live UIA handle — no coordinate guessing needed.

---

## How the execution path works

```
Claude replies: {"action": "invoke", "target": 3}
                        │
                        ▼
        operator.execute(action, element_lookup)
                        │
           element = element_lookup[3]   ← UIAElement with live UIA handle
                        │
           ┌────────────▼────────────────────────────────────┐
           │  1. handle.IsInvokePatternAvailable()?          │
           │     YES → handle.GetInvokePattern().Invoke()    │
           │     NO  → try TogglePattern / ExpandCollapse /  │
           │            SelectionItem patterns               │
           │     ALL FAIL → pyautogui.click(center_x, center_y) │
           └────────────────────────────────────────────────┘
```

The UIA path is strongly preferred — it's the same as a screen reader activating a button, which is reliable and doesn't move the mouse. The `pyautogui` path is only used when an element doesn't expose any UIA action pattern (custom-drawn controls, legacy apps, etc.).

---

## How Claude interacts with the screen

Each turn Claude receives:

1. **An annotated screenshot** — the full desktop with numbered colored boxes drawn on every interactable element.
2. **A text legend** — flat list of `[N] ControlType "Name"` for every marked element.
3. **The goal** — the original plain-English task.
4. **Recent action history** — the last 5 actions and their results (so the model knows what already happened).
5. **A stuck warning** (if triggered) — if the model has repeated the exact same action 2–3 times with no screen change, it gets an explicit message to try something different.

Claude must reply with exactly **one JSON object**. The agent parses it, executes, and loops.

---

## Reliability mechanisms

Several safeguards were added after observing early test failures.

### Stuck detection
Every executed action has a **signature** (e.g. `invoke:53`, `click_xy:300,280`). If the same signature repeats `N` times in a row:
- **General actions** (any kind): threshold = **3 repeats**
- **TreeItem invokes** specifically: threshold = **2 repeats** (tighter, because a second identical single-click on a tree row always means "this isn't working")

When stuck is detected, the next prompt includes an explicit `!! STUCK WARNING !!` section telling the model to stop repeating and try something different.

### Non-fatal parse errors
If Claude's response contains an unknown action name (e.g. `triple_click`), the parser:
1. Skips that JSON object.
2. Continues scanning the rest of the response for valid JSON.
3. If the model self-corrected (wrote "Wait, let me use type instead" + a second JSON), the second valid object is used.
4. Only if no valid action is found at all does the parse fail — and even then, the agent injects a correction into history and **continues** rather than aborting.

### `type` action safety
- `clear_first: true` (default) sends Ctrl+A then Delete before typing, so repeated `type` actions replace rather than append.
- `submit: true` presses Enter after typing — for search boxes, Run dialog, address bars.

---

## What we achieved (tested results)

| Test | Steps | Result |
|---|---|---|
| Open Notepad, type "Hello World" | 4 | Completed first try |
| Cosmos login (admin/password) | 3 | Reliable, first try |
| Cosmos: Go → Setup → Settings → expand Users → open Users panel | 8–14 | Completed, improving with each prompt tuning iteration |
| Cosmos: full new-user form (21 fields) | ~35–50 | Completes majority of fields; date picker controls still improving |

The first runs of the complex form task hit 24 steps just for the Users tree navigation. After prompt engineering (double_click for TreeItems, clearer exit condition), the same navigation now takes 8–14 steps and the overall task completes successfully.

---

## Known limitations and what to do about them

### 1. TreeItem navigation is still noisy (8–14 steps for what should be 2)

**Why:** Windows tree controls expose two UIA elements per visible row — a `TreeItem` (the container) and a `Text` (the label). The right action to *navigate* (open a right-panel view) is `double_click` on the TreeItem, not `invoke`. The right action to *expand* (reveal child rows) is `invoke` on the adjacent expander Button. The model sometimes confuses these or tries the wrong one first.

**Status:** Prompt has explicit guidance and the stuck detector fires after 2 identical `invoke` actions on a TreeItem. Still room to improve.

### 2. Date picker fields sometimes not found by UIA

**Why:** WPF `DatePicker` controls expose their text-input subcomponent under a `Custom` control type in UIA, which was initially filtered out of the element scan.

**Fix applied:** `CustomControl` and `DateTimeControl` are now included in the interactable type list in `observer.py`. Also, unnamed Custom controls (empty name + empty AutomationId) are good candidates for additional filtering since they are often noise.

### 3. Element [N] is a Custom control but at wrong coordinates

**Symptom:** Model targets `[N]` for a date field, but `invoke [N]` fires at a completely different screen location because the UIA bounding rect of the `Custom` control doesn't match the visual location.

**Why:** Some WPF composite controls report the bounding rect of their entire composite (including invisible popup layers) rather than just the input portion.

**Workaround:** The element legend does not currently show coordinates. If it did (`[38] Custom "" @(1372,528)`), the model could see the mismatch between the visual position in the screenshot and the reported position. This is a future improvement.

### 4. UIA-empty apps (Citrix, Java Swing, old Win32)

If an app doesn't expose a UIA tree, the observer returns an empty legend and the model is forced to use `click_xy` guesses — which is fragile. The planned fix is an OmniParser/YOLO fallback that generates synthetic bounding rects from the raw screenshot pixels.

---

## How we got here — the iteration history

| Attempt | Tech | What failed |
|---|---|---|
| **Java + Playwright** | Java `Robot`, Playwright browser, Bedrock Claude 3.5 | Good architecture, no access to Claude 3.5 on Bedrock |
| **Node.js + nut-js + raw coords** | TypeScript, nut-js, Claude Sonnet 4.6 | Claude hallucinated pixel coordinates; `computer_*` tool not available on Bedrock for 4.6 |
| **Python + Computer Use API** | Python, Bedrock computer_use tools | `computer_20241022` tool type not supported on Bedrock for Sonnet 4.6 |
| **Python + UIA + Set-of-Marks** ← current | Python, uiautomation, pyautogui, mss, Pillow, boto3 | Working. Issues are prompt-engineering level, not architecture level. |

The TypeScript prototype lives in `archive-ts/` — kept for reference.

---

## Project structure

```
desktop-agent-poc/
├── src/desktop_agent/
│   ├── __init__.py
│   ├── __main__.py        # enables: python -m desktop_agent
│   ├── cli.py             # argparse + component wiring
│   ├── config.py          # .env → typed Config dataclass
│   ├── logger.py          # console + JSONL structured run logger
│   ├── types.py           # BoundingRect, UIAElement, Observation, Action union
│   ├── prompts.py         # SYSTEM_PROMPT + build_user_message
│   ├── bedrock_client.py  # boto3 invoke_model (Anthropic Messages format)
│   ├── observer.py        # mss screenshot + UIA BFS tree walk
│   ├── annotator.py       # Pillow Set-of-Marks overlay
│   ├── action_parser.py   # JSON → Action dataclass (robust, tries all JSON objects)
│   ├── operator.py        # UIA patterns + pyautogui fallback dispatcher
│   ├── agent.py           # Observe → Plan → Act loop, stuck detection, history
│   ├── server.py          # FastAPI live-monitoring dashboard (SSE)
│   └── launcher.py        # subprocess app launcher + UIA window polling
├── requirements.txt
├── pyproject.toml
├── .env.example
├── README.md              # setup + run instructions
├── PLAN.md                # architecture decisions + phase tracker
├── DEVELOPER_GUIDE.md     # this file
├── UI-TARS-desktop-analysis.md   # analysis of UI-TARS that inspired SoM approach
└── archive-ts/            # original TypeScript prototype (reference only)
```

---

## Key files to read first

If you're joining the project, read these in order:

1. `PLAN.md` — the "why we pivoted" story + architecture overview
2. `types.py` — all the data structures (10 min read, everything references these)
3. `observer.py` — how the UIA tree is scanned and filtered
4. `prompts.py` — the system prompt (this drives model behaviour more than any code change)
5. `agent.py` — the main loop, stuck detection, history management
6. `operator.py` — how actions are actually executed on the desktop

---

## Quick start (Windows VM)

```powershell
# From the project root (the folder that contains pyproject.toml):
py -3.11 -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
pip install -e .          # registers src/ so `python -m desktop_agent` works

copy .env.example .env
notepad .env              # set AWS_ACCESS_KEY_ID, AWS_SECRET_ACCESS_KEY, AWS_SESSION_TOKEN, BEDROCK_MODEL_ID

# Smoke test:
python -m desktop_agent --goal "Open Notepad and type 'Hello World'"

# Launch a specific app and close it when done:
python -m desktop_agent `
    --app "C:\Program Files (x86)\MyApp\app.exe" `
    --close-on-done `
    --goal "Fill in the login form and click Submit"
```

Monitor the run from a **different machine** (your Mac, not the Windows VM) at the URL printed on startup:

```
[INFO] Dashboard: http://172.18.45.245:8765/
```

Opening the dashboard on the VM itself would put a browser window in the agent's screenshots and confuse it.
