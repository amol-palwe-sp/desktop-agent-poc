import { BedrockClient } from '../bedrock/BedrockClient.js';
import { NutJSOperator } from '../operator/NutJSOperator.js';
import type { Message, ContentBlock, ToolUseBlock, CUAction } from '../types.js';
import { ActionLogger, log } from '../utils/logger.js';
import { resizeForVision } from '../utils/imageUtils.js';
import { sleep } from '../utils/sleep.js';

export interface DesktopAgentOptions {
  goal: string;
  bedrock: BedrockClient;
  operator: NutJSOperator;
  logger: ActionLogger;
  /** Hard cap on Claude tool-use turns (not individual actions). */
  maxSteps: number;
  /** Pause after executing each tool action — gives the OS time to react. */
  stepDelayMs: number;
  screenshotMaxWidth: number;
  /** Countdown seconds before the first turn — lets you hide the terminal. */
  startupDelayMs: number;
}

export interface AgentRunResult {
  status: 'completed' | 'max_steps' | 'error';
  steps: number;
  totalInputTokens: number;
  totalOutputTokens: number;
  message?: string;
}

const SYSTEM_PROMPT = `\
You are a desktop automation agent controlling a real computer via the "computer" tool.

Your ONLY way to interact with the computer is through the computer tool actions:
- Take screenshots to see the current screen state
- Click, type, use keyboard shortcuts to accomplish the goal

IMPORTANT RULES:
1. ALWAYS take a screenshot first to see the current state of the screen.
2. After EVERY action (click, type, key press), take a screenshot to verify the result before proceeding.
3. When you see a terminal or IDE showing agent log lines like "[info] Step..." — IGNORE those windows. They are your own console. Focus on the application needed for the goal.
4. Be methodical: one action at a time, screenshot after each, verify before next step.
5. To open applications, prefer keyboard launchers: Cmd+Space (macOS Spotlight), Win key (Windows Start), or similar.
6. Declare the task complete only when you can see the final result in a screenshot.
7. If you cannot accomplish the goal after many attempts, explain clearly why in your final response.`;

/**
 * DesktopAgent — Computer Use edition.
 *
 * Follows the Anthropic Computer Use agent loop pattern:
 *   https://docs.anthropic.com/docs/build-with-claude/computer-use
 *
 * Unlike the plain-vision approach, Claude DRIVES this loop:
 *   1. We send the goal as the first user message
 *   2. Claude responds with tool_use blocks (screenshot / click / type / key / …)
 *   3. We execute each tool and return results as tool_result blocks
 *   4. Claude sees the results (screenshots as images) and decides next action
 *   5. Repeat until stop_reason = 'end_turn'
 *
 * Coordinates are REAL PIXELS — Claude knows the screen size from the tool definition
 * and outputs correct coordinates. No guessing or normalization needed.
 */
export class DesktopAgent {
  private totalInputTokens  = 0;
  private totalOutputTokens = 0;
  private stopRequested     = false;

  constructor(private readonly opts: DesktopAgentOptions) {}

  stop(): void { this.stopRequested = true; }

