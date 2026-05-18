#!/usr/bin/env node
import { Command } from 'commander';
import { DesktopAgent } from './agent/DesktopAgent.js';
import { BedrockClient } from './bedrock/BedrockClient.js';
import { NutJSOperator } from './operator/NutJSOperator.js';
import { loadConfig } from './utils/config.js';
import { ActionLogger, log } from './utils/logger.js';

async function main(): Promise<void> {
  const program = new Command();

  program
    .name('desktop-agent')
    .description('CLI desktop automation agent — AWS Bedrock + Claude Computer Use + nut-js')
    .requiredOption('-g, --goal <text>', 'Goal in natural language')
    .option('--max-steps <n>', 'Override AGENT_MAX_STEPS', (v) => Number.parseInt(v, 10))
    .option('--delay <ms>', 'Override AGENT_STEP_DELAY_MS between actions', (v) => Number.parseInt(v, 10))
    .option('--no-countdown', 'Skip the startup countdown (useful when terminal is already minimized)')
    .helpOption('-h, --help', 'Show help')
    .parse(process.argv);

  const opts = program.opts<{
    goal: string;
    maxSteps?: number;
    delay?: number;
    countdown: boolean;
  }>();

  const cfg = loadConfig();
  if (opts.maxSteps !== undefined) cfg.agentMaxSteps = opts.maxSteps;
  if (opts.delay    !== undefined) cfg.agentStepDelayMs = opts.delay;
  if (!opts.countdown)             cfg.agentStartupDelayMs = 0;

  log.info(`Model:    ${cfg.bedrockModelId}`);
  log.info(`Region:   ${cfg.awsRegion}`);
  log.info(`Screen:   ${cfg.displayWidth}x${cfg.displayHeight} (set DISPLAY_WIDTH/HEIGHT if different)`);
  log.info(`Creds:    ${process.env.AWS_ACCESS_KEY_ID ? 'env keys (AWS_ACCESS_KEY_ID)' : `profile=${cfg.awsProfile ?? 'default'}`}`);

  const bedrock = new BedrockClient({
    region:        cfg.awsRegion,
    profile:       cfg.awsProfile,
    modelId:       cfg.bedrockModelId,
    maxTokens:     cfg.bedrockMaxTokens,
    displayWidth:  cfg.displayWidth,
    displayHeight: cfg.displayHeight,
  });

  const operator = new NutJSOperator();
  const logger   = new ActionLogger(cfg.logFile);

  const agent = new DesktopAgent({
    goal:               opts.goal,
    bedrock,
    operator,
    logger,
    maxSteps:           cfg.agentMaxSteps,
    stepDelayMs:        cfg.agentStepDelayMs,
    screenshotMaxWidth: cfg.agentScreenshotMaxWidth,
    startupDelayMs:     cfg.agentStartupDelayMs,
  });

  const onSigint = (): void => {
    log.warn('Caught SIGINT — requesting graceful stop.');
    agent.stop();
  };
  process.on('SIGINT', onSigint);

  try {
    const result = await agent.run();
    process.exitCode = result.status === 'completed' ? 0 : 2;
  } catch (err) {
    log.error('Fatal:', err instanceof Error ? err.message : String(err));
    process.exitCode = 1;
  } finally {
    process.off('SIGINT', onSigint);
  }
}

main();
