// Runs the `claude` CLI for the scheduler and the demo agents.

import { spawn } from 'node:child_process';
import fs from 'node:fs';
import { createInterface } from 'node:readline';

export interface ClaudeRunnerOptions {
  /** Where the CLI's session ID is kept between calls. */
  sessionFile: string;
  log: (message: string) => void;
  logError: (message: string) => void;
}

function ts(): string { return new Date().toISOString().replace(/\..+$/, ''); }

/** Remove a Markdown code fence around the text, if there is one. */
function withoutFence(text: string): string {
  const trimmed = text.trim();
  if (!trimmed.startsWith('```')) return trimmed;
  const inner = trimmed.split(/\r?\n/).slice(1).join('\n');
  return inner.trim().endsWith('```') ? inner.split(/\r?\n/).slice(0, -1).join('\n') : inner;
}

function parseObject(text: string): any | undefined {
  try {
    const value = JSON.parse(text);
    return value && typeof value === 'object' ? value : undefined;
  } catch {
    return undefined;
  }
}

export function extractFirstJsonObject(text: string): any | undefined {
  const s = (text || '').trim();
  const whole = parseObject(s) ?? parseObject(withoutFence(s));
  if (whole) return whole;
  const start = s.indexOf('{');
  if (start === -1) return undefined;
  let depth = 0;
  for (let i = start; i < s.length; i++) {
    if (s[i] === '{') depth++;
    else if (s[i] === '}' && --depth === 0) return parseObject(s.slice(start, i + 1));
  }
  return undefined;
}

/** The piece of text that a streaming event adds to the answer. */
function streamedText(event: any): string {
  const text =
    event?.type === 'content_block_delta' && event.delta?.type === 'text_delta' ? event.delta.text
    : event?.type === 'content_block_start' && event.content_block?.type === 'text' ? event.content_block.text
    : event?.type === 'message_delta' ? event.delta?.partial_json
    : '';
  return typeof text === 'string' ? text : '';
}

/**
 * Return a function that sends a prompt to the CLI and resolves to the JSON
 * object in its answer, or to `{}` if there is none.
 *
 * A call continues the conversation of the previous one if that succeeded.
 * `CLAUDE_CLI` overrides the program.
 */
export function createClaudeRunner(options: ClaudeRunnerOptions): (prompt: string) => Promise<any> {
  const { sessionFile, log, logError } = options;
  let sessionReady = false;

  const readSessionId = (): string | undefined => {
    try { return fs.readFileSync(sessionFile, 'utf8').trim() || undefined; } catch { return undefined; }
  };

  return async (prompt) => {
    log(`${ts()} claude prompt (first 400):\n${prompt.slice(0, 400)}`);
    const cli = process.env.CLAUDE_CLI || 'claude';
    const args = ['-p', prompt, '--output-format', 'stream-json', '--verbose'];
    const previous = sessionReady ? readSessionId() : undefined;
    // `--session-id` would name a new conversation; `--resume` continues one.
    if (previous) args.push('--resume', previous);
    log(`LLM invoke: cli=${cli} resume=${previous ?? '-'}`);

    const proc = spawn(cli, args, { stdio: ['ignore', 'pipe', 'ignore'] });
    const started = new Promise<boolean>((resolve) => {
      proc.once('spawn', () => resolve(true));
      proc.once('error', () => resolve(false));
    });

    let text = '';
    let result: any;
    // Reads whole lines, however the output is split into chunks.
    for await (const line of createInterface({ input: proc.stdout })) {
      const event = parseObject(line);
      text += streamedText(event);
      if (event?.type === 'result') result = event;
    }
    if (!await started) {
      logError('claude CLI not found on PATH. Please install and authenticate it.');
      sessionReady = false;
      return {};
    }

    const answer = typeof result?.result === 'string' ? withoutFence(result.result)
      : result?.result ? JSON.stringify(result.result)
      : text.trim();
    const parsed = extractFirstJsonObject(answer) ?? extractFirstJsonObject(text);
    if (answer.includes('Invalid API key')) {
      logError('Claude CLI reports Invalid API key. Run `claude login` and retry.');
    }
    const session = typeof result?.session_id === 'string' ? result.session_id : undefined;
    if (session) {
      try { fs.writeFileSync(sessionFile, session, 'utf8'); } catch { /* The next call starts afresh. */ }
    }
    // Do not continue a conversation that failed.
    sessionReady = Boolean(session && parsed && result.is_error !== true);
    log(`${ts()} claude session=${session ?? '-'}, result_excerpt (first 400):\n${answer.slice(0, 400)}`);
    return parsed ?? {};
  };
}
