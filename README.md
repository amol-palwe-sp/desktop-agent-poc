# Desktop Agent POC

Windows desktop automation agent that drives any GUI app by combining:

| Layer | Technology |
|------|------------|
| Eyes (capture) | `mss` (full-screen screenshot) + `uiautomation` (UIA accessibility tree) |
| Marking (Set-of-Marks) | `Pillow` — numbered colored boxes over every interactable element |
| Brain | AWS Bedrock + Claude Sonnet 4.6 (vision-capable) |
| Hands | `uiautomation` `InvokePattern` / `ValuePattern` (primary), `pyautogui` (fallback) |

The agent **never asks Claude to guess raw coordinates**. It scans the live UIA tree, draws `[1]`, `[2]`, `[3]` … on top of every visible button/field, and only asks Claude to pick a number. Execution happens via UIA patterns when possible (no mouse jitter, no race conditions), with `pyautogui` as the visual-only fallback for legacy apps.

---

## High-level flow

```
┌─────────────────────────────────────────────────────────────────────┐
│ For each step:                                                      │
│                                                                     │
│  1. OBSERVE                                                         │
│     • mss.grab()           → screenshot.png                         │
│     • uiautomation walk    → list of UIAElement with bounding rects │
│                                                                     │
│  2. ANNOTATE  (Set-of-Marks)                                        │
│     • Pillow draws [1], [2], [3] over each element                  │
│     • Build text legend:  "[1] Button 'Sign in'  [2] Edit 'Email'"  │
│                                                                     │
│  3. PLAN                                                            │
│     • Send goal + annotated image + legend to Claude                │
│     • Claude returns JSON: {"action":"invoke","target":1,...}       │
│                                                                     │
│  4. ACT                                                             │
│     • Operator.execute():                                           │
│        - target=1 → look up UIAElement → handle.GetInvokePattern()  │
│        - or pyautogui.click(x, y) for raw fallback                  │
│                                                                     │
│  5. LOOP until {"action":"done"} or max steps                       │
└─────────────────────────────────────────────────────────────────────┘
```

---

## Requirements

