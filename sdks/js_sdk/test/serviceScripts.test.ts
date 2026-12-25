import { execFileSync, spawn, type ChildProcess } from 'node:child_process';
import { randomUUID } from 'node:crypto';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { afterEach, beforeEach, describe, expect, it } from 'vitest';

const lib = fileURLToPath(new URL('../scripts/lib.sh', import.meta.url));

describe.skipIf(process.platform === 'win32')('stopping services by pidfile', { timeout: 30_000 }, () => {
  let dir: string;
  let pidfile: string;
  let child: ChildProcess | undefined;
  beforeEach(() => {
    dir = fs.mkdtempSync(path.join(os.tmpdir(), 'sw4rm-js-scripts-'));
    pidfile = path.join(dir, '.service.pid');
  });
  afterEach(() => {
    child?.kill('SIGKILL');
    fs.rmSync(dir, { recursive: true, force: true });
  });

  // The script's name is unique, so its pattern matches no other process.
  async function startService(source: string): Promise<{ name: string; signal: Promise<string | null> }> {
    const name = `service-${randomUUID()}.mjs`;
    fs.writeFileSync(path.join(dir, name), `${source}; setInterval(() => {}, 1000); console.log('ready');`);
    child = spawn(process.execPath, [path.join(dir, name)], { stdio: ['ignore', 'pipe', 'ignore'] });
    const signal = new Promise<string | null>((resolve) => { child!.once('exit', (_code, by) => resolve(by)); });
    await new Promise((resolve) => { child!.stdout!.once('data', resolve); });
    fs.writeFileSync(pidfile, `${child.pid}\n`);
    return { name, signal };
  }

  const stop = (pattern: string) => execFileSync('bash', [
    // In the environment, because `pkill -f` would find it in the arguments.
    '-ec', 'source "$1"; kill_from_pidfiles_then_patterns "$2" -- "$PATTERN"', 'bash', lib, pidfile,
  ], { env: { ...process.env, PATTERN: pattern } });

  it('leaves an unrelated process that now has the PID alone', async () => {
    const unrelated = await startService('');
    stop(`service-${randomUUID()}`);
    child!.kill('SIGKILL');
    expect(await unrelated.signal).toBe('SIGKILL'); // Ours, not an earlier SIGTERM.
    expect(fs.existsSync(pidfile)).toBe(false);
  });

  it('stops the service, by force if it ignores the request', async () => {
    const polite = await startService('');
    stop(polite.name);
    expect(await polite.signal).toBe('SIGTERM');
    const stubborn = await startService("process.on('SIGTERM', () => {})");
    stop(stubborn.name);
    expect(await stubborn.signal).toBe('SIGKILL');
  });
});
