import { spawn, spawnSync, type ChildProcess } from 'node:child_process';
import { once } from 'node:events';
import fs from 'node:fs';
import { connect, createServer, type AddressInfo } from 'node:net';
import os from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { afterEach, beforeEach, describe, expect, it } from 'vitest';

const libPath = fileURLToPath(new URL('../scripts/lib.sh', import.meta.url));

const scripts = fileURLToPath(new URL('../reference-services', import.meta.url));

describe.skipIf(process.platform === 'win32')('stopping services by pidfile', { timeout: 60_000 }, () => {
  let dir: string;
  let pidfile: string;
  const children: ChildProcess[] = [];
  beforeEach(() => {
    dir = fs.mkdtempSync(path.join(os.tmpdir(), 'sw4rm-js-scripts-'));
    pidfile = path.join(dir, '.service.pid');
  });
  afterEach(() => {
    for (const child of children.splice(0)) child.kill('SIGKILL');
    fs.rmSync(dir, { recursive: true, force: true });
  });

  async function startService(source = ''): Promise<{ child: ChildProcess; signal: Promise<string | null> }> {
    const child = spawn(process.execPath, ['-e', `${source}; setInterval(() => {}, 1000); console.log('ready');`],
      { stdio: ['ignore', 'pipe', 'ignore'] });
    children.push(child);
    const signal = new Promise<string | null>((resolve) => { child.once('exit', (_code, by) => resolve(by)); });
    await new Promise((resolve) => { child.stdout!.once('data', resolve); });
    return { child, signal };
  }

  /** Run a command of scripts/lib.sh. Returns its exit status. */
  const lib = (...command: string[]) => spawnSync(
    'bash', ['-c', 'source "$1"; shift; "$@"', 'bash', libPath, ...command], { encoding: 'utf8' }).status;
  const record = (child: ChildProcess) => expect(lib('write_pidfile', String(child.pid), pidfile)).toBe(0);

  it('stops the recorded service only, by force if it ignores the request', async () => {
    const [service, twin] = [await startService(), await startService()];
    record(service.child);
    expect(lib('stop_from_pidfile', pidfile)).toBe(0);
    expect(await service.signal).toBe('SIGTERM');
    expect(twin.child.exitCode ?? twin.child.signalCode).toBeNull(); // The same command line.
    const stubborn = await startService("process.on('SIGTERM', () => {})");
    record(stubborn.child);
    expect(lib('stop_from_pidfile', pidfile)).toBe(0);
    expect(await stubborn.signal).toBe('SIGKILL');
  });

  it('leaves an unrelated process that now has the PID alone', async () => {
    const { child } = await startService();
    for (const content of [`${child.pid}\nThu Jan  1 00:00:00 1970\n`, `${child.pid}\n`]) {
      fs.writeFileSync(pidfile, content);
      expect(lib('stop_from_pidfile', pidfile)).toBe(1);
      expect(fs.existsSync(pidfile)).toBe(false);
    }
    expect(child.exitCode ?? child.signalCode).toBeNull();
  });
});

async function freePorts(count: number): Promise<number[]> {
  const servers = Array.from({ length: count }, () => createServer().listen(0, '127.0.0.1'));
  await Promise.all(servers.map((server) => once(server, 'listening')));
  const ports = servers.map((server) => (server.address() as AddressInfo).port);
  for (const server of servers) server.close();
  return ports;
}

// Without its packages the start script would download them.
describe.skipIf(process.platform === 'win32' || !fs.existsSync(path.join(scripts, 'node_modules')))(
  'the start and stop scripts', { timeout: 120_000 }, () => {
    const script = (name: string, env: Record<string, string>) => {
      const child = spawn('bash', [path.join(scripts, name), '--local', '--no-wait'], {
        env: { ...process.env, ...env }, stdio: ['ignore', 'pipe', 'pipe'], detached: true });
      let output = '';
      child.stdout.on('data', (chunk) => { output += chunk; });
      child.stderr.on('data', (chunk) => { output += chunk; });
      // `exit`, because the services keep the output open.
      return once(child, 'exit').then(([code]) => ({ code: code as number, output }));
    };
    const listens = (port: number) => new Promise<boolean>((resolve) => {
      const socket = connect(port, '127.0.0.1');
      socket.once('connect', () => { socket.destroy(); resolve(true); });
      socket.once('error', () => resolve(false));
    });

    it('start two stacks and stop one of them', async () => {
      const ports = await freePorts(6);
      const stacks = [ports.slice(0, 3), ports.slice(3)].map(([registry, router, scheduler]) => ({
        REGISTRY_PORT: String(registry), ROUTER_PORT: String(router), SCHEDULER_PORT: String(scheduler) }));
      try {
        for (const stack of stacks) {
          expect(await script('start_services.sh', stack)).toMatchObject({ code: 0 });
        }
        expect(await script('stop_services.sh', stacks[0])).toMatchObject({
          code: 0, output: expect.stringContaining('Stopped 3 services') });
        expect(await Promise.all(ports.map(listens))).toEqual([false, false, false, true, true, true]);
      } finally {
        for (const stack of stacks) await script('stop_services.sh', stack);
      }
      expect(await Promise.all(ports.map(listens))).toEqual(ports.map(() => false));
    });

    it('fail when two services have the same port', async () => {
      const [registry, scheduler] = await freePorts(2);
      const result = await script('start_services.sh', {
        REGISTRY_PORT: String(registry), ROUTER_PORT: String(registry), SCHEDULER_PORT: String(scheduler) });
      expect(result.code).toBe(1);
      expect(await listens(registry)).toBe(false);
    });

    it.skipIf(!Object.values(os.networkInterfaces()).flat().some((each) => each?.address === '::1'))(
      'accept an IPv6 address in brackets', async () => {
        const [registry, router, scheduler] = await freePorts(3);
        const stack = {
          REFERENCE_BIND_HOST: '[::1]', REGISTRY_PORT: String(registry), ROUTER_PORT: String(router),
          SCHEDULER_PORT: String(scheduler), REGISTRY_HOST: '[::1]', ROUTER_HOST: '[::1]' };
        try {
          expect(await script('start_services.sh', stack)).toMatchObject({ code: 0 });
        } finally {
          await script('stop_services.sh', stack);
        }
      });

    it('fail when a service cannot start, and leave nothing running', async () => {
      const [registry] = await freePorts(1);
      const result = await script('start_services.sh', {
        REGISTRY_PORT: String(registry), ROUTER_PORT: '70000', SCHEDULER_PORT: '70001' });
      expect(result).toMatchObject({ code: 1, output: expect.stringContaining('ROUTER_PORT') });
      expect(await listens(registry)).toBe(false);
    });
  });
