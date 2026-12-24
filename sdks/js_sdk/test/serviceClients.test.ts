/**
 * Calls the shipped service clients against a real local gRPC server.
 *
 * The server decodes each request with the canonical protos, so a client that
 * names the wrong RPC, misspells a field or misreads a response fails here.
 */
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import * as grpc from '@grpc/grpc-js';
import * as protoLoader from '@grpc/proto-loader';
import { afterAll, beforeAll, beforeEach, describe, expect, it } from 'vitest';
import { ActivityClient } from '../src/clients/activity.js';
import { ConnectorClient } from '../src/clients/connector.js';
import { HITLClient } from '../src/clients/hitl.js';
import { LoggingClient } from '../src/clients/logging.js';
import { NegotiationClient } from '../src/clients/negotiation.js';
import { RegistryClient } from '../src/clients/registry.js';
import { SchedulerClient } from '../src/clients/scheduler.js';
import { ToolClient } from '../src/clients/tool.js';
import { WorktreeClient } from '../src/clients/worktree.js';
import { ErrorCode, Sw4rmError } from '../src/internal/errorMapping.js';

type Reply = Record<string, unknown> | { code: grpc.status; details: string };

const protos = fileURLToPath(new URL('../../../protos', import.meta.url));
const definitions = protoLoader.loadSync(
  fs.readdirSync(protos).filter((f) => f.endsWith('.proto')).map((f) => path.join(protos, f)),
  { keepCase: true, longs: String, enums: String, defaults: true, oneofs: true },
);
const services = [
  'activity.ActivityService', 'connector.ConnectorService', 'hitl.HitlService',
  'logging.LoggingService', 'negotiation.NegotiationService', 'registry.RegistryService',
  'scheduler.SchedulerService', 'tool.ToolService', 'worktree.WorktreeService',
];

let server: grpc.Server;
let address: string;
let received: Array<{ rpc: string; request: any }> = [];
let replies: Reply[] = [];

beforeAll(async () => {
  server = new grpc.Server();
  for (const name of services) {
    const definition = definitions[`sw4rm.${name}`] as grpc.ServiceDefinition;
    const handlers: grpc.UntypedServiceImplementation = {};
    for (const [method, { responseStream }] of Object.entries(definition)) {
      const rpc = `${name}/${method}`;
      handlers[method] = responseStream
        ? (call: grpc.ServerWritableStream<unknown, unknown>) => {
            received.push({ rpc, request: call.request });
            for (const reply of replies) call.write(reply);
            call.end();
          }
        : (call: grpc.ServerUnaryCall<unknown, unknown>, done: grpc.sendUnaryData<unknown>) => {
            received.push({ rpc, request: call.request });
            const reply = replies.shift() ?? {};
            if ('details' in reply) done(reply as grpc.ServiceError);
            else done(null, reply);
          };
    }
    server.addService(definition, handlers);
  }
  const port = await new Promise<number>((resolve, reject) => {
    server.bindAsync('127.0.0.1:0', grpc.ServerCredentials.createInsecure(), (error, bound) =>
      error ? reject(error) : resolve(bound));
  });
  address = `127.0.0.1:${port}`;
});
afterAll(() => server.forceShutdown());
beforeEach(() => {
  received = [];
  replies = [];
});

const options = () => ({
  address,
  deadlineMs: 3000,
  retry: { maxAttempts: 3, initialBackoffMs: 1, maxBackoffMs: 1, multiplier: 1 },
});
const bytes = (text: string) => Buffer.from(text);

const agent = {
  agent_id: 'a', name: 'n', description: 'd', capabilities: ['c1', 'c2'],
  communication_class: 'STANDARD', modalities_supported: ['text'], reasoning_connectors: ['r'],
};
const task = {
  agent_id: 'a', task_id: 't', priority: -19, params: bytes('{}'), content_type: 'json', scope: 's',
};
const activity = {
  task_id: 't', repo_id: 'r', worktree_id: 'w', branch: 'b', description: 'd', timestamp: 'now',
};
const call = {
  call_id: 'c', tool_name: 'grep', provider_id: 'p', content_type: 'json', args: bytes('{}'),
  policy: { network_policy: 'none', privilege_level: 'low', budget_cpu_ms: '5' }, stream: true,
};
const frame = { call_id: 'c', frame_no: '1', final: true, content_type: 'json', data: bytes('x') };
const approval = {
  reason_type: 'SECURITY_APPROVAL', context: bytes('{}'), proposed_actions: ['approve'], priority: 3,
};
const decision = { action: 'approve', decision_payload: bytes('y'), rationale: 'fine' };
const event = {
  ts: { seconds: '7', nanos: 8 }, correlation_id: 'c', agent_id: 'a', event_type: 'e',
  level: 'INFO', details_json: '{}',
};
const artifact = {
  negotiation_id: 'n', kind: 'contract', version: '1', content_type: 'text', content: bytes('z'),
  created_at: 'now',
};
const tool = { tool_name: 'grep', idempotent: true };
const message = { negotiation_id: 'n', from_agent: 'a', content_type: 'text', payload: bytes('p') };
const state = { repo_id: 'r', worktree_id: 'w', state: 'BOUND_HOME' };

