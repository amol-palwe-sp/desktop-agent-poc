import 'dotenv/config';

/**
 * Strongly-typed configuration loaded from .env / process.env.
 * Mirrors the PocConfig pattern from ui-agent-bedrock-poc.
 */
export interface Config {
  awsRegion: string;
  awsProfile?: string;
  bedrockModelId: string;
  bedrockMaxTokens: number;
  agentMaxSteps: number;
  /** Pause after each tool action so the OS has time to react (ms). */
  agentStepDelayMs: number;
  agentScreenshotMaxWidth: number;
  /** Countdown before first turn — lets you minimize the terminal (ms). */
  agentStartupDelayMs: number;
  /** Screen width passed to the Computer Use tool definition (pixels). */
  displayWidth: number;
  /** Screen height passed to the Computer Use tool definition (pixels). */
  displayHeight: number;
  logFile: string;
}

function requireEnv(name: string): string {
  const value = process.env[name];
  if (!value || value.trim() === '') {
    throw new Error(
      `Missing required environment variable: ${name}. ` +
        `Copy .env.example to .env and fill in the values.`,
    );
  }
  return value.trim();
}

function intEnv(name: string, fallback: number): number {
  const raw = process.env[name];
  if (!raw) return fallback;
  const n = Number.parseInt(raw, 10);
  if (Number.isNaN(n)) {
    throw new Error(`Invalid integer for ${name}: ${raw}`);
  }
  return n;
}

function floatEnv(name: string, fallback: number): number {
  const raw = process.env[name];
  if (!raw) return fallback;
  const n = Number.parseFloat(raw);
  if (Number.isNaN(n)) {
    throw new Error(`Invalid float for ${name}: ${raw}`);
  }
  return n;
}

export function loadConfig(): Config {
  return {
    awsRegion: process.env.AWS_REGION ?? 'us-east-1',
    awsProfile: process.env.AWS_PROFILE,
    bedrockModelId: requireEnv('BEDROCK_MODEL_ID'),
    bedrockMaxTokens: intEnv('BEDROCK_MAX_TOKENS', 4096),
    agentMaxSteps: intEnv('AGENT_MAX_STEPS', 30),
    agentStepDelayMs: intEnv('AGENT_STEP_DELAY_MS', 1000),
    agentScreenshotMaxWidth: intEnv('AGENT_SCREENSHOT_MAX_WIDTH', 1280),
    agentStartupDelayMs: intEnv('AGENT_STARTUP_DELAY_MS', 5000),
    displayWidth: intEnv('DISPLAY_WIDTH', 1440),
    displayHeight: intEnv('DISPLAY_HEIGHT', 900),
    logFile: process.env.LOG_FILE ?? 'runs/desktop-agent-run.jsonl',
  };
}
