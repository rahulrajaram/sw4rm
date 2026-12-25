// The example and demo agents against services that fail on request.
import { spawn } from 'node:child_process';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import * as grpc from '@grpc/grpc-js';
import * as protoLoader from '@grpc/proto-loader';
import { afterEach, describe, expect, it, vi } from 'vitest';

const root = fileURLToPath(new URL('..', import.meta.url));
const protos = path.join(root, '../../protos');
const definitions = protoLoader.loadSync(['router.proto', 'registry.proto'], {
  keepCase: true, longs: String, enums: String, defaults: true, oneofs: true, includeDirs: [protos] });

const cleanups: (() => void)[] = [];
afterEach(() => { for (const clean of cleanups.splice(0).reverse()) clean(); });

/** A router that takes a message only if `takes` says so, and a registry. */
async function services(takes: () => boolean) {
  const sent: any[] = [];
  const acknowledged: string[] = [];
  let stream: grpc.ServerWritableStream<any, any> | undefined;
  const answer = (reply: object) => (_call: unknown, done: grpc.sendUnaryData<any>) => done(null, reply);
  const server = new grpc.Server();
  server.addService(definitions['sw4rm.registry.RegistryService'] as grpc.ServiceDefinition, {
    RegisterAgent: answer({ accepted: true }), Heartbeat: answer({ ok: true }), DeregisterAgent: answer({ ok: true }) });
  server.addService(definitions['sw4rm.router.RouterService'] as grpc.ServiceDefinition, {
    StreamIncoming: (call: grpc.ServerWritableStream<any, any>) => { stream = call; },
    SendMessage: ({ request }: any, done: grpc.sendUnaryData<any>) => {
      sent.push(request.msg);
      if (takes()) done(null, { accepted: true });
      else done({ code: grpc.status.UNAVAILABLE, details: 'restarting' });
    },
    AckDelivery: ({ request }: any, done: grpc.sendUnaryData<any>) => {
      acknowledged.push(request.seq);
      done(null, { recorded: true });
    },
  });
  const port = await new Promise<number>((resolve, reject) => {
    server.bindAsync('127.0.0.1:0', grpc.ServerCredentials.createInsecure(), (error, bound) =>
      (error ? reject(error) : resolve(bound)));
  });
  cleanups.push(() => server.forceShutdown());
  const deliver = async (seq: number, msg: object) => {
    await vi.waitFor(() => expect(stream).toBeDefined(), { timeout: 40_000 });
    stream!.write({ seq, msg: { message_id: `m${seq}`, producer_id: 'p', ...msg } });
  };
  return { port: String(port), sent, acknowledged, deliver };
}

function start(cwd: string, args: string[], env: Record<string, string> = {}) {
  const child = spawn(process.execPath, ['--import', 'tsx', ...args], {
    cwd, env: { ...process.env, ...env }, stdio: 'ignore' });
  cleanups.push(() => child.kill('SIGKILL'));
  return child;
}

function temporary(): string {
  // Inside the package, so that its dependencies are found.
  const directory = fs.mkdtempSync(path.join(root, 'node_modules', '.agents-'));
  cleanups.push(() => fs.rmSync(directory, { recursive: true, force: true }));
  return directory;
}

const local = (port: string) => ({
  ROUTER_HOST: '127.0.0.1', REGISTRY_HOST: '127.0.0.1', ROUTER_PORT: port, REGISTRY_PORT: port });

describe('agents', { timeout: 60_000 }, () => {
  it.each(['reference-services/agents/ack_agent.ts', 'examples/advancedAgent.ts'])(
    '%s acknowledges a delivery only once its answer is sent', async (source) => {
      let working = false;
      const { port, sent, acknowledged, deliver } = await services(() => working);
      const address = `127.0.0.1:${port}`;
      start(root, [source, ...(source.startsWith('examples')
        ? ['--router', address, '--registry', address, '--data-dir', temporary()] : [])], local(port));
      const data = { message_type: 'DATA', content_type: 'text/plain', payload: Buffer.from('x') };
      await deliver(1, data);
      await vi.waitFor(() => expect(sent).toHaveLength(1), { timeout: 40_000 });
      working = true;
      await deliver(2, data);
      await vi.waitFor(() => expect(acknowledged).toContain('2'), { timeout: 40_000 });
      expect(acknowledged).toEqual(['2']);
    });

  it.each(['frontend', 'backend'])('the %s agent reports files that it cannot write', async (name) => {
    // A copy, because the agent writes next to its source.
    const directory = temporary();
    const copy = path.join(directory, 'sdks/js_sdk');
    for (const part of ['src', 'reference-services/agents', 'package.json']) {
      fs.cpSync(path.join(root, part), path.join(copy, part), { recursive: true });
    }
    fs.cpSync(protos, path.join(directory, 'protos'), { recursive: true });
    fs.rmSync(path.join(copy, 'reference-services/agents/generated_app'), { recursive: true, force: true });
    fs.mkdirSync(path.join(copy, 'reference-services/agents/generated_app', name, 'server.py'), { recursive: true });
    const { port, sent, deliver } = await services(() => true);
    start(copy, [`reference-services/agents/${name}_agent.ts`], {
      ...local(port), SW4RM_DEMO_ALLOW_LLM: '1', CLAUDE_CLI: '/bin/true' });
    await deliver(1, {
      message_type: 'CONTROL', content_type: 'application/vnd.sw4rm.scheduler.command+json;v=1',
      payload: Buffer.from(JSON.stringify({ to: name, stage: 'generate', params: { prompt: 'x' } })) });
    await vi.waitFor(() => expect(sent).toHaveLength(1), { timeout: 20_000 });
    expect(JSON.parse(sent[0].payload.toString())).toMatchObject({
      stage: 'generate', status: 'error', info: { error: expect.stringContaining('server.py') } });
  });
});