const registry = () => new RegistryClient(options());
const scheduler = () => new SchedulerClient(options());
const worktree = () => new WorktreeClient(options());
const tools = () => new ToolClient(options());
const connector = () => new ConnectorClient(options());
const artifacts = () => new ActivityClient(options());
const negotiation = () => new NegotiationClient(options());

/** [RPC, call, expected request, server reply, expected result] */
const cases: Array<[string, () => Promise<unknown>, object, Reply, unknown]> = [
  ['registry.RegistryService/RegisterAgent', () => registry().registerAgent(agent),
    { agent }, { accepted: false, reason: 'duplicate' }, { accepted: false, reason: 'duplicate' }],
  ['registry.RegistryService/Heartbeat', () => registry().heartbeat('a', 'RUNNING', { cpu: 'low' }),
    { agent_id: 'a', state: 'RUNNING', health: { cpu: 'low' } }, { ok: true }, true],
  ['registry.RegistryService/DeregisterAgent', () => registry().deregisterAgent('a', 'done'),
    { agent_id: 'a', reason: 'done' }, { ok: false }, false],
  ['scheduler.SchedulerService/SubmitTask', () => scheduler().submitTask(task),
    task, { accepted: true, reason: 'queued' }, { accepted: true, reason: 'queued' }],
  ['scheduler.SchedulerService/RequestPreemption', () => scheduler().requestPreemption('a', 't', 'r'),
    { agent_id: 'a', task_id: 't', reason: 'r' }, { enqueued: true }, { enqueued: true }],
  ['scheduler.SchedulerService/ShutdownAgent', () => scheduler().shutdownAgent('a', 1500),
    { agent_id: 'a', grace_period: { seconds: '1', nanos: 500_000_000 } }, { ok: true }, { ok: true }],
  ['scheduler.SchedulerService/PollActivityBuffer', () => scheduler().pollActivityBuffer('a'),
    { agent_id: 'a' }, { entries: [activity] }, [activity]],
  ['scheduler.SchedulerService/PurgeActivity', () => scheduler().purgeActivity('a', ['t1', 't2']),
    { agent_id: 'a', task_ids: ['t1', 't2'] }, { purged: 2 }, 2],
  ['worktree.WorktreeService/Bind', () => worktree().bind('a', 'r', 'w'),
    { agent_id: 'a', repo_id: 'r', worktree_id: 'w' }, { ok: false, reason: 'busy' },
    { ok: false, reason: 'busy' }],
  ['worktree.WorktreeService/Unbind', () => worktree().unbind('a'), { agent_id: 'a' }, { ok: true }, true],
  ['worktree.WorktreeService/RequestSwitch', () => worktree().requestSwitch('a', 'w', true),
    { agent_id: 'a', target_worktree_id: 'w', requires_hitl: true }, state, state],
  ['worktree.WorktreeService/ApproveSwitch', () => worktree().approveSwitch('a', 'w', 500),
    { agent_id: 'a', target_worktree_id: 'w', ttl_ms: '500' }, state, 'BOUND_HOME'],
  ['worktree.WorktreeService/RejectSwitch', () => worktree().rejectSwitch('a', 'no'),
    { agent_id: 'a', reason: 'no' }, state, 'BOUND_HOME'],
  ['worktree.WorktreeService/Status', () => worktree().status('a'), { agent_id: 'a' }, state, state],
  ['tool.ToolService/Call', () => tools().call(call), call, frame, frame],
  ['tool.ToolService/Cancel', () => tools().cancel(call), call,
    { call_id: 'c', error_code: 'gone', message: 'm' }, { call_id: 'c', error_code: 'gone', message: 'm' }],
  ['hitl.HitlService/Decide', () => new HITLClient(options()).decide(approval),
    approval, decision, decision],
  ['logging.LoggingService/Ingest', () => new LoggingClient(options()).ingest(event),
    event, { ok: true }, true],
  ['activity.ActivityService/AppendArtifact', () => artifacts().appendArtifact(artifact),
    { artifact }, { ok: true, reason: 'saved' }, { ok: true, reason: 'saved' }],
  ['activity.ActivityService/ListArtifacts', () => artifacts().listArtifacts('n', 'contract'),
    { negotiation_id: 'n', kind: 'contract' }, { items: [artifact] }, { items: [artifact] }],
  ['connector.ConnectorService/RegisterProvider',
    () => connector().registerProvider({ provider_id: 'p', tools: [tool] }),
    { provider_id: 'p', tools: [tool] }, { ok: true, reason: 'r' }, { ok: true, reason: 'r' }],
  ['connector.ConnectorService/DescribeTools', () => connector().describeTools('p'),
    { provider_id: 'p' }, { tools: [tool] }, [tool]],
  ['negotiation.NegotiationService/Open',
    () => negotiation().open({
      negotiation_id: 'n', correlation_id: 'c', topic: 't', participants: ['a', 'b'],
    } as Parameters<NegotiationClient['open']>[0]),
    { negotiation_id: 'n', correlation_id: 'c', topic: 't', participants: ['a', 'b'] }, {}, {}],
  ['negotiation.NegotiationService/Propose', () => negotiation().propose(message), message, {}, {}],
  ['negotiation.NegotiationService/Counter', () => negotiation().counter(message), message, {}, {}],
  ['negotiation.NegotiationService/Evaluate',
    () => negotiation().evaluate({ negotiation_id: 'n', from_agent: 'a', confidence_score: 0.5, notes: 'x' }),
    { negotiation_id: 'n', from_agent: 'a', confidence_score: 0.5, notes: 'x' }, {}, {}],
  ['negotiation.NegotiationService/Decide',
    () => negotiation().decide({ negotiation_id: 'n', decided_by: 'a', content_type: 'text', result: bytes('r') }),
    { negotiation_id: 'n', decided_by: 'a', content_type: 'text', result: bytes('r') }, {}, {}],
  ['negotiation.NegotiationService/Abort', () => negotiation().abort({ negotiation_id: 'n', reason: 'r' }),
    { negotiation_id: 'n', reason: 'r' }, {}, {}],
];

