import { spawn } from 'node:child_process';
import { once } from 'node:events';
import { createServer, type AddressInfo } from 'node:net';
import { fileURLToPath } from 'node:url';
import { describe, expect, it } from 'vitest';

const at = (path: string) => fileURLToPath(new URL(path, import.meta.url));

async function freePort(): Promise<number> {
  const server = createServer().listen(0, '127.0.0.1');
  await once(server, 'listening');
  const { port } = server.address() as AddressInfo;
  server.close();
  return port;
}

describe.skipIf(process.platform === 'win32')('reference services', () => {
  it.each([
    ['router', 'SIGTERM'], ['router', 'SIGINT'], ['registry', 'SIGTERM'], ['registry', 'SIGINT'],
  ] as const)('the %s shuts down in order on %s', async (name, signal) => {
    const child = spawn(process.execPath, ['--import', 'tsx', at(`../reference-services/src/${name}-service-proper.ts`)], {
      cwd: at('..'),
      env: { ...process.env, [`${name.toUpperCase()}_PORT`]: String(await freePort()) },
      stdio: ['ignore', 'pipe', 'inherit'],
    });
    try {
      let output = '';
      const exited = once(child, 'exit');
      await new Promise<void>((resolve, reject) => {
        child.stdout.on('data', (chunk) => {
          output += chunk;
          if (output.includes('service started')) resolve();
        });
        child.once('exit', () => reject(new Error(`exited early: ${output}`)));
      });
      child.kill(signal);
      expect(await exited).toEqual([0, null]);
      expect(output).toContain('Final state');
    } finally {
      child.kill('SIGKILL');
    }
  }, 30_000);
});
