# Desktop Agent POC — Plan (Revision 3 — Windows + UIA + Set-of-Marks)

> **Goal:** CLI-first Windows desktop automation agent that drives any GUI app reliably.
> **AI:** AWS Bedrock + Claude Sonnet 4.6 (vision).
> **Approach:** Set-of-Marks — never ask Claude to guess raw coordinates.

---

## What changed and why

We started cross-platform with `nut-js` + raw coordinates and learned the hard way that **general-purpose vision models cannot reliably output pixel coordinates**. Claude Sonnet 4.6 hallucinated click positions, clicked on its own terminal, and got stuck in loops. Our subsequent attempt to use Anthropic's Computer Use beta failed because Bedrock does not yet expose the `computer_*` tool family for Sonnet 4.6 — only for older 3.5 models we don't have access to.

The fix is **Set-of-Marks (SoM)**: we draw numbered colored boxes on top of every interactable element using Windows UI Automation (UIA). The model only ever picks a number from a list. The coordinate problem disappears entirely.

The trade-off: SoM only works well where we can enumerate interactable elements, which on Windows means via UIA. So this revision drops cross-platform support and focuses on Windows only.

---

## Architecture

```
┌─────────────────────────────────────────────────────────────────────┐
│                        Agent (Observe → Plan → Act)                 │
└─────────────────────────────────────────────────────────────────────┘
                                  │
        ┌─────────────────────────┼─────────────────────────────┐
        ▼                         ▼                             ▼
┌──────────────┐         ┌──────────────────┐          ┌──────────────────┐
│   Observer   │         │   Bedrock        │          │    Operator      │
│              │         │   (Claude 4.6)   │          │                  │
│ mss → image  │  image  │                  │  JSON    │ UIA InvokePat-   │
│ UIA → tree   │ ─────▶  │ system + image   │ ◀──────  │ tern (primary)   │
└──────────────┘         │ + element legend │          │ pyautogui (last  │
        │                └──────────────────┘          │ resort fallback) │
        ▼                                              └──────────────────┘
┌──────────────┐
│  Annotator   │
│              │
│ Pillow draws │
│ [1],[2],[3]  │
│ on the image │
└──────────────┘
```

| Layer | Library | Role |
|------|---------|------|
| Language | Python 3.10+ | — |
| Screenshot | `mss` | Fast full-screen grab on Windows |
| Accessibility | `uiautomation` | Walk UIA tree, find interactable elements with bounding rects |
| Annotation | `Pillow` | Draw numbered boxes on the screenshot |
| AI client | `boto3` `bedrock-runtime` | `invoke_model` with Anthropic Messages format |
| Execution | `uiautomation` patterns + `pyautogui` | UIA `InvokePattern` / `ValuePattern` first; raw mouse/keyboard as fallback |
| Config | `python-dotenv` | `.env` loading |

---

## Why Set-of-Marks works where raw coordinates failed

| Task we asked the model | Difficulty for Claude 4.6 |
|---|---|
| "Output (x, y) of the Login button" | Hard — Claude is not trained for visual grounding |
| "Pick which numbered box is the Login button" | Easy — it's a label-classification task |

We are essentially **moving the hard problem out of the LLM** and into a deterministic accessibility scan. UIA already knows where every button is — its bounding rect comes from Windows itself, not from a vision model.

---

## The agent loop (one iteration)

1. **Observe**
   - `mss.grab()` → PNG of the primary monitor
   - `uiautomation.GetRootControl().GetChildren()` → top-level windows
   - For each window: BFS through descendants, filter by `ControlTypeName` (Button, Edit, ComboBox, …), keep elements with bounding rects ≥ `SOM_MIN_ELEMENT_SIZE`
   - Sort top-to-bottom / left-to-right, cap at `SOM_MAX_ELEMENTS`, assign 1-based indices
