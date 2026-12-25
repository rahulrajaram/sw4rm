// The reference services as separate processes, on ports the system picks.
import { spawn, type ChildProcess } from 'node:child_process';
import { once } from 'node:events';
import fs from 'node:fs';
import { createServer, type AddressInfo } from 'node:net';
import os from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import * as grpc from '@grpc/grpc-js';
import * as protoLoader from '@grpc/proto-loader';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { RegistryClient, RouterClient, SchedulerClient, type StreamItem } from '../src/index.js';
import { AckStage, MessageType, buildAckEnvelope, buildEnvelope } from '../src/index.js';
import { ErrorCode } from '../src/internal/errorMapping.js';
import { readAck } from '../src/internal/readAck.js';
import { sendMessageWithAck } from '../src/runtime/ackHelpers.js';
import { hasPython, python } from './pythonSupport.js';
import { ACKLifecycleManager } from '../src/internal/runtime/ackLifecycle.js';

const at = (relative: string) => fileURLToPath(new URL(relative, import.meta.url));

interface Service { child: ChildProcess; output: () => string; address: string }

const children: ChildProcess[] = [];
const cleanups: (() => void)[] = [];
afterEach(async () => {
  // A service that still runs could write to a directory while it is removed.
  await Promise.all(children.splice(0).map(async (child) => {
    if (child.exitCode !== null || child.signalCode !== null) return;
    const exited = once(child, 'exit');
    child.kill('SIGKILL');
    await exited;
  }));
  for (const clean of cleanups.splice(0)) clean();
});

function run(program: string, args: string[], env: Record<string, string>, cwd = at('..')) {
  const child = spawn(program, args, { cwd, env: { ...process.env, ...env }, stdio: ['ignore', 'pipe', 'pipe'] });
  children.push(child);
  let output = '';
  child.stdout.on('data', (chunk) => { output += chunk; });
  child.stderr.on('data', (chunk) => { output += chunk; });
  return { child, output: () => output };
}

const runSource = (source: string, env: Record<string, string>) =>
  run(process.execPath, ['--import', 'tsx', at(`../reference-services/src/${source}.ts`)], env);

