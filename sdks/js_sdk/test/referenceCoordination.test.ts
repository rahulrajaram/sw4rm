// The reference coordination server as a separate process, used through ProtocolClient.
import { spawn, type ChildProcess } from 'node:child_process';
import { once } from 'node:events';
import { fileURLToPath } from 'node:url';
import { afterAll, beforeAll, describe, expect, it, vi } from 'vitest';
import { ProtocolClient } from '../src/index.js';
import type { ProtocolMessage, UnaryProtocolRpcPath } from '../src/clients/protocol.js';

let child: ChildProcess;
let output = '';
let client: ProtocolClient;

beforeAll(async () => {
  child = spawn(process.execPath, [
    '--import', 'tsx', fileURLToPath(new URL('../reference-services/src/coordination/server.ts', import.meta.url)),
  ], { cwd: fileURLToPath(new URL('..', import.meta.url)), env: { ...process.env, COORDINATION_PORT: '0' } });
  for (const stream of [child.stdout!, child.stderr!]) stream.on('data', (chunk) => { output += chunk; });
  const address = await vi.waitFor(() => {
    const found = /server started on (127\.0\.0\.1:\d+)/.exec(output);
    if (!found) throw new Error(`not started: ${output}`);
    return found[1];
  }, { timeout: 40_000, interval: 50 });
  client = new ProtocolClient({ address });
}, 45_000);
afterAll(() => {
  client?.close();
  child?.kill('SIGKILL');
});

it('listens on an IPv6 address without brackets', async () => {
  const { listenAddress } = await import('../reference-services/src/service.js');
  vi.stubEnv('REFERENCE_BIND_HOST', '::1');
  expect(listenAddress(1)).toBe('[::1]:1');
  vi.unstubAllEnvs();
});

const HANDOFF = 'sw4rm.handoff.HandoffService';
const WORKFLOW = 'sw4rm.workflow.WorkflowService';
const ROOM = 'sw4rm.negotiation_room.NegotiationRoomService';
const call = (service: string, method: string, request: object): Promise<any> =>
  client.call(`/${service}/${method}` as UnaryProtocolRpcPath, request as ProtocolMessage);

describe('handoffs', () => {
  const request = (request_id: string, more: object = {}) => call(HANDOFF, 'RequestHandoff', {
    request_id, from_agent: 'a', to_agent: 'b', reason: 'r', context_snapshot: Buffer.from('x'), ...more });
  const accept = (request_id: string, accepting_agent: string) =>
    call(HANDOFF, 'AcceptHandoff', { request_id, accepted: true, accepting_agent });

  it('only the target accepts or rejects, once', async () => {
    await request('h1');
    await expect(accept('h1', 'stranger')).rejects.toThrow('Only the target');
    await expect(call(HANDOFF, 'RejectHandoff', { request_id: 'h1', accepting_agent: 'stranger' }))
      .rejects.toThrow('Only the target');
    await accept('h1', 'b');
    await expect(accept('h1', 'b')).rejects.toThrow('not in PENDING');
    await request('h2');
    await call(HANDOFF, 'RejectHandoff', { request_id: 'h2', rejection_reason: 'busy' });
  });

  it('reports the status that was set', async () => {
    await request('h3');
    await accept('h3', 'b');
    await expect(call(HANDOFF, 'CompleteHandoff', { request_id: 'h3', status: 'COMPLETED' })).resolves.toEqual({
      success: true, message: "Handoff 'h3' marked as COMPLETED" });
    await expect(call(HANDOFF, 'CompleteHandoff', { request_id: 'h3', status: 'PENDING' }))
      .resolves.toMatchObject({ success: false });
  });

  it('completes only an accepted handoff and expires only a pending one', async () => {
    const finish = async (request_id: string, status: string) =>
      (await call(HANDOFF, 'CompleteHandoff', { request_id, status })).success;
    await request('h5');
    expect(await finish('h5', 'COMPLETED')).toBe(false);
    await accept('h5', 'b');
    expect(await finish('h5', 'EXPIRED')).toBe(false);
    expect(await finish('h5', 'COMPLETED')).toBe(true);
    expect(await finish('h5', 'COMPLETED')).toBe(false);
    await request('h6');
    expect(await finish('h6', 'EXPIRED')).toBe(true);
    expect(await finish('h6', 'EXPIRED')).toBe(true);
    expect(await finish('h6', 'COMPLETED')).toBe(false);
  });

  it('expires when nobody accepts in time', async () => {
    await request('h4', { to_agent: 'late', timeout: { seconds: 0, nanos: 1_000_000 } });
    await new Promise((resolve) => { setTimeout(resolve, 20); });
    await expect(accept('h4', 'late')).rejects.toThrow('not in PENDING');
    await expect(call(HANDOFF, 'GetPendingHandoffs', { agent_id: 'late' })).resolves.toEqual({ pending_requests: [] });
    await expect(call(HANDOFF, 'CompleteHandoff', { request_id: 'h4', status: 'EXPIRED' })).resolves.toEqual({
      success: true, message: "Handoff 'h4' marked as EXPIRED" });
  });
});

