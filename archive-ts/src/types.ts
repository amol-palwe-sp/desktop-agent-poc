/**
 * Shared types for the desktop agent — vision-based edition.
 *
 * We use real pixel coordinates (e.g. 1728×1117) throughout.
 * Claude is told the screen dimensions in the system prompt and reasons
 * about positions before outputting integer pixel coordinates.
 */

// ── Actions Claude can output ─────────────────────────────────────────────────

export type VisionAction =
  | { action: 'click';         x: number; y: number }
  | { action: 'double_click';  x: number; y: number }
  | { action: 'right_click';   x: number; y: number }
  | { action: 'mouse_move';    x: number; y: number }
  | { action: 'type';          text: string }
  | { action: 'key';           keys: string }
  | { action: 'scroll';        x: number; y: number; direction: 'up' | 'down' | 'left' | 'right'; amount?: number }
  | { action: 'drag';          from_x: number; from_y: number; to_x: number; to_y: number }
  | { action: 'done';          message: string }
  | { action: 'error';         message: string };

// ── Multi-turn conversation messages ─────────────────────────────────────────

export interface TextContent   { type: 'text';  text: string }
export interface ImageContent  { type: 'image'; source: { type: 'base64'; media_type: 'image/jpeg' | 'image/png'; data: string } }
export type MessageContent = TextContent | ImageContent;

export interface ConversationMessage {
  role: 'user' | 'assistant';
  content: MessageContent[];
}

// ── Screenshot output ─────────────────────────────────────────────────────────

export interface ScreenshotResult {
  buffer: Buffer;
  width: number;
  height: number;
  scaleFactor: number;
}