/** Wait until a service listens. Returns the address, which only the JavaScript services print. */
const started = ({ output }: Pick<Service, 'output'>) => vi.waitFor(() => {
  const found = /service started(?: on (\S+?))?["\s]/.exec(output());
  if (!found) throw new Error(`not started: ${output()}`);
  return found[1];
}, { timeout: 40_000, interval: 50 });

async function start(source: string, setting: string, env: Record<string, string> = {}): Promise<Service> {
  const service = runSource(source, { [setting]: '0', ...env });
  return { ...service, address: await started(service) };
}

const router = (env: Record<string, string> = {}) => start('router-service-proper', 'ROUTER_PORT', env);

/** The Python reference router, which must behave the same to its clients. */
async function pythonRouter(env: Record<string, string> = {}): Promise<Service> {
  const hive = at('../../py_sdk/reference-services/hive');
  const state = fs.mkdtempSync(path.join(os.tmpdir(), 'sw4rm-js-py-router-'));
  cleanups.push(() => fs.rmSync(state, { recursive: true, force: true }));
  const holder = createServer().listen(0, '127.0.0.1');
  await once(holder, 'listening');
  const { port } = holder.address() as AddressInfo;
  await new Promise((resolve) => { holder.close(resolve); });
  const service = run(python, [path.join(hive, 'router_service.py')], {
    ...env, ROUTER_PORT: String(port), REFERENCE_SERVICE_DB_DIR: state, PYTHONUNBUFFERED: '1',
    PYTHONPATH: [at('../../py_sdk'), hive, process.env.PYTHONPATH].filter(Boolean).join(path.delimiter),
  }, state);
  await started(service);
  return { ...service, address: `127.0.0.1:${port}` };
}

/** Subscribe an agent. Resolves when the router knows it. */
async function subscribe(address: string, agentId: string) {
  const client = new RouterClient({ address });
  const stream = client.streamIncoming(agentId);
  const items: StreamItem[] = [];
  const errors: Error[] = [];
  stream.on('data', (item) => items.push(item));
  stream.on('error', (error) => errors.push(error));
  cleanups.push(() => stream.cancel());
  await once(stream, 'metadata');
  return { client, stream, items, errors, received: (count: number) => vi.waitFor(
    () => expect(items.length).toBeGreaterThanOrEqual(count), { timeout: 30_000, interval: 20 }) };
}

/** End agents' streams and wait until the router knows it. */
async function leave(output: () => string, ...streams: grpc.ClientReadableStream<unknown>[]): Promise<void> {
  const ended = () => output().split('Stream ended').length;
  const before = ended();
  for (const stream of streams) stream.cancel();
  await vi.waitFor(() => expect(ended()).toBe(before + streams.length), { timeout: 30_000, interval: 20 });
}

const message = (producer_id: string, fields: Partial<Parameters<typeof buildEnvelope>[0]> = {}) => buildEnvelope({
  producer_id, message_type: MessageType.DATA, content_type: 'text/plain', payload: Buffer.from('x'), ...fields,
});
const ackFor = (id: string, producer_id: string, ack_stage = AckStage.RECEIVED) =>
  buildAckEnvelope({ producer_id, ack: { ack_for_message_id: id, ack_stage } });

describe('the JavaScript reference router', { timeout: 60_000 }, () => routerRules(router));

it('can still call the router after a message that is far too large', { timeout: 60_000 }, async () => {
  const { address } = await router();
  const client = new RouterClient({ address });
  await client.ackDelivery('a', 1); // Connects.
  await expect(client.sendMessage(message('a', { payload: Buffer.alloc(20 * 1024 * 1024) })))
    .rejects.toThrow('4194304');
  await expect(client.ackDelivery('a', 1)).resolves.toEqual({ recorded: false });
  await expect(new RouterClient({ address }).ackDelivery('a', 1)).resolves.toEqual({ recorded: false });
});

it('reports large messages sent at once as delivered', { timeout: 60_000 }, async () => {
  const { address } = await router();
  const receiver = await subscribe(address, 'receiver');
  const sender = new RouterClient({ address });
  const sent = Array.from({ length: 8 }, () => message('sender', { payload: Buffer.alloc(3 * 1024 * 1024) }));
  const results = await Promise.allSettled(sent.map((each) => sender.sendMessage(each)));
  expect(results.map((result) => result.status === 'fulfilled' ? result.value.accepted : result.reason.message))
    .toEqual(sent.map(() => true));
  await receiver.received(sent.length);
});

describe.skipIf(!hasPython)('the Python reference router', { timeout: 60_000 }, () => routerRules(pythonRouter));

function routerRules(router: (env?: Record<string, string>) => Promise<Service>): void {
  it('gives messages to every other agent, and an ACK only to the producer', async () => {
    const { address } = await router();
    const [a, b, c] = await Promise.all(['a', 'b', 'c'].map((id) => subscribe(address, id)));
    const sent = message('a');
    expect(await a.client.sendMessage(sent)).toEqual({ accepted: true, reason: 'Message queued for 2 recipients' });
    await Promise.all([b.received(1), c.received(1)]);

    const ack = ackFor(sent.message_id, 'b');
    expect(await b.client.sendMessage(ack)).toEqual({ accepted: true, reason: 'Message queued for 1 recipients' });
    await a.received(1);
    expect(readAck(a.items[0].msg)).toMatchObject({ ack_for_message_id: sent.message_id, ack_stage: AckStage.RECEIVED });
    // A message sent afterwards shows that nothing else was on its way to c.
    await a.client.sendMessage(message('a'));
    await c.received(2);
    expect(c.items.map(({ msg }) => msg.message_type)).toEqual(['DATA', 'DATA']);

    await expect(a.client.sendMessage(ackFor(ack.message_id, 'a'))).resolves.toMatchObject({
      accepted: false, reason: expect.stringContaining('is itself an ACK') });
    await expect(b.client.sendMessage(ackFor('never-sent', 'b'))).resolves.toMatchObject({
      accepted: false, reason: expect.stringContaining('unknown message') });
  });

  it('refuses a message that is too large to deliver, and delivers later ones', async () => {
    const { address } = await router();
    const sender = new RouterClient({ address });
    const receiver = await subscribe(address, 'receiver');
    const limit = 4 * 1024 * 1024;
    const protos = at('../../../protos');
    const { StreamIncoming } = protoLoader.loadSync(path.join(protos, 'router.proto'), {
      keepCase: true, includeDirs: [protos],
    })['sw4rm.router.RouterService'] as protoLoader.ServiceDefinition;
    /** A message whose item has this size when the sequence number is the largest. */
    const ofItemSize = (size: number) => {
      // Without empty fields, which only some routers count.
      const sent = Object.fromEntries(Object.entries(message('sender', { payload: Buffer.alloc(limit) }))
        .filter(([, value]) => value)) as unknown as ReturnType<typeof message>;
      const rest = StreamIncoming.responseSerialize({ msg: sent, seq: '9223372036854775807' }).length - limit;
      sent.payload = Buffer.alloc(size - rest);
      return sent;
    };

    // The request itself, 10 bytes smaller, fits; only the item for the receiver would be too
    // large. At a whole second, `nanos` is empty, so 1 byte more would not always be enough.
    expect(await sender.sendMessage(ofItemSize(limit + 8))).toEqual({
      accepted: false, reason: `OVERSIZE_PAYLOAD: the message is over ${limit} bytes` });
    // The JavaScript router also sends empty fields, which take a few bytes.
    const largest = ofItemSize(limit - 100);
    const later = message('sender');
    expect(await sender.sendMessage(largest)).toMatchObject({ accepted: true });
    expect(await sender.sendMessage(later)).toMatchObject({ accepted: true });
    await receiver.received(2);
    expect(receiver.items.map(({ msg }) => msg.message_id)).toEqual([largest.message_id, later.message_id]);
    expect(receiver.errors).toEqual([]);
  });

  it('lets a sender see that a message was refused', async () => {
    const { address } = await router();
    const sender = await subscribe(address, 'sender');
    const receiver = await subscribe(address, 'receiver');
    const acks: Promise<unknown>[] = [];
    receiver.stream.on('data', ({ msg }: StreamItem) => {
      acks.push(receiver.client.sendMessage(ackFor(msg.message_id, 'receiver', AckStage.REJECTED)));
    });
    const state = await sendMessageWithAck(
      sender.client, sender.stream, message('sender'), new ACKLifecycleManager(), undefined, { receivedTimeoutMs: 30_000 });
    expect(state.stage).toBe(AckStage.REJECTED);
    await Promise.all(acks); // The router stops when the test ends.
  });

  it('delivers again what was not acknowledged, and nothing that was', async () => {
    const { address, output } = await router({ SW4RM_DELIVERY_LEASE_SECONDS: '1' });
    const a = await subscribe(address, 'a');
    const b = await subscribe(address, 'b');
    await a.client.sendMessage(message('a'));
    await b.received(2); // The second time after the lease.
    expect(b.items[1]).toEqual(b.items[0]);
    expect(b.items[0].seq).toMatch(/^[1-9]\d*$/);
    expect(await a.client.ackStreamItem('a', b.items[0])).toEqual({ recorded: false });
    expect(await b.client.ackStreamItem('b', b.items[0])).toEqual({ recorded: true });
    expect(await b.client.ackStreamItem('b', b.items[0])).toEqual({ recorded: false });

    // While b is away its messages wait for it.
    await leave(output, b.stream);
    const later = message('a');
    expect((await a.client.sendMessage(later)).accepted).toBe(true);
    const back = await subscribe(address, 'b');
    await back.received(1);
    expect(back.items[0].msg.message_id).toBe(later.message_id);
  });

  it('keeps an agent subscribed when its older stream ends', async () => {
    const { address, output } = await router();
    const a = await subscribe(address, 'a');
    const old = await subscribe(address, 'b');
    const current = await subscribe(address, 'b');
    await leave(output, old.stream);
    await a.client.sendMessage(message('a'));
    await current.received(1);
  });

  it('keeps a delivery whose acknowledgement has an unknown outcome', async () => {
    const { address } = await router();
    const a = await subscribe(address, 'a');
    const b = await subscribe(address, 'b');
    await a.client.sendMessage(message('a'));
    await b.received(1);
    const { seq } = b.items[0];
    const definitions = protoLoader.loadSync('router.proto', {
      includeDirs: [at('../../../protos')], keepCase: true, defaults: true });
    const Raw = grpc.makeClientConstructor(
      definitions['sw4rm.router.RouterService'] as grpc.ServiceDefinition, 'Router');
    const raw = new Raw(address, grpc.credentials.createInsecure());
    cleanups.push(() => raw.close());
    // The SDK's own client cannot send this outcome.
    const reply = await new Promise((resolve, reject) => {
      raw.AckDelivery({ agent_id: 'b', seq, outcome: 7 },
        (error: Error | null, answer: unknown) => (error ? reject(error) : resolve(answer)));
    });
    expect(reply).toEqual({ recorded: false });
    expect(await b.client.ackDelivery('b', seq)).toEqual({ recorded: true });
  });

  it('says how many recipients it skipped, and refuses when all queues are full', async () => {
    const { address, output } = await router({ REFERENCE_ROUTER_MAX_QUEUE_SIZE: '1' });
    const a = await subscribe(address, 'a');
    await expect(a.client.sendMessage(message('a'))).resolves.toMatchObject({
      accepted: false, reason: expect.stringContaining('NO_ROUTE') });
    const b = await subscribe(address, 'b');
    const c = await subscribe(address, 'c');
    await leave(output, b.stream, c.stream);
    expect((await a.client.sendMessage(message('a'))).accepted).toBe(true);
    expect(await a.client.sendMessage(message('a'))).toEqual({
      accepted: false, reason: 'BUFFER_FULL: the queues of all 2 recipients are full' });
    await subscribe(address, 'd');
    expect(await a.client.sendMessage(message('a'))).toEqual({
      accepted: true, reason: 'Message queued for 1 recipients; skipped 2 recipients with full queues' });
  });

  it('drops an expired message and tells the producer', async () => {
    const { address, output } = await router();
    const a = await subscribe(address, 'a');
    const b = await subscribe(address, 'b');
    const c = await subscribe(address, 'c');
    await leave(output, b.stream, c.stream);
    const sent = message('a', { ttl_ms: 1 });
    await a.client.sendMessage(sent);
    await a.received(1);
    expect(a.items[0].msg.correlation_id).toBe(sent.correlation_id);
    expect(readAck(a.items[0].msg)).toEqual({
      ack_for_message_id: sent.message_id, ack_stage: AckStage.FAILED,
      error_code: ErrorCode.TTL_EXPIRED, note: 'ttl_expired' });
    // Both copies are gone, and one notice is enough.
    const later = message('d');
    await a.client.sendMessage(later);
    await a.received(2);
    expect(a.items[1].msg.message_id).toBe(later.message_id);
  });

}

describe('the JavaScript reference router', { timeout: 60_000 }, () => {
  it('does not repeat what the current stream has when an older one ends', async () => {
    const { address, output } = await router();
    const a = await subscribe(address, 'a');
    const older = await subscribe(address, 'c');
    const newer = await subscribe(address, 'c');
    await a.client.sendMessage(message('a'));
    await newer.received(1);
    await leave(output, older.stream);
    const later = message('a');
    await a.client.sendMessage(later);
    await newer.received(2);
    expect(newer.items[1].msg.message_id).toBe(later.message_id);
  });

  it('stops delivering to an agent that acknowledges nothing', async () => {
    const { address } = await router({ REFERENCE_ROUTER_MAX_QUEUE_SIZE: '1' });
    const a = await subscribe(address, 'a');
    const b = await subscribe(address, 'b');
    for (let i = 0; i < 1000; i += 1) await a.client.sendMessage(message('a'));
    await b.received(1000);
    const last = message('a');
    expect(await a.client.sendMessage(last)).toMatchObject({ accepted: true });
    expect(await a.client.sendMessage(message('a'))).toMatchObject({
      accepted: false, reason: expect.stringContaining('BUFFER_FULL') });
    expect(b.items).toHaveLength(1000);
    await b.client.ackStreamItem('b', b.items[0]);
    await b.received(1001);
    expect(b.items[1000].msg.message_id).toBe(last.message_id);
  });

  it('refuses a message without a producer, and keeps request text on one log line', async () => {
    const { address, output } = await router();
    const a = await subscribe(address, 'a');
    expect(await a.client.sendMessage({ ...message('a'), producer_id: '' })).toEqual({
      accepted: false, reason: 'VALIDATION_ERROR: producer_id is empty' });
    await a.client.sendMessage({ ...message('a'), message_id: 'm\nforged line' });
    await vi.waitFor(() => expect(output()).toContain('m\\nforged line'), { timeout: 30_000 });
    expect(output()).not.toMatch(/^forged line/m);
  });
});

describe('the other reference services', { timeout: 60_000 }, () => {
  it('registers, refuses unusable priorities and answers health checks', async () => {
    const registry = await start('registry-service-proper', 'REGISTRY_PORT');
    const { address } = await router();
    const [, routerPort] = address.split(':');
    const [, registryPort] = registry.address.split(':');
    const scheduler = await start('scheduler-service', 'SCHEDULER_PORT', {
      ROUTER_HOST: '127.0.0.1', ROUTER_PORT: routerPort, REGISTRY_HOST: '127.0.0.1', REGISTRY_PORT: registryPort,
    });
    const agents = new RegistryClient({ address: registry.address });
    expect(await agents.heartbeat('scheduler', 'RUNNING')).toBe(true);
    expect(await agents.heartbeat('nobody', 'RUNNING')).toBe(false);

    const definitions = protoLoader.loadSync('scheduler.proto', {
      includeDirs: [at('../../../protos')], keepCase: true, defaults: true });
    const Raw = grpc.makeClientConstructor(
      definitions['sw4rm.scheduler.SchedulerService'] as grpc.ServiceDefinition, 'Scheduler');
    const raw = new Raw(scheduler.address, grpc.credentials.createInsecure());
    cleanups.push(() => raw.close());
    // The SDK's own client would refuse this priority itself.
    const refused = await new Promise((resolve, reject) => {
      raw.SubmitTask({ agent_id: 'a', task_id: 't', priority: 99 },
        (error: Error | null, reply: unknown) => (error ? reject(error) : resolve(reply)));
    });
    expect(refused).toMatchObject({ accepted: false, reason: expect.stringContaining('-19') });
    const tasks = new SchedulerClient({ address: scheduler.address });
    expect(await tasks.submitTask({ agent_id: 'a', task_id: 't', priority: -19 })).toMatchObject({ accepted: true });

    for (const [target, service] of [
      [registry.address, 'sw4rm.registry.RegistryService'], [address, 'sw4rm.router.RouterService'],
      [scheduler.address, 'sw4rm.scheduler.SchedulerService'],
    ]) {
      expect(await health(target, service)).toBe(1); // SERVING
      await expect(health(target, 'unknown')).rejects.toMatchObject({ code: grpc.status.NOT_FOUND });
    }
  });

  it.each(['router', 'registry'])('the %s listens for this machine only, and says when it cannot', async (name) => {
    const setting = `${name.toUpperCase()}_PORT`;
    const first = await start(`${name}-service-proper`, setting);
    expect(first.address).toMatch(/^127\.0\.0\.1:/);
    const second = runSource(`${name}-service-proper`, { [setting]: first.address.split(':')[1] });
    const [code] = await once(second.child, 'close');
    expect(code).toBe(1);
    expect(second.output()).toContain(setting);
    const bad = runSource(`${name}-service-proper`, { [setting]: '70000' });
    expect((await once(bad.child, 'close'))[0]).toBe(1);
    expect(bad.output()).toContain(setting);
  });

  it.each([['router', 'SIGTERM'], ['router', 'SIGINT'], ['registry', 'SIGTERM'], ['registry', 'SIGINT']] as const)(
    'the %s shuts down in order on %s', async (name, signal) => {
      const service = await start(`${name}-service-proper`, `${name.toUpperCase()}_PORT`);
      const stream = name === 'router' ? await subscribe(service.address, 'a') : undefined;
      const ended = stream && once(stream.stream, 'end');
      service.child.kill(signal);
      expect(await once(service.child, 'close')).toEqual([0, null]);
      await ended;
      expect(stream?.errors ?? []).toEqual([]);
      expect(service.output()).toContain('Final state');
    });
});

/** Ask the standard health service, as grpc_health_probe does. */
function health(address: string, service: string): Promise<number> {
  const name = Buffer.from(service);
  const client = new grpc.Client(address, grpc.credentials.createInsecure());
  return new Promise<number>((resolve, reject) => {
    client.makeUnaryRequest('/grpc.health.v1.Health/Check',
      (request: Buffer) => request, (reply: Buffer) => reply[1], // Field 1, a varint.
      Buffer.concat([Buffer.from([0x0a, name.length]), name]),
      (error, status) => (error ? reject(error) : resolve(status!)));
  }).finally(() => client.close());
}