  async run(): Promise<AgentRunResult> {
    log.info(`Starting agent (Computer Use). Goal: "${this.opts.goal}"`);
    log.info(`Screen: ${this.opts.bedrock.displayWidth}x${this.opts.bedrock.displayHeight}`);
    log.info(`Max turns: ${this.opts.maxSteps}`);

    await this.opts.logger.log({ event: 'run_start', goal: this.opts.goal });

    // Startup countdown — gives you time to minimize the terminal.
    if (this.opts.startupDelayMs > 0) {
      const secs = Math.ceil(this.opts.startupDelayMs / 1000);
      log.info('⚠  Minimize or switch away from this terminal window!');
      for (let i = secs; i > 0; i--) {
        process.stdout.write(`\r[info] Starting in ${i}s ...`);
        await sleep(1000);
      }
      process.stdout.write('\r[info] Starting now.           \n');
    }

    // Conversation history — grows with every turn (Claude sees full context)
    const messages: Message[] = [
      {
        role: 'user',
        content: [{ type: 'text', text: `Please complete this task: ${this.opts.goal}` }],
      },
    ];

    for (let step = 0; step < this.opts.maxSteps; step++) {
      if (this.stopRequested) {
        return this.finalize('error', step, 'Stopped by user');
      }

      log.info(`--- Turn ${step + 1} / ${this.opts.maxSteps} ---`);
      const turnStart = Date.now();

      try {
        // ── 1. Send current conversation to Claude ──────────────────────────
        const response = await this.opts.bedrock.sendTurn(SYSTEM_PROMPT, messages);
        this.totalInputTokens  += response.usage.inputTokens;
        this.totalOutputTokens += response.usage.outputTokens;

        log.info(`  stop_reason: ${response.stopReason}  tokens: in=${response.usage.inputTokens} out=${response.usage.outputTokens}`);

        // Append Claude's reply to history
        messages.push({ role: 'assistant', content: response.content });

        // ── 2. If Claude is done — success ─────────────────────────────────
        if (response.stopReason === 'end_turn') {
          const finalText = BedrockClient.textContent(response.content);
          log.info(`  Claude finished: ${finalText.slice(0, 200)}`);
          await this.opts.logger.log({ event: 'run_end_turn', finalText });
          return this.finalize('completed', step + 1);
        }

        // ── 3. Execute tool_use blocks ──────────────────────────────────────
        const toolUses = BedrockClient.toolUseBlocks(response.content);
        if (toolUses.length === 0) {
          // No tools and not end_turn — shouldn't happen, but bail gracefully
          log.warn('  No tool_use blocks and stop_reason != end_turn. Stopping.');
          return this.finalize('error', step + 1, 'Unexpected response structure');
        }

        const toolResults: ContentBlock[] = [];

        for (const toolUse of toolUses) {
          if (this.stopRequested) break;

          const cuAction = toolUse.input as CUAction;
          log.info(`  tool: ${toolUse.name} / action: ${cuAction.action}`);

          await this.opts.logger.log({
            event: 'tool_use',
            step: step + 1,
            tool: toolUse.name,
            action: cuAction,
          });

          if (cuAction.action === 'screenshot') {
            // Take a screenshot and return it as an image in tool_result
            const shot = await this.opts.operator.screenshot();
            const resized = await resizeForVision(shot.buffer, this.opts.screenshotMaxWidth);
            log.info(`  screenshot ${resized.width}x${resized.height}`);

            toolResults.push({
              type: 'tool_result',
              tool_use_id: toolUse.id,
              content: [
                {
                  type: 'image',
                  source: {
                    type: 'base64',
                    media_type: 'image/jpeg',
                    data: resized.base64,
                  },
                },
              ],
            });
          } else {
            // Execute a real OS action (click / type / key / scroll / drag)
            try {
              await this.opts.operator.executeComputerUseAction(cuAction);
              log.info(`  ✓ ${describeAction(cuAction)}`);

              // Small delay after each action so the OS / app can react
              await sleep(this.opts.stepDelayMs);

              toolResults.push({
                type: 'tool_result',
                tool_use_id: toolUse.id,
                content: [{ type: 'text', text: 'Action executed successfully.' }],
              });
            } catch (execErr) {
              const msg = execErr instanceof Error ? execErr.message : String(execErr);
              log.error(`  ✗ ${describeAction(cuAction)} — ${msg}`);
              toolResults.push({
                type: 'tool_result',
                tool_use_id: toolUse.id,
                content: [{ type: 'text', text: `Error: ${msg}` }],
              });
            }
          }
        }

        // ── 4. Append tool results → Claude will see them next turn ────────
        messages.push({ role: 'user', content: toolResults });

        await this.opts.logger.log({
          event: 'turn',
          step: step + 1,
          actionsExecuted: toolUses.length,
          inputTokens: response.usage.inputTokens,
          outputTokens: response.usage.outputTokens,
          durationMs: Date.now() - turnStart,
        });

      } catch (err) {
        const msg = err instanceof Error ? err.message : String(err);
        log.error(`Turn ${step + 1} failed: ${msg}`);
        await this.opts.logger.log({ event: 'turn_error', step: step + 1, error: msg });
        return this.finalize('error', step + 1, msg);
      }
    }

    return this.finalize('max_steps', this.opts.maxSteps, 'Reached max turns without end_turn');
  }

  private async finalize(
    status: AgentRunResult['status'],
    steps: number,
    message?: string,
  ): Promise<AgentRunResult> {
    const result: AgentRunResult = {
      status, steps,
      totalInputTokens: this.totalInputTokens,
      totalOutputTokens: this.totalOutputTokens,
      message,
    };
    await this.opts.logger.log({ event: 'run_end', ...result });
    log.info('────────────────────────────────────────');
    log.info(`Run finished. status=${status}, turns=${steps}`);
    log.info(`Tokens — input: ${this.totalInputTokens}, output: ${this.totalOutputTokens}`);
    if (message) log.info(`Message: ${message}`);
    log.info('────────────────────────────────────────');
    return result;
  }
}

function describeAction(a: CUAction): string {
  switch (a.action) {
    case 'screenshot':    return 'screenshot';
    case 'left_click':    return `left_click(${a.coordinate})`;
    case 'right_click':   return `right_click(${a.coordinate})`;
    case 'middle_click':  return `middle_click(${a.coordinate})`;
    case 'double_click':  return `double_click(${a.coordinate})`;
    case 'mouse_move':    return `mouse_move(${a.coordinate})`;
    case 'left_click_drag': return `drag(${a.start_coordinate}→${a.coordinate})`;
    case 'type':          return `type("${a.text.slice(0, 40)}")`;
    case 'key':           return `key(${a.text})`;
    case 'scroll':        return `scroll(${a.direction} at ${a.coordinate})`;
    case 'cursor_position': return 'cursor_position';
  }
}
