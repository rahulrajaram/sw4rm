// Rules of the in-process state machines and clients.
import { afterEach, describe, expect, it, vi } from 'vitest';
import {
  AgentState, AgentStateMachine, HandoffClient, NegotiationRoomClient, NodeStatus, PersistentWorktreeState,
  StateTransitionError, TriggerType, WorkflowClient, WorktreeTransitionError,
} from '../src/index.js';
import { ArtifactType } from '../src/clients/negotiationRoom.js';
import { InMemoryNegotiationRoomStore } from '../src/clients/negotiationRoomStore.js';
import { decodeBase64 } from '../src/runtime/negotiationEvents.js';

afterEach(() => { vi.useRealTimers(); });

describe('workflow', () => {
  const definition = (workflowId: string, dependencies: Record<string, string[]>) => ({
    workflowId, metadata: {},
    nodes: Object.fromEntries(Object.entries(dependencies).map(([nodeId, needs]) => [nodeId, {
      nodeId, agentId: 'a', dependencies: needs, triggerType: TriggerType.MANUAL,
      inputMapping: {}, outputMapping: {}, metadata: {},
    }])),
  });

  it('takes a chain of any length, and names the nodes of a cycle', async () => {
    const client = new WorkflowClient();
    const chain = Object.fromEntries(Array.from({ length: 10_000 }, (_, i) => [`n${i}`, i ? [`n${i - 1}`] : []]));
    await expect(client.createWorkflow(definition('long', chain))).resolves.toBe('long');
    await expect(client.createWorkflow(definition('loop', { a: ['c'], b: ['a'], c: ['b'], d: ['a'] })))
      .rejects.toThrow('a -> c -> b -> a');
  });

  it('refuses a workflow without nodes (17)', async () => {
    await expect(new WorkflowClient().createWorkflow(definition('empty', {})))
      .rejects.toThrow('workflow must contain at least one node');
  });

  it('refuses a node under the key of another', async () => {
    const broken = definition('w', { a: [] });
    broken.nodes.b = broken.nodes.a;
    await expect(new WorkflowClient().createWorkflow(broken)).rejects.toThrow("nodeId 'a'");
  });

  it('does not run a node before its dependencies are COMPLETED (17.7)', async () => {
    const client = new WorkflowClient();
    await client.createWorkflow(definition('w', { a: [], b: ['a'] }));
    const { instanceId } = await client.startWorkflow('w');
    for (const status of [NodeStatus.READY, NodeStatus.RUNNING, NodeStatus.COMPLETED]) {
      await expect(client.updateNodeState(instanceId, 'b', status)).rejects.toThrow('waits for a');
    }
    await client.updateNodeState(instanceId, 'a', NodeStatus.COMPLETED);
    await client.updateNodeState(instanceId, 'b', NodeStatus.RUNNING);
  });
});

describe('worktree binding (16.2)', () => {
  const pending = () => {
    const state = new PersistentWorktreeState();
    state.bind('repo', 'home');
    state.requestSwitch('repo', 'other');
    return state;
  };

  it('rejects and binds only from the listed states', () => {
    const state = new PersistentWorktreeState();
    expect(() => state.rejectSwitch()).toThrow(WorktreeTransitionError);
    state.bindFailed();
    expect(() => state.rejectSwitch()).toThrow(WorktreeTransitionError);
    state.bind('repo', 'home');

    const waiting = pending();
    expect(() => waiting.bind('repo', 'elsewhere')).toThrow(WorktreeTransitionError);
    waiting.approveSwitch();
    expect(() => waiting.bind('repo', 'elsewhere')).toThrow(WorktreeTransitionError);
    expect(waiting.current()).toMatchObject({ worktree_id: 'other', home_worktree_id: 'home' });
    waiting.unbind();
  });

  it('keeps an approval as long as asked, however long', () => {
    vi.useFakeTimers();
    const state = pending();
    const days30 = 30 * 24 * 3600 * 1000; // More than one timer can wait.
    state.approveSwitch(days30);
    vi.advanceTimersByTime(days30 - 1);
    expect(state.current().state).toBe('BOUND_NON_HOME');
    vi.advanceTimersByTime(1);
    expect(state.current()).toMatchObject({ state: 'BOUND_HOME', worktree_id: 'home' });
  });
});

it('reports a forbidden agent transition as the exported error', async () => {
  const machine = new AgentStateMachine();
  await machine.initialize();
  const error = await machine.transitionTo(AgentState.COMPLETED).catch((e: unknown) => e);
  expect(error).toBeInstanceOf(StateTransitionError);
  expect(String(error)).toMatch(/INITIALIZING to COMPLETED/);
});

it('refuses a handoff without a target at once', async () => {
  await expect(new HandoffClient().requestHandoff({
    requestId: 'h', fromAgent: 'a', toAgent: '', reason: 'r', contextSnapshot: new Uint8Array(),
    capabilitiesRequired: ['x'], priority: 0,
  })).rejects.toThrow('toAgent is required');
});

it('refuses votes that are not numbers', async () => {
  const client = new NegotiationRoomClient({ store: new InMemoryNegotiationRoomStore() });
  await client.submitProposal({
    artifactType: ArtifactType.CODE, artifactId: 'p', producerId: 'a', artifact: new Uint8Array(),
    artifactContentType: 'text/plain', requestedCritics: ['c'], negotiationRoomId: 'r',
  });
  const vote = (score: number, confidence: number) => client.submitVote({
    artifactId: 'p', criticId: 'c', score, confidence, passed: true, strengths: [], weaknesses: [],
    recommendations: [], negotiationRoomId: 'r',
  });
  await expect(vote(NaN, 1)).rejects.toThrow('score');
  await expect(vote(1, NaN)).rejects.toThrow('confidence');
});

it('refuses text that is not base64, instead of losing it', () => {
  expect(decodeBase64('aGk=')).toEqual(Uint8Array.from([0x68, 0x69]));
  expect(decodeBase64('aGk')).toEqual(Uint8Array.from([0x68, 0x69]));
  for (const text of ['!!!', 'aGk=x', 'a']) expect(() => decodeBase64(text)).toThrow('base64');
});
