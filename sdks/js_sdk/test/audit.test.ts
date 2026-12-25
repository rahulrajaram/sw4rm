import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import * as grpc from '@grpc/grpc-js';
import * as protoLoader from '@grpc/proto-loader';
import { afterAll, beforeAll, describe, expect, it } from 'vitest';
import {
  computeEnvelopeHash, createKeyedProof, createSimpleProof, InMemoryAuditor, NoOpAuditor,
  verifyAuditProof, verifyKeyedProof,
} from '../src/audit.js';
import type { AuditProof, EnvelopeAuditable } from '../src/audit.js';
import { RouterClient } from '../src/clients/router.js';
import { buildEnvelope, MessageType } from '../src/internal/envelope.js';

const root = fileURLToPath(new URL('../../..', import.meta.url));
const protos = path.join(root, 'protos');
const { vectors } = JSON.parse(
  fs.readFileSync(path.join(root, 'tests/conformance_vectors/audit_proof_vectors.json'), 'utf8'));
const bytes = (hex: string) => new Uint8Array(Buffer.from(hex, 'hex'));

const key = new Uint8Array(32).fill(7);
const otherKey = new Uint8Array(32).fill(8);
const envelope: EnvelopeAuditable = {
  message_id: 'm1', idempotency_token: 'token', producer_id: 'producer', correlation_id: 'c1',
  parent_correlation_id: 'parent', sequence_number: 7, retry_count: 2,
  message_type: MessageType.DATA, content_type: 'application/json', content_length: 2,
  repo_id: 'repo', worktree_id: 'tree', hlc_timestamp: 'HLC:1:0:host', ttl_ms: 5000,
  timestamp: { seconds: 1766620800, nanos: 5 }, payload: new Uint8Array([123, 125]),
  state: 1, audit_proof: new Uint8Array(0), audit_policy_id: '', effective_policy_id: '',
};

type Verify = (envelope: EnvelopeAuditable, proof: AuditProof) => boolean;
const kinds: [string, AuditProof, Verify][] = [
  ['simple', createSimpleProof(envelope, 'agent', 'send'), verifyAuditProof],
  ['keyed', createKeyedProof(envelope, 'agent', 'send', key),
    (e, p) => verifyKeyedProof(e, p, key)],
];

describe('shared vectors', () => {
  it('are present', () => expect(vectors.length).toBeGreaterThan(0));

  it.each(vectors as any[])('$id', (v) => {
    const { payload_hex, ...fields } = v.envelope;
    const input = payload_hex === undefined ? fields : { ...fields, payload: bytes(payload_hex) };
    const proof = (proof_type: string): AuditProof => ({
      proof_type, proof_data: bytes(v[proof_type]), proof_id: v.proof_id, actor_id: v.actor_id,
      action: v.action, created_at: v.created_at, verified: false,
    });
    expect(computeEnvelopeHash(input)).toBe(v.envelope_sha256);
    expect(verifyAuditProof(input, proof('simple_hash'))).toBe(true);
    expect(verifyKeyedProof(input, proof('hmac_sha256'), bytes(v.key_hex))).toBe(true);
  });
});

describe.each(kinds)('%s proof', (_kind, proof, verify) => {
  const envelopeChanges: [string, unknown][] = [
    ['message_id', 'x'], ['idempotency_token', 'x'], ['producer_id', 'x'],
    ['correlation_id', 'x'], ['parent_correlation_id', 'x'], ['sequence_number', 8],
    ['retry_count', 3], ['message_type', MessageType.CONTROL], ['content_type', 'x'],
    ['content_length', 3], ['repo_id', 'x'], ['worktree_id', 'x'], ['hlc_timestamp', 'x'],
    ['ttl_ms', 5001], ['timestamp', { seconds: 1766620801, nanos: 5 }],
    ['timestamp', { seconds: 1766620800, nanos: 6 }], ['timestamp', undefined],
    ['payload', new Uint8Array([123, 126])], ['payload', undefined],
  ];
  const uncovered: [string, unknown][] = [
    ['state', 4], ['audit_proof', new Uint8Array([1])],
    ['audit_policy_id', 'x'], ['effective_policy_id', 'x'],
  ];

  it('matches its envelope and details', () => {
    expect(verify(envelope, proof)).toBe(true);
    expect(proof).toMatchObject({ actor_id: 'agent', action: 'send' });
  });

  it('has a change test for every envelope field', () => {
    const tested = [...envelopeChanges, ...uncovered].map(([name]) => name);
    expect(new Set(tested)).toEqual(new Set(Object.keys(envelope)));
  });

  it.each(envelopeChanges)('rejects a changed %s (%j)', (name, value) => {
    expect(verify({ ...envelope, [name]: value }, proof)).toBe(false);
  });

  it.each(uncovered)('allows a changed %s', (name, value) => {
    expect(verify({ ...envelope, [name]: value }, proof)).toBe(true);
  });

  it.each(['proof_id', 'actor_id', 'action', 'created_at'])('rejects a changed proof %s', (name) => {
    expect(verify(envelope, { ...proof, [name]: 'x' })).toBe(false);
  });

  it('rejects changed, arbitrary, short, long and empty data', () => {
    const changed = proof.proof_data.slice();
    changed[31] ^= 1;
    for (const proof_data of [
      changed, new Uint8Array(32).fill(9), proof.proof_data.slice(0, 31),
      new Uint8Array([...proof.proof_data, 0]), new Uint8Array(0),
    ]) {
      expect(verify(envelope, { ...proof, proof_data })).toBe(false);
    }
  });

  it.each(['noop', 'unknown', ''])('rejects type %j', (proof_type) => {
    expect(verify(envelope, { ...proof, proof_type })).toBe(false);
  });

  it('rejects an unknown envelope field', () => {
    expect(() => verify({ ...envelope, extra: 1 }, proof)).toThrow(/extra/);
  });
});