describe('service clients over gRPC', () => {
  it.each(cases)('%s', async (rpc, invoke, request, reply, result) => {
    replies = [reply];
    const actual = await invoke();
    if (result !== null && typeof result === 'object') expect(actual).toMatchObject(result);
    else expect(actual).toBe(result);
    expect(received).toEqual([{ rpc, request: expect.objectContaining({}) }]);
    expect(received[0].request).toMatchObject(request);
  });

  it('streams tool frames in order', async () => {
    replies = [{ ...frame, final: false }, { ...frame, frame_no: '2' }];
    const frames = [];
    for await (const item of tools().callStream(call)) frames.push(item);
    expect(frames).toMatchObject(replies);
    expect(received[0]).toMatchObject({ rpc: 'tool.ToolService/CallStream', request: call });
  });

  it('retries a failed call and returns the later answer', async () => {
    const busy = { code: grpc.status.UNAVAILABLE, details: 'restarting' };
    replies = [busy, busy, { ok: true }];
    expect(await registry().heartbeat('a', 'RUNNING')).toBe(true);
    expect(received).toHaveLength(3);
  });

  it('reports the mapped error once attempts run out', async () => {
    const missing = { code: grpc.status.NOT_FOUND, details: 'no such agent' };
    replies = [missing, missing, missing, { ok: true }];
    const error = await registry().heartbeat('a', 'RUNNING').catch((e: unknown) => e);
    expect(error).toBeInstanceOf(Sw4rmError);
    expect(error).toMatchObject({ message: 'no such agent', code: ErrorCode.NO_ROUTE });
    expect(received).toHaveLength(3);
  });
});

describe('checks made before calling the server', () => {
  it.each([-20, 21, NaN])('rejects task priority %s', async (priority) => {
    await expect(scheduler().submitTask({ ...task, priority })).rejects.toThrow(/-19\.\.20/);
    expect(received).toEqual([]);
  });

  it.each(['UNBOUND', 'BIND_FAILED', undefined])(
    'refuses a tool call that needs a worktree when the state is %s', async (current) => {
      const client = new ToolClient(
        options(), current ? { getWorktreeState: () => ({ state: current }) } : undefined);
      const needsWorktree = { ...call, policy: { worktree_required: true } };
      await expect(client.call(needsWorktree)).rejects.toThrow('worktree_not_bound');
      expect(() => client.callStream(needsWorktree)).toThrow('worktree_not_bound');
      expect(received).toEqual([]);
    });

  it('allows that call once the worktree is bound', async () => {
    replies = [frame];
    const client = new ToolClient(options(), { getWorktreeState: () => ({ state: 'BOUND_HOME' }) });
    expect(await client.call({ ...call, policy: { worktree_required: true } })).toMatchObject(frame);
  });

  it('applies the worktree policy', async () => {
    const client = worktree();
    client.setPolicy({ canBind: () => false, canUnbind: () => false, canSwitch: () => false });
    await expect(client.bind('a', 'r', 'w')).rejects.toThrow('denied bind');
    await expect(client.unbind('a')).rejects.toThrow('denied unbind');
    await expect(client.requestSwitch('a', 'w', false)).rejects.toThrow('denied switch');
    expect(received).toEqual([]);
  });
});
