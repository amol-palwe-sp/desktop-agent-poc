import { BedrockRuntimeClient, InvokeModelCommand } from '@aws-sdk/client-bedrock-runtime';
import { fromEnv, fromIni } from '@aws-sdk/credential-providers';
import type { Message, ContentBlock, ToolUseBlock } from '../types.js';
import { log } from '../utils/logger.js';

export interface TokenUsage {
  inputTokens: number;
  outputTokens: number;
}

export interface BedrockResponse {
  /** All content blocks in the assistant turn. */
  content: ContentBlock[];
  /** 'end_turn' = Claude is done. 'tool_use' = Claude wants to call a tool. */
  stopReason: 'end_turn' | 'tool_use' | string;
  usage: TokenUsage;
}

export interface BedrockClientOptions {
  region: string;
  profile?: string;
  modelId: string;
  maxTokens: number;
  /** Screen dimensions sent to the Computer Use tool definition. */
  displayWidth: number;
  displayHeight: number;
}

// Bedrock InvokeModel supports the 2024-10-22 computer use version.
// Newer beta versions (2025-01-24, 2025-11-24) are only available on the
// direct Anthropic API, not through Bedrock inference profiles.
const COMPUTER_USE_BETA  = 'computer-use-2024-10-22';
const COMPUTER_TOOL_TYPE = 'computer_20241022';

/**
 * Bedrock Runtime client for Claude Computer Use.
 *
 * Unlike the plain vision approach, Computer Use is a multi-turn protocol:
 *   1. We send user goal + conversation history
 *   2. Claude returns tool_use blocks (screenshot / click / type / key / …)
 *   3. We execute each tool, capture results (screenshots as images, actions as text)
 *   4. We send tool_result blocks back → Claude decides next action
 *   5. Repeat until stop_reason = 'end_turn'
 *
 * Credential resolution:
 *   - AWS_ACCESS_KEY_ID present → fromEnv() (picks up SESSION_TOKEN too)
 *   - otherwise → fromIni(profile)
 */
export class BedrockClient {
  private readonly client: BedrockRuntimeClient;
  readonly modelId: string;
  private readonly maxTokens: number;
  readonly displayWidth: number;
  readonly displayHeight: number;

  constructor(opts: BedrockClientOptions) {
    this.modelId = opts.modelId;
    this.maxTokens = opts.maxTokens;
    this.displayWidth = opts.displayWidth;
    this.displayHeight = opts.displayHeight;

    const credentials = process.env.AWS_ACCESS_KEY_ID
      ? fromEnv()
      : fromIni({ profile: opts.profile ?? 'default' });

    this.client = new BedrockRuntimeClient({ region: opts.region, credentials });
  }

  /**
   * Send one turn of the conversation to Claude and return its response.
   * The caller is responsible for maintaining the messages array and appending
   * the returned assistant turn + tool results before the next call.
   */
  async sendTurn(
    systemPrompt: string,
    messages: Message[],
  ): Promise<BedrockResponse> {
    const body = {
      anthropic_version: 'bedrock-2023-05-31',
      max_tokens: this.maxTokens,
      system: systemPrompt,
      // For Bedrock InvokeModel, beta flags must be in the request body —
      // HTTP headers added by SDK middleware are stripped before the model layer.
      anthropic_beta: [COMPUTER_USE_BETA],
      tools: [
        {
          type: COMPUTER_TOOL_TYPE,
          name: 'computer',
          display_width_px: this.displayWidth,
          display_height_px: this.displayHeight,
          display_number: 1,
        },
      ],
      messages,
    };

    const command = new InvokeModelCommand({
      modelId: this.modelId,
      contentType: 'application/json',
      accept: 'application/json',
      body: new TextEncoder().encode(JSON.stringify(body)),
    });

    try {
      const response = await this.client.send(command);
      const json = JSON.parse(new TextDecoder().decode(response.body));

      const content: ContentBlock[] = json.content ?? [];
      const stopReason: string = json.stop_reason ?? 'end_turn';
      const usage: TokenUsage = {
        inputTokens: json.usage?.input_tokens ?? 0,
        outputTokens: json.usage?.output_tokens ?? 0,
      };

      return { content, stopReason, usage };
    } catch (err) {
      const msg = err instanceof Error ? err.message : String(err);
      if (msg.includes('inference profile') || msg.includes('on-demand throughput')) {
        throw new Error(
          `Bedrock rejected model id "${this.modelId}". Use an inference profile ARN. AWS: ${msg}`,
        );
      }
      log.error('[BedrockClient] invoke failed:', msg);
      throw err;
    }
  }

  /** Extract only the tool_use blocks from a response content array. */
  static toolUseBlocks(content: ContentBlock[]): ToolUseBlock[] {
    return content.filter((b): b is ToolUseBlock => b.type === 'tool_use');
  }

  /** Extract the final text reply (used when stop_reason = 'end_turn'). */
  static textContent(content: ContentBlock[]): string {
    return content
      .filter((b): b is { type: 'text'; text: string } => b.type === 'text')
      .map((b) => b.text)
      .join('');
  }
}