describe('keys', () => {
  const [[, simple], [, keyed]] = kinds;

  it('keeps simple and keyed proofs apart', () => {
    expect(verifyKeyedProof(envelope, simple, key)).toBe(false);
    expect(verifyAuditProof(envelope, keyed)).toBe(false);
    expect(verifyKeyedProof(envelope, { ...simple, proof_type: 'hmac_sha256' }, key)).toBe(false);
    expect(verifyAuditProof(envelope, { ...keyed, proof_type: 'simple_hash' })).toBe(false);
  });

  it('rejects a wrong key', () => {
    expect(verifyKeyedProof(envelope, keyed, otherKey)).toBe(false);
  });

  it.each([['empty', new Uint8Array(0)], ['missing', undefined]])('refuses an %s key', (_n, bad) => {
    expect(() => createKeyedProof(envelope, 'agent', 'send', bad as Uint8Array)).toThrow(/key/);
    expect(() => verifyKeyedProof(envelope, keyed, bad as Uint8Array)).toThrow(/key/);
    expect(() => verifyKeyedProof(envelope, simple, bad as Uint8Array)).toThrow(/key/);
  });

  it('refuses an auditor with an empty key', () => {
    expect(() => new InMemoryAuditor({ key: new Uint8Array(0) })).toThrow(/key/);
  });
});

describe('integers', () => {
  it.each(['sequence_number', 'content_length', 'ttl_ms'])('refuses an unsafe %s number', (name) => {
    const unsafe = { ...envelope, [name]: 2 ** 53 };
    const exact = { ...envelope, [name]: '9007199254740992' };
    expect(() => computeEnvelopeHash(unsafe)).toThrow(RangeError);
    expect(verifyAuditProof(exact, createSimpleProof(exact, 'agent'))).toBe(true);
    expect(computeEnvelopeHash({ ...envelope, [name]: 2n ** 53n })).toBe(computeEnvelopeHash(exact));
  });
});

describe('integer text', () => {
  it.each(['0x10', ' ', ' 7', '7 ', '1e3', '-', '7n'])('refuses %j', (text) => {
    expect(() => computeEnvelopeHash({ ...envelope, ttl_ms: text })).toThrow(RangeError);
    expect(() => computeEnvelopeHash({ ...envelope, timestamp: { seconds: text, nanos: 0 } as any }))
      .toThrow(RangeError);
  });
});

describe('received envelopes', () => {
  // Sends each message back as the server decoded it, through the real clients.
  let server: grpc.Server;
  let router: RouterClient;
  let relayed: any;

  beforeAll(async () => {
    const definition = protoLoader.loadSync(path.join(protos, 'router.proto'), {
      keepCase: true, longs: String, enums: String, defaults: true, oneofs: true, includeDirs: [protos],
    });
    server = new grpc.Server();
    server.addService(definition['sw4rm.router.RouterService'] as grpc.ServiceDefinition, {
      SendMessage(call: any, done: any) {
        relayed = call.request.msg;
        done(null, { accepted: true });
      },
      StreamIncoming(call: any) {
        call.write({ msg: { ...relayed, state: 'ENVELOPE_STATE_RECEIVED' }, seq: '1' });
        call.end();
      },
    });
    const port = await new Promise<number>((resolve, reject) => {
      server.bindAsync('127.0.0.1:0', grpc.ServerCredentials.createInsecure(), (error, bound) =>
        error ? reject(error) : resolve(bound));
    });
    router = new RouterClient({ address: `127.0.0.1:${port}`, deadlineMs: 5000 });
  });
  afterAll(() => server?.forceShutdown());

  const relay = async (sent: any): Promise<any> => {
    await router.sendMessage(sent);
    return new Promise((resolve, reject) => {
      const stream = router.streamIncoming('receiver');
      stream.on('data', (item) => resolve(item.msg));
      stream.on('error', reject);
    });
  };

  const built = buildEnvelope({
    producer_id: 'producer', message_type: MessageType.DATA, payload: Buffer.from([0, 255]),
    sequence_number: '18446744073709551615', ttl_ms: 5000, repo_id: 'repo',
  });
  it.each([
    ['full', built],
    ['no payload', buildEnvelope({ producer_id: 'producer', message_type: MessageType.CONTROL })],
    ['no timestamp', { message_id: 'm1', producer_id: 'producer', message_type: MessageType.DATA }],
  ])('verify after gRPC: %s', async (_name, sent: any) => {
    const simple = createSimpleProof(sent, 'producer', 'send');
    const keyed = createKeyedProof(sent, 'producer', 'send', key);
    const received = await relay(sent);
    expect(received.message_type).toBe(MessageType[sent.message_type]);
    expect(typeof received.sequence_number).toBe('string');
    expect(received.state).toBe('ENVELOPE_STATE_RECEIVED');
    expect(verifyAuditProof(received, simple)).toBe(true);
    expect(verifyKeyedProof(received, keyed, key)).toBe(true);
    expect(verifyAuditProof({ ...received, message_type: 'HEARTBEAT' }, simple)).toBe(false);
  });

  it('accepts every message type name in the proto', () => {
    const definition = protoLoader.loadSync(path.join(protos, 'common.proto'), { keepCase: true });
    const { value } = (definition['sw4rm.common.MessageType'] as any).type;
    expect(value.length).toBeGreaterThan(0);
    for (const { name, number } of value) {
      expect(computeEnvelopeHash({ message_type: name })).toBe(computeEnvelopeHash({ message_type: number }));
    }
    expect(() => computeEnvelopeHash({ message_type: 'NOPE' })).toThrow(/NOPE/);
  });
});

