/*
 * Adapted from UI-TARS-desktop's NutJSOperator
 *   (packages/ui-tars/operators/nut-js/src/index.ts)
 * Original: Copyright (c) 2025 Bytedance, Inc. and its affiliates.
 * SPDX-License-Identifier: Apache-2.0
 *
 * Changes from original:
 *  - Removed @ui-tars/sdk, Electron, and @ui-tars/shared dependencies
 *  - executeComputerUseAction() replaces execute() — accepts Claude Computer Use
 *    action format with REAL PIXEL coordinates (no normalization needed)
 *  - screenshot() preserved unchanged from UI-TARS
 */
import {
  Button,
  Key,
  Point,
  clipboard,
  keyboard,
  mouse,
  screen,
  straightTo,
} from '@computer-use/nut-js';
import { Jimp } from 'jimp';
import type { CUAction, ScreenshotResult } from '../types.js';
import { sleep } from '../utils/sleep.js';
import { log } from '../utils/logger.js';

const COMMAND_KEY = process.platform === 'darwin' ? Key.LeftCmd : Key.LeftWin;
const CTRL_KEY    = process.platform === 'darwin' ? Key.LeftCmd : Key.LeftControl;

/**
 * NutJSOperator — drives the OS mouse, keyboard, and screen via nut-js.
 *
 * With Computer Use, coordinates are REAL PIXELS supplied by Claude — no
 * scaling or normalization is needed here. Claude is told the screen size
 * upfront and outputs coordinates relative to those dimensions.
 */
export class NutJSOperator {
  /**
   * Capture the full screen.
   * Mirrors the UI-TARS screenshot pipeline: grab → toRGB → resize to logical pixels.
   * Returns raw PNG buffer + logical dimensions for passing to Bedrock as image content.
   */
  async screenshot(): Promise<ScreenshotResult> {
    const grab = await screen.grab();
    const rgb  = await grab.toRGB();

    const scaleFactor    = rgb.pixelDensity.scaleX;
    const logicalWidth   = Math.round(rgb.width  / rgb.pixelDensity.scaleX);
    const logicalHeight  = Math.round(rgb.height / rgb.pixelDensity.scaleY);

    const jimpImage = await Jimp.fromBitmap({
      width:  rgb.width,
      height: rgb.height,
      data:   Buffer.from(rgb.data),
    });

    const png = await jimpImage
      .resize({ w: logicalWidth, h: logicalHeight })
      .getBuffer('image/png');

    const pngBuffer = Buffer.isBuffer(png) ? png : Buffer.from(png);

    log.debug(`[operator] screenshot ${logicalWidth}x${logicalHeight} (scale=${scaleFactor})`);
    return { buffer: pngBuffer, width: logicalWidth, height: logicalHeight, scaleFactor };
  }

