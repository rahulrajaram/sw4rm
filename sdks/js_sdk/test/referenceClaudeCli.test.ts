import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { createClaudeRunner } from '../reference-services/agents/claude_cli.ts';

// Stands in for the real CLI: records its arguments and prints a set reply.
const FAKE_CLI = `#!${process.execPath}
const fs = require('node:fs');
fs.appendFileSync(process.env.FAKE_CALLS, JSON.stringify(process.argv.slice(2)) + '\\n');
const reply = fs.readFileSync(process.env.FAKE_REPLY, 'utf8');
const half = Math.floor(reply.length / 2);
process.stdout.write(reply.slice(0, half));
setTimeout(() => process.stdout.write(reply.slice(half)), 50);
`;

describe.skipIf(process.platform === 'win32')('claude CLI sessions', () => {
  let dir: string;
  const errors: string[] = [];
  beforeEach(() => {
    dir = fs.mkdtempSync(path.join(os.tmpdir(), 'sw4rm-js-claude-'));
    fs.writeFileSync(path.join(dir, 'claude.cjs'), FAKE_CLI, { mode: 0o755 });
    vi.stubEnv('CLAUDE_CLI', path.join(dir, 'claude.cjs'));
    vi.stubEnv('FAKE_CALLS', path.join(dir, 'calls'));
    vi.stubEnv('FAKE_REPLY', path.join(dir, 'reply'));
    errors.length = 0;
  });
  afterEach(() => {
    vi.unstubAllEnvs();
    fs.rmSync(dir, { recursive: true, force: true });
  });

  const runner = () => createClaudeRunner({
    sessionFile: path.join(dir, 'session'), log: () => undefined, logError: (m) => { errors.push(m); },
  });
  const reply = (event: object) =>
    fs.writeFileSync(path.join(dir, 'reply'), `${JSON.stringify({ type: 'result', ...event })}\n`);
  /** The arguments of each call after those that every call has. */
  const sessionArgs = () => fs.readFileSync(path.join(dir, 'calls'), 'utf8').trim().split('\n')
    .map((line) => JSON.parse(line).slice(5));

  it('resumes the conversation of the previous successful call', async () => {
    const run = runner();
    reply({ session_id: 's1', result: '```json\n{"n": 1}\n```' });
    expect(await run('one')).toEqual({ n: 1 });
    reply({ session_id: 's2', result: 'Here: {"n": 2}' });
    expect(await run('two')).toEqual({ n: 2 });
    await run('three');
    expect(sessionArgs()).toEqual([[], ['--resume', 's1'], ['--resume', 's2']]);
  });

  it.each([
    ['has no JSON', { session_id: 's2', result: 'sorry' }],
    ['is an error', { session_id: 's2', result: '{"n": 1}', is_error: true }],
  ])('starts afresh after a reply that %s', async (_name, failed) => {
    const run = runner();
    reply({ session_id: 's1', result: '{}' });
    await run('one');
    reply(failed);
    await run('two');
    await run('three');
    expect(sessionArgs()).toEqual([[], ['--resume', 's1'], []]);
  });

  it('does not resume a session left over from an earlier process', async () => {
    fs.writeFileSync(path.join(dir, 'session'), 'old');
    reply({ session_id: 's1', result: '{}' });
    await runner()('one');
    expect(sessionArgs()).toEqual([[]]);
  });

  it('reports a missing CLI and answers with nothing', async () => {
    vi.stubEnv('CLAUDE_CLI', path.join(dir, 'missing'));
    expect(await runner()('one')).toEqual({});
    expect(errors).toEqual([expect.stringContaining('not found')]);
  });
});