2. **Annotate**
   - For each element, `Pillow.ImageDraw` paints a colored rectangle outline + a numbered tag pill in the top-left corner
   - Resize annotated image to `AGENT_SCREENSHOT_MAX_WIDTH` (token savings)
3. **Plan**
   - Build text legend: `[1] Button "Sign in"\n[2] Edit "Username"\n...`
   - Send `system_prompt` + `goal` + `legend` + `annotated_png` to Bedrock
   - Claude returns one JSON action: `{"action": "invoke", "target": 3, "reason": "..."}`
4. **Act**
   - Parse JSON → `Action` dataclass
   - Operator dispatches:
     - `invoke` → `handle.GetInvokePattern().Invoke()` (or Toggle/Expand/SelectionItem patterns), else `pyautogui.click(center)`
     - `type`  → `handle.GetValuePattern().SetValue(text)`, else focus + `pyautogui.typewrite`
     - `key`   → `pyautogui.hotkey(...)` for global shortcuts
     - `click_xy` → raw fallback for non-UIA apps
     - `done` / `error` → exit loop
5. Sleep `AGENT_STEP_DELAY_SEC` and repeat.

---

## Action vocabulary

```jsonc
{"action": "invoke",    "target": 7,                                "reason": "..."}
{"action": "type",      "target": 2, "text": "hello",               "reason": "..."}
{"action": "key",       "keys": "ctrl+s",                           "reason": "..."}
{"action": "scroll",    "target": 5, "direction": "down",
                        "amount": 3,                                "reason": "..."}
{"action": "click_xy",  "x": 1200, "y": 540,                        "reason": "..."}
{"action": "done",      "message": "Logged in"}
{"action": "error",     "message": "Captcha appeared"}
```

`click_xy` is intentionally last-resort. Every other action references a `[N]` from the element legend, which means **the operator never converts model output into a pixel coordinate** — it goes straight from the index to a live UIA handle.

---

## Project layout

```
desktop-agent-poc/
├── src/desktop_agent/
│   ├── __init__.py
│   ├── __main__.py            # `python -m desktop_agent` entry
│   ├── cli.py                 # argparse + wiring
│   ├── config.py              # .env → Config dataclass
│   ├── logger.py              # console + JSONL run logger
│   ├── types.py               # BoundingRect, UIAElement, Observation, Action union
│   ├── prompts.py             # SYSTEM_PROMPT + build_user_message
│   ├── bedrock_client.py      # boto3 invoke_model wrapper
│   ├── observer.py            # mss + uiautomation tree walk
│   ├── annotator.py           # Pillow SoM overlay
│   ├── action_parser.py       # robust JSON extraction
│   ├── operator.py            # UIA patterns + pyautogui fallback
│   └── agent.py               # the loop
├── requirements.txt
├── pyproject.toml
├── .env.example
├── README.md
├── PLAN.md (this file)
├── UI-TARS-desktop-analysis.md
└── archive-ts/                # Original TS/nut-js attempt — kept for reference
```

---

## What we kept from the previous attempts

| From | Kept | Now used as |
|---|---|---|
| `ui-agent-bedrock-poc` (Java) | Bedrock + Anthropic Messages format, JSON action loop, `.env` credentials, JSONL run log | All preserved, ported to Python |
| `UI-TARS-desktop` | Set-of-Marks idea (their `Set-of-Marks` prompt mode), iterative `Observe → Plan → Act` loop, per-step image resizing, system-prompt action-space injection | Direct inspiration for `observer.py` + `annotator.py` + `prompts.py` |
| TS attempt | JSON action format + structured logging + CLI shape | Mirrored in Python |

---

## What we explicitly dropped and why