describe('workflows', () => {
  const create = (workflow_id: string, dependencies: Record<string, string[]>) => call(WORKFLOW, 'CreateWorkflow', {
    definition: { workflow_id, nodes: Object.fromEntries(Object.entries(dependencies).map(
      ([node_id, needs]) => [node_id, { node_id, agent_id: 'a', dependencies: needs }])) } });

  it('completes a node only after its dependencies', async () => {
    await expect(create('w1', { a: [], b: ['a'] })).resolves.toMatchObject({ success: true });
    await call(WORKFLOW, 'StartWorkflow', { workflow_id: 'w1' });
    const resume = (node_id: string) => call(WORKFLOW, 'ResumeWorkflow', { workflow_id: 'w1', node_id });
    const early = await resume('b');
    expect(early).toMatchObject({ success: false, error: expect.stringContaining('still waits for a') });
    expect(early.state.node_states.b.status).toBe('PENDING');
    await expect(resume('a')).resolves.toMatchObject({ success: true });
    const done = await resume('b');
    expect(done).toMatchObject({ success: true, state: { node_states: { b: { status: 'COMPLETED' } } } });
    expect(done.state.completed_at).toBeTruthy();
  });

  it('names a cycle and takes a chain of any length', async () => {
    await expect(create('w2', { a: ['c'], b: ['a'], c: ['b'], d: ['a'] })).resolves.toMatchObject({
      success: false, error: expect.stringMatching(/^workflow_cycle_detected: (a -> c -> b -> a)$/) });
    const chain = Object.fromEntries(Array.from({ length: 10_000 }, (_, i) => [`n${i}`, i ? [`n${i - 1}`] : []]));
    await expect(create('w3', chain)).resolves.toMatchObject({ success: true, error: '' });
  });

  it('refuses a node whose key and ID differ', async () => {
    await expect(call(WORKFLOW, 'CreateWorkflow', { definition: { workflow_id: 'w4', nodes: { a: { node_id: 'b' } } } }))
      .resolves.toMatchObject({ success: false, error: expect.stringContaining("'b'") });
  });
});

it('refuses scores that are not numbers, and answers waiting calls when it stops', async () => {
  await call(ROOM, 'SubmitProposal', { proposal: { artifact_id: 'p1', producer_id: 'a', negotiation_room_id: 'r' } });
  const vote = (score: number, confidence: number) => call(ROOM, 'SubmitVote', {
    vote: { artifact_id: 'p1', critic_id: 'c', negotiation_room_id: 'r', score, confidence } });
  await expect(vote(NaN, 1)).rejects.toThrow('score');
  await expect(vote(5, NaN)).rejects.toThrow('confidence');
  await expect(vote(5, 1)).resolves.toMatchObject({ critic_id: 'c' });

  const waiting = call(ROOM, 'WaitForDecision', { artifact_id: 'p1', timeout_seconds: 25 });
  const outcome = expect(waiting).rejects.toThrow('shutting down');
  await call(ROOM, 'GetVotes', { artifact_id: 'p1' }); // The wait has arrived by now.
  const exited = once(child, 'exit'); // It can end before the answer is read.
  child.kill('SIGTERM');
  await outcome;
  expect(await exited).toEqual([0, null]);
}, 30_000);
