import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import * as grpc from '@grpc/grpc-js';
import * as protoLoader from '@grpc/proto-loader';
import { afterAll, afterEach, beforeAll, describe, expect, it, vi } from 'vitest';
import { defaultEndpoints, defaultSW4RMConfig, loadConfig } from '../src/agentConfig.js';
import { RegistryClient } from '../src/clients/registry.js';

const protos = fileURLToPath(new URL('../../../protos', import.meta.url));

describe('service addresses', () => {
  let server: grpc.Server;
  let port: number;
  beforeAll(async () => {
    const definition = protoLoader.loadSync(path.join(protos, 'registry.proto'), {
      includeDirs: [protos], keepCase: true,
    });
    server = new grpc.Server();
    server.addService(definition['sw4rm.registry.RegistryService'] as grpc.ServiceDefinition, {
      Heartbeat: (_call: any, done: any) => done(null, { ok: true }),
    });
    port = await new Promise<number>((resolve, reject) => {
      server.bindAsync('127.0.0.1:0', grpc.ServerCredentials.createInsecure(), (error, bound) =>
        error ? reject(error) : resolve(bound));
    });
  });
  afterAll(() => server?.forceShutdown());
  afterEach(() => vi.unstubAllEnvs());

  const reach = (address: string) =>
    new RegistryClient({ address, deadlineMs: 3000, retry: { maxAttempts: 1, initialBackoffMs: 1, maxBackoffMs: 1, multiplier: 1 } })
      .heartbeat('agent', 'RUNNING');

  it.each(['', 'http://', 'HTTP://'])('connects with the prefix "%s"', async (prefix) => {
    expect(await reach(`${prefix}127.0.0.1:${port}`)).toBe(true);
    expect(await reach(`${prefix}127.0.0.1:${port}${prefix && '/'}`)).toBe(true);
  });

  it('connects with an address from the environment or a file', async () => {
    const address = `http://127.0.0.1:${port}`;
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'sw4rm-js-config-'));
    try {
      const file = path.join(dir, 'config.json');
      fs.writeFileSync(file, JSON.stringify({ registryAddr: address }));
      vi.stubEnv('SW4RM_REGISTRY_ADDR', '');
      const fromFile = loadConfig(file).registryAddr;
      vi.stubEnv('SW4RM_REGISTRY_ADDR', address);
      for (const configured of [
        fromFile, defaultEndpoints().registry, defaultSW4RMConfig().registryAddr, loadConfig().registryAddr,
      ]) {
        expect(configured).toBe(`127.0.0.1:${port}`);
        expect(await reach(configured)).toBe(true);
      }
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  });

  it('has defaults that gRPC can use', () => {
    for (const name of Object.keys(process.env)) {
      if (/^SW4RM_\w+_ADDR$/.test(name)) vi.stubEnv(name, '');
    }
    for (const address of Object.values(defaultEndpoints())) expect(address).toMatch(/^localhost:\d+$/);
  });

  it.each(['', 'localhost', ':50051', 'localhost:0', 'localhost:99999', 'localhost:port', 'a b:1', '::1:50051'])(
    'refuses the address %j and says what it expects', (address) => {
      expect(() => new RegistryClient({ address })).toThrow(/expected host:port/);
    });

  it.each(['[::1]:50051', 'dns:///example.test:443', 'unix:/run/sw4rm.sock'])('accepts %s', (address) => {
    expect(() => new RegistryClient({ address })).not.toThrow();
  });

  it.each(['https://', 'HTTPS://'])('refuses %s instead of connecting without TLS', (prefix) => {
    const address = `${prefix}127.0.0.1:${port}`;
    vi.stubEnv('SW4RM_REGISTRY_ADDR', address);
    expect(defaultEndpoints().registry).toBe(address);
    expect(() => new RegistryClient({ address })).toThrow(/TLS/);
  });
});