| Dropped | Why |
|---|---|
| Cross-platform (macOS / Linux) | UIA is Windows-only; trying to abstract would dilute the POC. macOS would need AXUIElement, Linux AT-SPI — different code paths, separate POC. |
| `nut-js` / `@computer-use/*` | Replaced by `uiautomation` (semantic actions) + `pyautogui` (pixel fallback). |
| Anthropic Computer Use beta | Not supported on Bedrock for Sonnet 4.6. The SoM approach is also model-agnostic, which is a long-term win. |
| Raw `(x,y)` coordinate JSON from the model | This was the root cause of the previous failures. The model now only references element indices. |

---

## Phases

### Phase 1 — Scaffolding ✅
- Python project structure, `requirements.txt`, `pyproject.toml`
- `.env` with AWS creds, Bedrock model id, agent tuning knobs
- `config.py`, `logger.py`, `types.py`
- `bedrock_client.py` with `invoke_model` + Anthropic Messages format

### Phase 2 — Observation pipeline ✅
- `observer.py`: `mss` screenshot + UIA BFS + filtering + sorting
- `annotator.py`: Pillow SoM overlay with cycling palette + numeric tag pills

### Phase 3 — Reasoning + execution ✅
- `prompts.py`: SoM-aware system prompt + user message template
- `action_parser.py`: robust JSON extraction (fenced, bare, embedded in prose)
- `operator.py`: UIA `InvokePattern`/`ValuePattern`/`TogglePattern` with `pyautogui` fallback
- `agent.py`: full Observe → Plan → Act loop with run logging and artifact saving

### Phase 4 — Validation
1. ✅ Smoke test: Notepad — "Open Notepad and type 'Hello World'" — passes in 4 steps end-to-end
2. ⏳ Browser test: Edge — "Open https://example.com and click 'More information…'"
3. ⏳ Real app test: pick one legacy enterprise app on the Windows VM
4. ⏳ Per-test review of `runs/artifacts/step-NNN-annotated.png` to confirm element numbering accuracy

### Phase 4.5 — Reliability hardening ✅
Done in response to early test feedback (notepadnotepadnotepad loop):
- ✅ `type` clears the field first (Ctrl+A, Delete) before typing
- ✅ `type` supports `submit: true` to press Enter after typing
- ✅ Stuck detection: same action signature 3× in a row → `STUCK WARNING` injected into next prompt
- ✅ Action history (last 5 actions + their results) included in every prompt
- ✅ System prompt has Windows-specific guidance and explicit "element [N] numbers reassign each turn" warning

### Phase 5 — Stretch / fallback work
- ✅ **Live UI**: FastAPI dashboard streams annotated screenshots + per-step events via SSE. Designed to be viewed from a *different* machine (your Mac browsing the Windows VM's IP) so the dashboard window never appears in the agent's screenshots. Implemented in `server.py`, wired in `cli.py`, toggled via `WEB_UI_*` env vars.
- ✅ **App launcher**: `--app PATH` (or `APP_PATH` env) launches the target executable before the agent loop, waits for its window via UIA polling, then optionally closes it via `--close-on-done`. Implemented in `launcher.py`. Removes the need for the model to hunt through Start menus.
- **OmniParser fallback**: when the UIA tree is empty (Citrix, Java Swing, custom Win32), run an OmniParser-style YOLO pass to detect visual elements and produce synthetic bounding rects
- **Verification step**: after every action, ask "did the screen change as expected?" before committing to the next step (essentially a self-check turn)
- **Memory**: longer summarized history so the model has continuity across long tasks beyond the 5-action window
- **Visible reasoning**: print Claude's prose (anything outside the JSON) to console so we can see "why" decisions
- **Cost guard**: tune image down-sampling and legend trimming to lower per-step token usage

---

## Open questions

1. **UIA-empty apps** — what % of internal enterprise apps fall into this bucket? If high, prioritize OmniParser fallback. If low, ship without it.
2. **Latency** — UIA scans on Excel / large IDE windows can take 1-2s. Worth caching the tree and refreshing on focus change?
3. **Cost** — full-screen PNG + element legend per turn is ~1k input tokens before the question. Acceptable for the POC, will need image down-sampling tuning at scale.
