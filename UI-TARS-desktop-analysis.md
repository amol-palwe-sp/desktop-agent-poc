# UI-TARS-desktop — Deep Technical Analysis

> Source: `/Users/amol.palwe/Desktop/DisconnectedApps/UI-TARS-desktop`
> Analyzed: May 2026

---

## Table of Contents

1. [Project Structure](#1-project-structure)
2. [Tech Stack (with versions)](#2-tech-stack-with-versions)
3. [Desktop Automation Approach](#3-desktop-automation-approach)
4. [Architecture — How the Pieces Connect](#4-architecture--how-the-pieces-connect)
5. [AI / Model Integration](#5-ai--model-integration)
6. [Pipeline: User Input → AI → Desktop Action](#6-pipeline-user-input--ai--desktop-action)
7. [Build System & Packaging](#7-build-system--packaging)
8. [Key Files](#8-key-files)
9. [Unique & Noteworthy Patterns](#9-unique--noteworthy-patterns)

---

## 1. Project Structure

This is a **pnpm monorepo** (workspace-based) orchestrated with **Turborepo**. There are two distinct product lines living side by side:

| Path | What it is |
|------|------------|
| `apps/ui-tars/` | **UI-TARS Desktop** — the Electron app (main + preload + renderer). Version **0.2.4** |
| `packages/ui-tars/` | Published npm packages: **sdk**, **action-parser**, **electron-ipc**, **shared**, **utio**, **cli**, **operators/** (nut-js, browser, adb, browserbase), **visualizer** |
| `packages/agent-infra/` | Agent infrastructure: **browser** (Puppeteer-core), **mcp-\***, **logger**, **shared**, **browser-use** |
| `packages/common/` | Shared dev configs: **configs** (secretlint/rslib), **electron-build** (Forge hooks + native dep copying) |
| `multimodal/` | Separate nested monorepo — **Agent TARS 0.3.0** ecosystem (MCP, tarko, gui-agent, omni-tars). Uses its own `pnpm-workspace`. Node **≥22** required. Not needed for Desktop build. |
| `docs/` | quick-start.md, setting.md, sdk.md, deployment.md, preset.md |
| `infra/` | Internal tooling (**pdk**), changelog |
| `examples/` | Sample configs — operator-browserbase, gui-agent-2.0, presets |
| `patches/` | Patch files for specific npm packages |
| Root | pnpm workspace, Turbo, Vitest, Husky, Changesets, ESLint/Prettier/Secretlint |

---

## 2. Tech Stack (with versions)

### Root Monorepo

| Tool | Version |
|------|---------|
| Package manager | `pnpm@9.10.0` |
| Node | `>=20.x` |
| Build orchestration | `turbo ^2.4.4` |
| Testing | `vitest`, `@vitest/coverage-v8 ^3.0.8`, `@playwright/test ^1.49.1` |
| TypeScript | `5.7.2` |
| Lint/Format | ESLint 8, Prettier 3, Husky, lint-staged, secretlint 10 |

### UI-TARS Desktop App (`apps/ui-tars/`)

| Category | Library | Version |
|----------|---------|---------|
| **Desktop runtime** | Electron | `34.1.1` |
| **Bundler** | electron-vite | `^3.0.0` |
| **Frontend bundler** | Vite | `^6.1.0` |
| **UI framework** | React (via @vitejs/plugin-react) | `^4.3.4` |
| **Styling** | Tailwind CSS | `4.1.3` |
| **State management** | Zustand (vanilla + zustandBridge) | `^5.0.0` |
| **Packaging** | Electron Forge | `^7.7.0` |
| **Auto-update** | electron-updater | `^6.6.2` |
| **Desktop automation** | @computer-use/nut-js | `^4.2.0` |
| **macOS permissions** | @computer-use/node-mac-permissions | `2.2.2` |
| **macOS screen capture** | @computer-use/mac-screen-capture-permissions | `^1.0.2` |
| **Image processing** | sharp | `0.33.3` |
| **JWT/crypto** | jose | `^6.0.11` |
| **Logging** | electron-log | `5.2.4` |
| **Persistent config** | electron-store | `^10.0.0` |
| **CSS preprocessor** | Sass | bundled |

### `@ui-tars/sdk` Package

| Library | Version | Purpose |
|---------|---------|---------|
| openai | `^5.5.1` | Chat Completions + Responses API client |
| jimp | `1.6.0` | Screenshot validation and image processing |
| async-retry | `1.3.3` | Retry logic for screenshots / model calls |
| @rslib/core | `0.10.0` | Library bundler |

### `@ui-tars/operator-nut-js` Package

| Library | Version | Purpose |
|---------|---------|---------|
| @computer-use/nut-js | `^4.2.0` | Mouse, keyboard, screen control |
| jimp | `1.6.0` | Image manipulation |
| big.js | `^6.2.2` | Precise coordinate arithmetic |

### `@agent-infra/browser` Package

| Library | Version | Purpose |
|---------|---------|---------|
| puppeteer-core | `24.7.2` | Browser automation |
| which | `5.0.0` | Locate browser executables |
| edge-paths | `3.0.5` | Edge browser path detection |

### `@ui-tars/cli` Package

| Library | Purpose |
|---------|---------|
| commander `^13.1.0` | CLI argument parsing |
| @clack/prompts | Interactive CLI prompts |
| js-yaml | YAML config loading |
| node-fetch `^2.7.0` | HTTP requests |

---

## 3. Desktop Automation Approach

This is the most important section — the app uses **three distinct automation strategies** depending on mode:

---

### 3a. Local Computer Automation — `nut.js`

**Primary library:** `@computer-use/nut-js` (a fork of the nut-js ecosystem)

The `NutJSOperator` class (in `packages/ui-tars/operators/nut-js/src/index.ts`) controls the **entire OS** via native bindings:

| Action | nut-js API used |
|--------|----------------|
| Move mouse | `mouse.move(straightTo(point))` |
| Left click | `mouse.click(Button.LEFT)` |
| Double click | `mouse.doubleClick(Button.LEFT)` |
| Right click | `mouse.click(Button.RIGHT)` |
| Drag | `mouse.drag(straightTo(target))` |
| Type text | `keyboard.type(text)` |
| Key press | `keyboard.pressKey(Key.X)` |
| Scroll | `mouse.scroll(ScrollDirection.Down, amount)` |
| Screenshot | `screen.grab()` |

**Windows special case:** On Win32, `type` uses **Electron clipboard + Ctrl+V** paste instead of `keyboard.type()` to avoid IME/unicode issues.

---

### 3b. Electron-enhanced Screenshot — `desktopCapturer`

In the Electron app context, screenshots are taken via **Electron's built-in `desktopCapturer`** (not nut-js `screen.grab()`) for better permission handling and scaling:

```typescript
// apps/ui-tars/src/main/agent/operator.ts
const sources = await desktopCapturer.getSources({
  types: ['screen'],
  thumbnailSize: {
    width: Math.round(logicalSize.width),
    height: Math.round(logicalSize.height),
  },
});
const primarySource = sources.find(
  (source) => source.display_id === primaryDisplayId.toString(),
) || sources[0];

const screenshot = primarySource.thumbnail;
const resized = screenshot.resize({ width: physicalSize.width, height: physicalSize.height });

return {
  base64: resized.toJPEG(75).toString('base64'),
  scaleFactor,
};
```

Falls back to `super.screenshot()` (nut-js `screen.grab()`) if no capture source is found.

---

### 3c. Browser Automation — Puppeteer-core

The `LocalBrowser` / `BrowserOperator` class uses **puppeteer-core** to control Chrome/Edge:

- Launches or connects to an existing browser instance
- Takes viewport screenshots
- Synthesizes clicks, keypresses, and form fills on the **page DOM** level
- Scope: browser only (not full OS)

---

### 3d. Remote Computer Operator

HTTP clients in `apps/ui-tars/src/main/remote/` talk to an external **proxy/sandbox service**:

- `RemoteComputerOperator` implements the same `Operator` interface
- Sends screenshots requests + receives images over HTTP
- Executes actions via remote injection
- Still uses nut-js `Key` type mappings locally for hotkey translation

---

### 3e. macOS Permissions Handling

Two dedicated packages manage system permissions:

- `@computer-use/node-mac-permissions` — **Accessibility** permission (required for mouse/keyboard control)
- `@computer-use/mac-screen-capture-permissions` — **Screen Recording** permission (required for screenshots)

The app checks and requests these on startup and shows warnings if missing.

---

## 4. Architecture — How the Pieces Connect

```
┌──────────────────────────────────────────────────────────────┐
│                    RENDERER PROCESS (React)                   │
│                                                              │
│  Pages / Chat UI / Settings                                  │
│       ↓                                                      │
│  useRunAgent.ts  →  api.ts (createClient proxy)              │
│  Zustand store  ←  zustandBridge subscription                │
└─────────────────────────┬────────────────────────────────────┘
                          │  contextBridge (window.electron)
┌─────────────────────────▼────────────────────────────────────┐
│                     PRELOAD SCRIPT                            │
│                                                              │
│  Exposes: window.electron (invoke helpers, settings, utio)   │
│           window.zustandBridge (getState/subscribe)          │
└─────────────────────────┬────────────────────────────────────┘
                          │  ipcRenderer.invoke(channel, input)
┌─────────────────────────▼────────────────────────────────────┐
│                      MAIN PROCESS                             │
│                                                              │
│  main.ts                                                     │
│   ├── registerIpcMain(ipcRoutes)                             │
│   ├── Tray / Windows / ScreenMarker widget                   │
│   ├── UTIO (telemetry)                                       │
│   └── Zustand vanilla store (AppState)                       │
│                                                              │
│  ipcRoutes/                                                  │
│   ├── agent.ts  →  runAgent / stopRun / setInstructions      │
│   ├── screen.ts →  screenshot, display info                  │
│   ├── window.ts →  show/hide windows                         │
│   ├── browser.ts→  browser lifecycle                         │
│   └── setting.ts→  read/write settings                       │
│                                                              │
│  services/runAgent.ts                                        │
│   ├── Picks Operator (local-computer / local-browser / remote│
│   ├── Builds systemPrompt (getSpByModelVersion)              │
│   ├── Constructs GUIAgent                                    │
│   └── Handles beforeAgentRun / afterAgentRun window state    │
└─────────────────────────┬────────────────────────────────────┘
                          │
┌─────────────────────────▼────────────────────────────────────┐
│                @ui-tars/sdk — GUIAgent                        │
│                                                              │
│  while (true):                                               │
│   1. operator.screenshot()   ← desktopCapturer / nut.js      │
│   2. UITarsModel.invoke()    ← OpenAI-compatible VLM API     │
│   3. actionParser()          ← parse text → PredictionParsed │
│   4. operator.execute()      ← nut.js / Puppeteer / remote   │
│   5. onData callback         ← UI feedback (overlays, chat)  │
└──────────────────────────────────────────────────────────────┘
```

**IPC Pattern — Typed without code generation:**

```typescript
// Main: registerIpcMain wires channel name = procedure key
for (const [name, route] of Object.entries(router)) {
  ipcMain.handle(name, (e, payload) => {
    return route.handle({ context: { sender: e.sender }, input: payload });
  });
}

// Renderer: Proxy-based typed client
return new Proxy({}, {
  get: (_, prop) => {
    return (input) => ipcInvoke(prop.toString(), input);
  },
});
```

---

## 5. AI / Model Integration

### Model Client — OpenAI-compatible

`UITarsModel` wraps the **`openai` npm package** (`^5.5.1`) pointing to any OpenAI-compatible server:

```typescript
const openai = new OpenAI({
  baseURL: settings.baseURL,   // e.g. Hugging Face, Volcengine Ark
  apiKey: settings.apiKey,
  model: settings.model,       // e.g. "UI-TARS-1.5", "Doubao-1.5-UI-TARS"
});
```

### Two API Modes

| Mode | API Call | When used |
|------|----------|-----------|
| **Chat Completions** | `openai.chat.completions.create(...)` | Default; `thinking: { type: 'disabled' }` for thinking models |
| **Responses API** | `openai.responses.create(...)` | When `useResponsesApi` is enabled in settings; supports `previous_response_id` chaining |

### Supported Providers (from docs)

| Model | Provider | Endpoint type |
|-------|----------|---------------|
| UI-TARS-1.5 | Hugging Face Inference Endpoints | OpenAI-compatible |
| Doubao-1.5-UI-TARS (15B / 20B) | Volcengine Ark | OpenAI-compatible |
| Remote operator VLM | Proxied via `FREE_MODEL_BASE_URL` | Internal proxy + `getAuthHeader()` |

### Model Versions & Coordinate Scaling

The `UITarsModelVersion` enum controls how coordinates are parsed:

- **V1.0** — baseline normalization
- **V1.5** — "smart resize" coordinate system
- **Doubao 1.5 15B / 20B** — specific factor adjustments

The `@ui-tars/action-parser` handles all version-specific scaling via `resize factors`.

### Responses API State Management (long runs)

- Tracks **head image response IDs** in a sliding window
- **Deletes older image responses** from the API state when the window moves
- Reduces cost and API state footprint for long multi-step runs

---

## 6. Pipeline: User Input → AI → Desktop Action

| Step | Location | Technology |
|------|----------|------------|
| **1. User types instruction** | Renderer — Chat UI | React, controlled input |
| **2. Submit** | `useRunAgent.ts` | Zustand state update |
| **3. Set state** | `api.setInstructions()`, `api.setMessages()`, `api.setSessionHistoryMessages()` | IPC → ipcRenderer.invoke |
| **4. Trigger agent** | `api.runAgent()` | IPC → `ipcMain.handle('runAgent', ...)` |
| **5. Pre-run setup** | `services/runAgent.ts` | Hide main window, show ScreenMarker widget; pick Operator |
| **6. Build system prompt** | `getSpByModelVersion(modelVersion)` | String template with operator's `ACTION_SPACES` injected |
| **7. Screenshot** | `NutJSElectronOperator.screenshot()` | Electron `desktopCapturer` → JPEG @ 75% quality |
| **8. Build VLM message** | `toVlmModelFormat()` | Multimodal message array: system prompt + image + task |
| **9. Call VLM** | `UITarsModel.invoke()` | OpenAI client → Chat Completions or Responses API |
| **10. Parse response** | `actionParser({ prediction, factor, screenContext, scaleFactor, modelVer })` | `@ui-tars/action-parser` → `PredictionParsed[]` |
| **11. Execute action** | `operator.execute(parsedAction)` | nut-js (mouse/keyboard) or Puppeteer (browser) or remote HTTP |
| **12. Visual feedback** | `markClickPosition()`, `showPredictionMarker()` | sharp composites SVG overlay; ScreenMarker Electron window |
| **13. Update UI** | `onData` callback → Zustand → zustandBridge → renderer | Zustand bridge, React re-render |
| **14. Loop** | `GUIAgent.run()` | Repeat steps 7–13 until `finished` / `call_user` / stop / error |
| **15. Post-run teardown** | `afterAgentRun()` | Restore main window, hide widget |

### Coordinate Flow Detail

```
VLM output (text): "click(0.45, 0.32)"
          ↓
action-parser: normalize by resize factor (model-version-specific)
          ↓
parseBoxToScreenCoords(): multiply by screen width/height
          ↓
Apply scaleFactor (HiDPI / Retina)
          ↓
nut-js: mouse.move(straightTo({ x: 1440, y: 960 }))
```

---

## 7. Build System & Packaging

### Development

```
pnpm dev:ui-tars
  → Turbo: ui-tars-desktop#dev
    → electron-vite dev
      → HMR for renderer (React/Vite)
      → Rebuild main + preload on change
```

### Production Build

```
electron-vite build
  → dist/main/     (Node.js / Electron main)
  → dist/preload/  (contextBridge script)
  → dist/renderer/ (React SPA)
```

Special build features:
- **bytecodePlugin** — compiles main process JS to V8 bytecode for protection
- **Manual chunk `app_private`** — isolates env-based secret strings
- **Native `.node` resolve** — screen capture permissions module

### Packaging — Electron Forge (NOT electron-builder)

```
electron-forge make
```

| Maker | Output |
|-------|--------|
| `@electron-forge/maker-dmg` | macOS `.dmg` |
| `@electron-forge/maker-squirrel` | Windows installer |
| `@electron-forge/maker-zip` | ZIP archive |
| `@electron-forge/maker-pkg` | macOS `.pkg` |

**Key Forge config behaviors:**
- **ASAR packing** with unpack rules for `@img`, `sharp`, `@computer-use` native modules
- **Fuses** — `RunAsNode: false`, `OnlyLoadAppFromAsar: true` (skipped in `CI=e2e` mode)
- **macOS signing** — `osxSign` + `osxNotarize` via environment variables
- **GitHub publisher** — publishes draft releases
- **Native dependency copying** — `getExternalPkgs()` allows `libnut-{darwin|win32|linux}`

### Library Packages Build

All `packages/ui-tars/*` and `packages/agent-infra/*` use **`@rslib/core 0.10.0`** as their bundler.

### Testing

- **Unit:** Vitest (root + per-package)
- **E2E:** Playwright (`test:e2e`) with a special `build:e2e` Forge variant

---

## 8. Key Files

| File | Purpose |
|------|---------|
| `apps/ui-tars/src/main/main.ts` | Electron app entry — lifecycle, IPC registration, permissions, tray, display media handler |
| `apps/ui-tars/src/main/services/runAgent.ts` | Wires settings → operators → GUIAgent; telemetry hooks; window management |
| `apps/ui-tars/src/main/ipcRoutes/agent.ts` | `runAgent` / `stopRun` / `setInstructions` IPC procedures |
| `apps/ui-tars/src/main/ipcRoutes/index.ts` | Composes all IPC routers into one |
| `apps/ui-tars/src/preload/index.ts` | contextBridge API surface exposed to renderer |
| `apps/ui-tars/src/renderer/src/api.ts` | Typed IPC client (Proxy-based) |
| `apps/ui-tars/src/renderer/src/hooks/useRunAgent.ts` | User-facing flow: input → agent start |
| `apps/ui-tars/src/main/agent/operator.ts` | Electron-specific operator: desktopCapturer screenshot + Win typing override |
| `apps/ui-tars/electron.vite.config.ts` | Build configuration: splits, externals, bytecode chunk, native resolve |
| `apps/ui-tars/forge.config.ts` | Forge packaging, signing, ASAR, native deps |
| `packages/ui-tars/sdk/src/GUIAgent.ts` | Core agent loop — screenshot → VLM → parse → execute |
| `packages/ui-tars/sdk/src/Model.ts` | OpenAI client wrapper + action parsing glue |
| `packages/ui-tars/operators/nut-js/src/index.ts` | All OS-level automation: mouse, keyboard, scroll, screenshot |
| `packages/ui-tars/operators/browser-operator/src/browser-operator.ts` | Puppeteer-based browser automation |
| `packages/ui-tars/electron-ipc/src/main/registerIpcMain.ts` | IPC channel registration in main |
| `packages/ui-tars/electron-ipc/src/renderer/createClient.ts` | Proxy-based typed invoke client for renderer |
| `apps/ui-tars/src/main/utils/image.ts` | Sharp-based overlay generation for click markers |
| `apps/ui-tars/src/main/shared/setOfMarks.ts` | Set-of-Marks SVG/bounding box overlay logic |
| `docs/quick-start.md` | Model setup, permissions walkthrough, operator modes |

---

## 9. Unique & Noteworthy Patterns

### 9a. Dual Screenshot Strategy

Two capture paths exist:

| Context | Method | Why |
|---------|--------|-----|
| Electron Desktop app | `desktopCapturer.getSources()` + JPEG pipeline | Better macOS/Windows permission integration; HiDPI-aware |
| CLI / SDK standalone | nut-js `screen.grab()` | No Electron context available |

Fallback: if `desktopCapturer` finds no source, falls back to `super.screenshot()` (nut-js).

---

### 9b. Set-of-Marks (SoM) Visualization

After the VLM responds with bounding boxes, the app generates **visual overlays**:

1. Parses model bounding box output via `parseBoxToScreenCoords`
2. Generates **SVG element markers** with coordinate data
3. Composites them onto the screenshot using **sharp**
4. Displays in: chat gallery view + a live **ScreenMarker Electron window** (separate BrowserWindow, always-on-top, transparent) during local computer runs

---

### 9c. Action Space as Prompt Injection

Each operator declares its own `MANUAL.ACTION_SPACES` — the exact verbs and parameters the model is allowed to output:

```typescript
// In GUIAgent, system prompt is built as:
const systemPrompt = SYSTEM_PROMPT_TEMPLATE
  .replace('{ACTION_SPACES}', operator.MANUAL.ACTION_SPACES);
```

This means the **VLM's grammar is dynamically constrained** to what the current executor supports. Switch operator → different action vocabulary → different model behavior.

---

### 9d. Coordinate Normalization Pipeline

The model outputs **normalized floats** (0–1 range) as text. The action-parser handles:

- Version-aware resize factors (V1.0 vs V1.5 vs Doubao models)
- V1.5 "smart resize" coordinate system
- Multiplication by actual screen width/height
- HiDPI `scaleFactor` application

This means the same model can target different resolution displays correctly.

---

### 9e. Typed IPC Without Code Generation

Most Electron apps use auto-generated types or `as any` for IPC. UI-TARS uses a clean pattern:

```typescript
// Define router (main process)
const router = initIpc.create().router({
  runAgent: procedure.input<RunAgentInput>().handle(async ({ input }) => { ... }),
  stopRun: procedure.handle(async () => { ... }),
});

// Register (main process)
registerIpcMain(router);   // loops Object.entries → ipcMain.handle(name, ...)

// Consume (renderer)
const api = createClient<typeof router>({ ipcInvoke: window.electron.ipcInvoke });
await api.runAgent({ task: '...' });   // fully typed!
```

Channel name = object key. Type inference flows through without any code generation step.

---

### 9f. Responses API Sliding Window

For long-running tasks (many screenshots), sending all images each turn is expensive. The Responses API mode:

- Chains requests via `previous_response_id`
- Tracks which response IDs contain images
- **Deletes old image responses** from the chain when the sliding window moves forward
- Keeps the in-flight context lean while preserving action history

---

### 9g. Windows Typing via Clipboard

On Windows, the `type` action in `NutJSOperator` avoids `keyboard.type(text)` entirely:

```typescript
// Win32: use clipboard paste to handle unicode/IME correctly
await clipboard.setContent(text);
await keyboard.pressKey(Key.LeftControl, Key.V);
await keyboard.releaseKey(Key.LeftControl, Key.V);
```

This avoids keyboard driver limitations with non-ASCII characters and IME input methods.

---

## Summary: Which Step Uses What Tech

| What's happening | Technology |
|-----------------|------------|
| App shell & window management | Electron 34 |
| UI rendering | React + Vite + Tailwind CSS 4 |
| State management | Zustand (vanilla in main, bridge to renderer) |
| Main ↔ Renderer communication | Custom typed IPC (electron-ipc package, Proxy pattern) |
| Screenshot capture | Electron desktopCapturer → JPEG (primary) / nut-js screen.grab() (fallback/CLI) |
| Mouse & keyboard control | @computer-use/nut-js (nut-js fork) |
| Browser automation | Puppeteer-core 24 |
| Remote desktop control | Custom HTTP operator → external proxy service |
| AI model calls | openai npm package (Chat Completions + Responses API) |
| Model providers | Hugging Face Inference, Volcengine Ark (both OpenAI-compatible) |
| Response → action parsing | @ui-tars/action-parser (version-aware coordinate scaling) |
| Visual overlays / markers | sharp (image compositing) + SVG generation |
| macOS permissions | @computer-use/node-mac-permissions + mac-screen-capture-permissions |
| App packaging | Electron Forge 7 (DMG, Squirrel, ZIP, PKG makers) |
| Library bundling | @rslib/core 0.10.0 |
| Monorepo orchestration | Turborepo + pnpm workspaces |
| Testing | Vitest (unit) + Playwright (e2e) |