- **Windows 10/11** — UIA is Windows-only. Tested in a Windows 11 VM running on macOS host.
- **Python 3.10+**
- AWS account with Bedrock access enabled for an Anthropic Claude model.
- A vision-capable model. `claude-sonnet-4-6` works fine for this Set-of-Marks pattern (we don't need the `computer_*` tool support that Sonnet 4.6 lacks on Bedrock — we just send images and ask for a JSON pick).

---

## Setup (Windows VM)

```powershell
# 1. Clone / sync this folder onto the Windows machine.
# 2. From the project root:

py -3.11 -m venv .venv
.\.venv\Scripts\Activate.ps1

pip install -r requirements.txt
# Required: register the package so `python -m desktop_agent` finds `src/desktop_agent`
pip install -e .

# 3. Copy the example env and fill it in
copy .env.example .env
notepad .env       # set AWS_ACCESS_KEY_ID, AWS_SECRET_ACCESS_KEY, BEDROCK_MODEL_ID
```

`.env` keys:

| Key | Purpose |
|---|---|
| `AWS_REGION` | e.g. `us-east-1` |
| `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY` | Required. Set `AWS_SESSION_TOKEN` too if using STS / SSO. |
| `BEDROCK_MODEL_ID` | Inference profile ARN, e.g. `arn:aws:bedrock:...:inference-profile/global.anthropic.claude-sonnet-4-6` |
| `AGENT_MAX_STEPS` | Hard cap on agent turns (default 30) |
| `AGENT_STEP_DELAY_SEC` | Pause after each action so the OS catches up (default 1.0) |
| `AGENT_STARTUP_DELAY_SEC` | Countdown before the first screenshot, gives you time to focus the target app (default 5) |
| `SOM_MAX_ELEMENTS` | Cap on numbered markers per screen (default 80) |
| `SAVE_ANNOTATED_SCREENSHOTS` | `true` to write annotated PNGs to `runs/artifacts/` |

---

## Run

```powershell
# Open Notepad, type "Hello World", save with Ctrl+S, and name the file
python -m desktop_agent --goal "Open Notepad and type 'Hello World'"

# Launch a specific app first, then act on it, then close it when done
python -m desktop_agent `
    --app "C:\Program Files\Cosmos\cosmos.exe" `
    --close-on-done `
    --goal "Enter 'admin' as username, 'password' as password, click Login"

# Pass extra arguments to the launched app (e.g. open a URL in Edge)
python -m desktop_agent `
    --app "C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe" `
    --app-args "https://example.com" `
    --goal "Click the 'More information...' link"

# Override step budget and skip the countdown
python -m desktop_agent --goal "Sign in to https://example.com" --max-steps 50 --no-countdown

# Verbose / debug logging
python -m desktop_agent --goal "..." -v
```

### Launching an application

Use `--app PATH` to start an executable before the agent loop begins. The launcher:

1. Spawns the process with `subprocess.Popen` (new process group on Windows so Ctrl+C in your terminal doesn't kill the GUI).
2. Polls the UIA tree until a window owned by the new PID becomes visible (max `--app-wait` seconds, default 2.0).
3. Hands off to the agent loop with the app already on screen.

Add `--close-on-done` (or `APP_CLOSE_ON_DONE=true` in `.env`) to terminate the app after the agent finishes — useful for repeatable test runs. The shutdown does a polite `taskkill /T` first, then `taskkill /T /F` if the app doesn't exit within a few seconds.

Env equivalents for `.env`:

```ini
APP_PATH=C:\Path\to\app.exe
APP_ARGS=--user admin "C:\My Docs\file.txt"
APP_LAUNCH_WAIT_SEC=2.0
APP_CLOSE_ON_DONE=false
```

### `No module named desktop_agent`

The package lives under `src/`. From the directory that contains `pyproject.toml` and `src/`:

```powershell
pip install -e .
```

Run that after `pip install -r requirements.txt`. Alternatively, without installing:

```powershell
$env:PYTHONPATH = "$PWD\src"
python -m desktop_agent --goal "..."
```

If your path looks like `...\desktop-agent-poc\desktop-agent-poc`, `cd` into the inner folder that actually has `pyproject.toml`.

### Garbled text (`ΓÇö`, `ΓöÇ`, etc.)

That is **mojibake**: UTF-8 characters (Unicode box-drawing or em dashes) printed while the console used a legacy code page (e.g. CP437). The agent now uses ASCII-only separators in logs and tries to set UTF-8 on stdout/stderr on Windows. If issues remain, use **Windows Terminal**, or run `chcp 65001` before starting.

Once the agent prints `Starting in 5s ...`, switch focus to the target application. Don't leave the terminal window on top of the screen — the agent will see itself.

---

## Live monitoring dashboard

When the agent starts you'll see a line like:

```
[INFO] Dashboard: http://10.0.2.15:8765/  (open this on your monitoring machine)
```

**Open that URL from a DIFFERENT machine** — your Mac, your phone, another VM — anywhere on the same network as the Windows VM. The dashboard streams:

- The latest annotated screenshot (numbered boxes the agent sees)
- Every step the model picked, with reason, action, tokens, and execution result
- Click any step in the log to jump back to that screenshot
- Double-click a step to see Claude's raw text reply

Why a separate machine? If you opened it on the VM itself, the dashboard browser window would appear in the agent's screenshots and confuse the model. Hosting on the VM and viewing from your Mac keeps the VM screen free of monitoring UI.

### Turning it off

Set `WEB_UI_ENABLED=false` in `.env` (or never visit the URL — the server is harmless if unused).

### Reaching the VM from your Mac

- **Bridged networking** (most VM tools): use the VM's LAN IP — the agent prints it for you.
- **NAT networking**: set up a port forward `host:8765 -> guest:8765` in your VM tool, then open `http://localhost:8765/` on the Mac.
- **Firewall**: Windows may prompt to allow Python on first start. Allow private networks.

---

## Where to look when something goes wrong

| Symptom | First place to check |
|---|---|
| Agent picks the wrong element | `runs/artifacts/step-NNN-annotated.png` — are the numbered boxes drawn on the right UI? |
| Action fired but UI didn't change | `runs/desktop-agent-run.jsonl` — was `InvokePattern` available, or did we fall back to `pyautogui`? |
| `botocore.exceptions.AccessDeniedException` | Check `BEDROCK_MODEL_ID` uses an **inference profile ARN**, not a base model id. |
| Empty element legend | The app doesn't expose UIA (e.g. Citrix, custom WinForms). Try the `--goal` again with explicit coordinates or fall back to OmniParser (future work). |
| `uiautomation` import fails | You're not on Windows. The UIA scan returns empty and the agent will fall back to `click_xy` actions. |

---

## Project structure

```
desktop-agent-poc/
├── src/desktop_agent/
│   ├── __init__.py
│   ├── __main__.py            # so `python -m desktop_agent` works
│   ├── cli.py                 # argparse + DI of all components
│   ├── config.py              # .env → typed dataclass
│   ├── logger.py              # console logger + JSONL run logger
│   ├── types.py               # BoundingRect, UIAElement, Observation, Action, ...
│   ├── prompts.py             # SYSTEM_PROMPT + build_user_message
│   ├── bedrock_client.py      # boto3 invoke_model + Anthropic Messages format
│   ├── observer.py            # mss screenshot + UIA tree walk + filtering
│   ├── annotator.py           # Pillow Set-of-Marks overlay
│   ├── action_parser.py       # JSON-from-text → Action dataclass
│   ├── operator.py            # UIA patterns + pyautogui fallback
│   └── agent.py               # the Observe → Plan → Act loop
├── requirements.txt
├── pyproject.toml
├── .env.example
├── PLAN.md
├── UI-TARS-desktop-analysis.md
└── archive-ts/                # Earlier TypeScript prototype (kept for reference)
```

---

## Roadmap

- **OmniParser fallback** for apps where the UIA tree is empty (Citrix, Java Swing on Linux X-server).
- **Verification step**: after each action, ask the model "did the screen change as expected?" before committing to the next step.
- **Conversation memory**: keep last N turns of summaries so the model has continuity across long tasks.
- **UI**: web dashboard for live screen mirror + step-by-step replay.

```
py -3.11 -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
copy .env.example .env
notepad .env   # fill in AWS_* and BEDROCK_MODEL_ID

python -m desktop_agent --goal "Open Notepad and type 'Hello World'"

```