  /**
   * Execute a single Claude Computer Use action.
   * Coordinates are already in real pixels — passed directly to nut-js.
   */
  async executeComputerUseAction(action: CUAction): Promise<void> {
    log.debug('[operator] execute', action);
    mouse.config.mouseSpeed = 3600;

    switch (action.action) {
      case 'screenshot':
        // handled by the agent loop (operator.screenshot() is called there)
        break;

      case 'mouse_move': {
        const [x, y] = action.coordinate;
        await mouse.move(straightTo(new Point(x, y)));
        break;
      }

      case 'left_click': {
        const [x, y] = action.coordinate;
        await mouse.move(straightTo(new Point(x, y)));
        await sleep(100);
        await mouse.click(Button.LEFT);
        break;
      }

      case 'double_click': {
        const [x, y] = action.coordinate;
        await mouse.move(straightTo(new Point(x, y)));
        await sleep(100);
        await mouse.doubleClick(Button.LEFT);
        break;
      }

      case 'right_click': {
        const [x, y] = action.coordinate;
        await mouse.move(straightTo(new Point(x, y)));
        await sleep(100);
        await mouse.click(Button.RIGHT);
        break;
      }

      case 'middle_click': {
        const [x, y] = action.coordinate;
        await mouse.move(straightTo(new Point(x, y)));
        await sleep(100);
        await mouse.click(Button.MIDDLE);
        break;
      }

      case 'left_click_drag': {
        const [sx, sy] = action.start_coordinate;
        const [ex, ey] = action.coordinate;
        await mouse.move(straightTo(new Point(sx, sy)));
        await sleep(100);
        await mouse.drag(straightTo(new Point(ex, ey)));
        break;
      }

      case 'type': {
        const content = action.text;
        if (!content) break;
        keyboard.config.autoDelayMs = 0;
        try {
          // Clipboard paste — reliable for unicode on all OSes (UI-TARS pattern)
          const original = await safelyGetClipboard();
          await clipboard.setContent(content);
          const pasteKey = process.platform === 'darwin' ? Key.LeftCmd : Key.LeftControl;
          await keyboard.pressKey(pasteKey, Key.V);
          await sleep(50);
          await keyboard.releaseKey(pasteKey, Key.V);
          await sleep(50);
          if (original !== null) await clipboard.setContent(original);
        } finally {
          keyboard.config.autoDelayMs = 500;
        }
        break;
      }

      case 'key': {
        // Computer Use uses xdotool-style key names ("Return", "ctrl+c", "super")
        const keys = mapCUKeys(action.text);
        if (keys.length > 0) {
          await keyboard.pressKey(...keys);
          await keyboard.releaseKey(...keys);
        }
        break;
      }

      case 'scroll': {
        const [x, y] = action.coordinate;
        await mouse.move(straightTo(new Point(x, y)));
        const times = action.num_scrolls ?? 3;
        const amount = times * 100;
        switch (action.direction) {
          case 'up':    await mouse.scrollUp(amount);    break;
          case 'down':  await mouse.scrollDown(amount);  break;
          default:
            log.warn(`[operator] unsupported scroll direction: ${action.direction}`);
        }
        break;
      }

      case 'cursor_position':
        // read-only — nothing to execute
        break;

      default: {
        const _exhaustive: never = action;
        log.warn('[operator] unknown Computer Use action', _exhaustive);
      }
    }
  }
}

async function safelyGetClipboard(): Promise<string | null> {
  try { return await clipboard.getContent(); }
  catch { return null; }
}

/**
 * Map a Computer Use key string to nut-js Key enum values.
 *
 * Computer Use uses xdotool-style names, e.g.:
 *   "Return", "ctrl+c", "super", "alt+F4", "shift+Tab"
 *
 * We split on "+" and map each token. Builds on the same alias table as
 * the original UI-TARS getHotkeys() implementation.
 */
export function mapCUKeys(keyStr: string): Key[] {
  if (!keyStr) return [];

  const aliasMap: Record<string, Key> = {
    return: Key.Enter,
    enter:  Key.Enter,
    escape: Key.Escape,
    esc:    Key.Escape,
    tab:    Key.Tab,
    space:  Key.Space,
    backspace: Key.Backspace,
    delete: Key.Delete,
    ctrl:   CTRL_KEY,
    control:CTRL_KEY,
    shift:  Key.LeftShift,
    alt:    Key.LeftAlt,
    option: Key.LeftAlt,
    meta:   COMMAND_KEY,
    super:  COMMAND_KEY,
    win:    COMMAND_KEY,
    cmd:    COMMAND_KEY,
    command:COMMAND_KEY,
    up:     Key.Up,
    down:   Key.Down,
    left:   Key.Left,
    right:  Key.Right,
    arrowup:   Key.Up,
    arrowdown: Key.Down,
    arrowleft: Key.Left,
    arrowright:Key.Right,
    pageup:   Key.PageUp,
    pagedown: Key.PageDown,
    home:  Key.Home,
    end:   Key.End,
    f1: Key.F1, f2: Key.F2, f3: Key.F3, f4: Key.F4,
    f5: Key.F5, f6: Key.F6, f7: Key.F7, f8: Key.F8,
    f9: Key.F9, f10: Key.F10, f11: Key.F11, f12: Key.F12,
  };

  // Lowercased Key enum for direct lookup
  const lowercaseKeyMap: Record<string, Key> = Object.fromEntries(
    Object.entries(Key).map(([k, v]) => [k.toLowerCase(), v as Key]),
  );

  return keyStr
    .split('+')
    .map((k) => k.trim().toLowerCase())
    .filter((k) => k.length > 0)
    .map((k) => aliasMap[k] ?? lowercaseKeyMap[k])
    .filter((k): k is Key => k !== undefined);
}