describe('NoOpAuditor', () => {
  const auditor = new NoOpAuditor();

  it('accepts everything', () => {
    const proof = auditor.createProof(envelope, 'send');
    expect(proof.proof_type).toBe('noop');
    expect(auditor.verifyProof(envelope, proof)).toBe(true);
    expect(auditor.verifyProof({}, { ...proof, proof_type: 'unknown' })).toBe(true);
  });

  it('returns a record but stores nothing', () => {
    const proof = auditor.createProof(envelope, 'send');
    expect(auditor.record(envelope, 'send', proof)).toMatchObject(
      { envelope_id: 'm1', actor_id: 'producer', action: 'send', proof });
    expect(auditor.query('m1')).toEqual([]);
  });
});

describe('InMemoryAuditor', () => {
  it('makes and accepts simple proofs without a key', () => {
    const auditor = new InMemoryAuditor();
    const proof = auditor.createProof(envelope, 'send');
    expect(proof).toMatchObject({ proof_type: 'simple_hash', actor_id: 'producer', action: 'send' });
    expect(auditor.verifyProof(envelope, proof)).toBe(true);
    expect(auditor.verifyProof({ ...envelope, message_id: 'm2' }, proof)).toBe(false);
    expect(auditor.verifyProof(envelope, { ...proof, action: 'receive' })).toBe(false);
    expect(auditor.verifyProof(envelope, createKeyedProof(envelope, 'producer', 'send', key))).toBe(false);
  });

  it('makes and accepts only keyed proofs with a key', () => {
    const auditor = new InMemoryAuditor({ key });
    const proof = auditor.createProof(envelope, 'send');
    expect(proof.proof_type).toBe('hmac_sha256');
    expect(auditor.verifyProof(envelope, proof)).toBe(true);
    expect(auditor.verifyProof(envelope, { ...proof, action: 'receive' })).toBe(false);
    expect(auditor.verifyProof(envelope, createSimpleProof(envelope, 'producer', 'send'))).toBe(false);
    expect(new InMemoryAuditor({ key: otherKey }).verifyProof(envelope, proof)).toBe(false);
  });

  it.each([['simple', undefined], ['keyed', key]])('rejects no-op and unknown proofs (%s)', (_n, k) => {
    const auditor = new InMemoryAuditor({ key: k });
    const proof = auditor.createProof(envelope, 'send');
    expect(auditor.verifyProof(envelope, new NoOpAuditor().createProof(envelope, 'send'))).toBe(false);
    expect(auditor.verifyProof(envelope, { ...proof, proof_type: 'unknown' })).toBe(false);
  });

  it('names its own actor in proofs and records', () => {
    const auditor = new InMemoryAuditor({ actorId: 'receiver' });
    const proof = auditor.createProof(envelope, 'receive');
    expect(proof.actor_id).toBe('receiver');
    expect(auditor.verifyProof(envelope, proof)).toBe(true);
    expect(auditor.record(envelope, 'receive', proof).actor_id).toBe('receiver');
    expect(new InMemoryAuditor().record(envelope, 'send').actor_id).toBe('producer');
  });

  it('stores records by envelope until cleared', () => {
    const auditor = new InMemoryAuditor();
    const proof = auditor.createProof(envelope, 'send');
    const first = auditor.record(envelope, 'send', proof);
    const second = auditor.record(envelope, 'receive');
    const other = auditor.record({ ...envelope, message_id: 'm2' }, 'send');
    expect(first.proof).toBe(proof);
    expect(auditor.query('m1')).toEqual([first, second]);
    expect(auditor.query('m2')).toEqual([other]);
    expect(auditor.query('missing')).toEqual([]);
    expect(auditor.getAllRecords()).toEqual([first, second, other]);
    auditor.clear();
    expect(auditor.getAllRecords()).toEqual([]);
    expect(auditor.query('m1')).toEqual([]);
  });
});
