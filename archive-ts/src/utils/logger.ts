import { appendFile, mkdir } from 'node:fs/promises';
import { dirname } from 'node:path';

/**
 * JSONL-based action logger (one JSON object per line).
 * Mirrors the ActionLogger pattern from ui-agent-bedrock-poc.
 * Each call appends a single line for easy streaming and post-run analysis.
 */
export class ActionLogger {
  private initialized = false;

  constructor(private readonly path: string) {}

  private async ensureDir(): Promise<void> {
    if (this.initialized) return;
    await mkdir(dirname(this.path), { recursive: true });
    this.initialized = true;
  }

  async log(record: Record<string, unknown>): Promise<void> {
    await this.ensureDir();
    const line = JSON.stringify({ ts: new Date().toISOString(), ...record }) + '\n';
    await appendFile(this.path, line, 'utf8');
  }
}

/**
 * Lightweight console logger with leveled output.
 * Keeps the CLI readable without pulling in a full logging library.
 */
export const log = {
  info: (...args: unknown[]) => console.log('[info]', ...args),
  warn: (...args: unknown[]) => console.warn('[warn]', ...args),
  error: (...args: unknown[]) => console.error('[error]', ...args),
  debug: (...args: unknown[]) => {
    if (process.env.DEBUG) console.log('[debug]', ...args);
  },
};
