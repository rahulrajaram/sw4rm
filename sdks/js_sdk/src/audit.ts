// Copyright 2025 Rahul Rajaram
//
// Licensed under the Apache License, Version 2.0 (the "License");
// you may not use this file except in compliance with the License.
// You may obtain a copy of the License at
//
//     http://www.apache.org/licenses/LICENSE-2.0
//
// Unless required by applicable law or agreed to in writing, software
// distributed under the License is distributed on an "AS IS" BASIS,
// WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
// See the License for the specific language governing permissions and
// limitations under the License.

/**
 * Audit proof extension for SW4RM protocol.
 *
 * This module provides audit trail capabilities with optional proof generation
 * and verification, inspired by ZK-MCP research.
 */

import crypto from 'node:crypto';
import { MessageType, nowHlcStub } from './internal/envelope.js';

/**
 * Represents a cryptographic or logical proof for an audit event.
 */
export interface AuditProof {
  /** Unique identifier for this proof */
  proof_id: string;
  /** Type of proof ("simple_hash", "hmac_sha256", "noop", or your own) */
  proof_type: string;
  /** The actual proof data as bytes */
  proof_data: Uint8Array;
  /** Timestamp when the proof was created (HLC or unix ms) */
  created_at: string;
  /** Set by the application; the SDK's checks do not read it */
  verified: boolean;
  /** Who performed the action, covered by the proof */
  actor_id?: string;
  /** What was done to the envelope, covered by the proof */
  action?: string;
}

/**
 * Defines audit requirements for envelope processing.
 */
export interface AuditPolicy {
  /** Unique identifier for this policy */
  policy_id: string;
  /** Whether proof is required for this policy */
  require_proof: boolean;
  /** Level of verification required (e.g., "none", "basic", "strict") */
  verification_level: string;
  /** How many days to retain audit records */
  retention_days: number;
}

/**
 * Represents a complete audit record for an envelope action.
 */
export interface AuditRecord {
  /** Unique identifier for this audit record */
  record_id: string;
  /** The message_id of the envelope being audited */
  envelope_id: string;
  /** The action performed (e.g., "send", "receive", "process") */
  action: string;
  /** ID of the agent/component that performed the action */
  actor_id: string;
  /** When the action occurred (HLC or unix ms) */
  timestamp: string;
  /** Optional proof associated with this action */
  proof?: AuditProof;
}

/**
 * Envelope-like object for audit operations.
 * This is a minimal interface that matches the expected envelope structure.
 */
export interface EnvelopeAuditable {
  message_id?: string;
  producer_id?: string;
  payload?: Uint8Array;
  audit_proof?: Uint8Array;
  [key: string]: any;
}

/**
 * Protocol defining the interface for audit implementations.
 *
 * Implementations can range from no-op (for development) to full
 * ZK-proof based systems (for production).
 */
export interface Auditor {
  /**
   * Create a proof for an envelope action.
   *
   * @param envelope - The envelope to create proof for
   * @param action - The action being performed (e.g., "send", "receive")
   * @returns An AuditProof instance
   */
  createProof(envelope: EnvelopeAuditable, action: string): AuditProof;

  /**
   * Verify that a proof was made for an envelope.
   *
   * @param envelope - The envelope the proof should match
   * @param proof - The proof to verify
   * @returns True if proof is valid, false otherwise
   */
  verifyProof(envelope: EnvelopeAuditable, proof: AuditProof): boolean;

  /**
   * Record an audit event.
   *
   * @param envelope - The envelope being audited
   * @param action - The action being performed
   * @param proof - Optional proof to attach to the record
   * @returns The created AuditRecord
   */
  record(envelope: EnvelopeAuditable, action: string, proof?: AuditProof): AuditRecord;

  /**
   * Query audit records for a specific envelope.
   *
   * @param envelope_id - The message_id of the envelope to query
   * @returns List of AuditRecords for this envelope
   */
  query(envelope_id: string): AuditRecord[];
}

/**
 * Generate a UUIDv4 string.
 */
function uuidv4(): string {
  if (typeof (crypto as any).randomUUID === 'function') {
    return (crypto as any).randomUUID();
  }
  // Fallback RFC4122 v4
  const buf = crypto.randomBytes(16);
  buf[6] = (buf[6] & 0x0f) | 0x40;
  buf[8] = (buf[8] & 0x3f) | 0x80;
  const hex = [...buf].map(b => b.toString(16).padStart(2, '0'));
  return (
    hex.slice(0, 4).join('') + '-' +
    hex.slice(4, 6).join('') + '-' +
    hex.slice(6, 8).join('') + '-' +
    hex.slice(8, 10).join('') + '-' +
    hex.slice(10, 16).join('')
  );
}

// Every envelope field that travels on the wire, in proof order, except
// timestamp and payload, which follow. `state` is left out because it changes
// while the message is being handled.
const coveredFields = [
  ['message_id', 'text'],
  ['idempotency_token', 'text'],
  ['producer_id', 'text'],
  ['correlation_id', 'text'],
  ['parent_correlation_id', 'text'],
  ['sequence_number', 'integer'],
  ['retry_count', 'integer'],
  ['message_type', 'integer'],
  ['content_type', 'text'],
  ['content_length', 'integer'],
  ['repo_id', 'text'],
  ['worktree_id', 'text'],
  ['hlc_timestamp', 'text'],
  ['ttl_ms', 'integer'],
] as const;
const knownFields = new Set<string>([
  ...coveredFields.map(([name]) => name),
  'timestamp', 'payload',
  // Known, but not covered.
  'state', 'audit_proof', 'audit_policy_id', 'effective_policy_id',
]);

/** Join parts with their lengths, so that no two part lists look the same. */
function frame(parts: (string | Uint8Array)[]): Buffer {
  return Buffer.concat(parts.flatMap((part) => {
    const data = typeof part === 'string' ? Buffer.from(part, 'utf-8') : part;
    const length = Buffer.alloc(8);
    length.writeBigUInt64BE(BigInt(data.length));
    return [length, data];
  }));
}

function integer(value: unknown): string {
  if (typeof value === 'number' && !Number.isSafeInteger(value)) {
    throw new RangeError(`envelope integer ${value} is not exact; pass it as a string`);
  }
  // BigInt also reads hexadecimal and blank text, which other SDKs refuse.
  if (typeof value === 'string' && !/^(-?\d+)?$/.test(value)) {
    throw new RangeError(`envelope integer ${JSON.stringify(value)} is not decimal text`);
  }
  return BigInt((value ?? 0) as string | number | bigint).toString();
}

/** Received envelopes carry the enum name instead of its number. */
function messageType(value: unknown): unknown {
  if (typeof value !== 'string' || /^\d+$/.test(value)) return value;
  if (value === 'MESSAGE_TYPE_UNSPECIFIED') return 0;
  const number = MessageType[value as keyof typeof MessageType];
  if (number === undefined) throw new Error(`unknown message type ${value}`);
  return number;
}

function envelopeDigest(envelope: EnvelopeAuditable): Buffer {
  const unknown = Object.keys(envelope).filter((name) => !knownFields.has(name));
  if (unknown.length > 0) {
    throw new Error(`an audit proof cannot cover envelope fields ${unknown.join(', ')}`);
  }
  const fields = coveredFields.map(([name, kind]) => {
    const value = name === 'message_type' ? messageType(envelope[name]) : envelope[name];
    return kind === 'integer' ? integer(value) : String(value ?? '');
  });
  const timestamp = envelope.timestamp;
  const time = timestamp ? [integer(timestamp.seconds), integer(timestamp.nanos)] : ['', ''];
  const parts = ['sw4rm-envelope-v1', ...fields, ...time, envelope.payload ?? ''];
  return crypto.createHash('sha256').update(frame(parts)).digest();
}

/**
 * Hash the wire fields of an envelope, except its delivery `state`.
 *
 * Throws if the object has a field that is not part of an envelope, because
 * leaving it out silently would give false assurance.
 *
 * @param envelope - The envelope to hash
 * @returns Hex-encoded SHA-256 hash
 */
export function computeEnvelopeHash(envelope: EnvelopeAuditable): string {
  return envelopeDigest(envelope).toString('hex');
}

type ProofDetails = Omit<AuditProof, 'proof_data'>;

function proofData(envelope: EnvelopeAuditable, proof: ProofDetails, key?: Uint8Array): Buffer {
  const message = frame([
    'sw4rm-audit-proof-v1',
    envelopeDigest(envelope),
    proof.proof_id,
    proof.actor_id ?? '',
    proof.action ?? '',
    proof.created_at,
  ]);
  if (key === undefined) return crypto.createHash('sha256').update(message).digest();
  requireKey(key);
  return crypto.createHmac('sha256', key).update(message).digest();
}

function requireKey(key: Uint8Array): void {
  if (!(key instanceof Uint8Array) || key.length === 0) {
    throw new Error('an audit proof key must be non-empty bytes');
  }
}

function createProof(
  envelope: EnvelopeAuditable, actor_id: string, action: string, key?: Uint8Array,
): AuditProof {
  const proof = {
    proof_id: uuidv4(),
    proof_type: key === undefined ? 'simple_hash' : 'hmac_sha256',
    created_at: nowHlcStub(),
    verified: false,
    actor_id,
    action,
  };
  return { ...proof, proof_data: new Uint8Array(proofData(envelope, proof, key)) };
}

function matches(
  envelope: EnvelopeAuditable, proof: AuditProof, type: string, key?: Uint8Array,
): boolean {
  if (proof.proof_type !== type) return false;
  const expected = proofData(envelope, proof, key);
  return proof.proof_data.length === expected.length
    && crypto.timingSafeEqual(proof.proof_data, expected);
}

/**
 * Record that `actor_id` performed `action` on this exact envelope.
 *
 * The proof is a plain hash. It shows that the envelope, actor, action or time
 * was changed by accident or mixed up, but anyone who can change them can also
 * make a new proof. Use {@link createKeyedProof} to prevent that. Any SDK can
 * check the result.
 */
export function createSimpleProof(
  envelope: EnvelopeAuditable, actor_id: string, action = '',
): AuditProof {
  return createProof(envelope, actor_id, action);
}

/**
 * Like {@link createSimpleProof}, but only holders of `key` can make one.
 *
 * Every holder can, so a shared key does not show which of them did. Use a
 * random key of at least 32 bytes.
 */
export function createKeyedProof(
  envelope: EnvelopeAuditable, actor_id: string, action: string, key: Uint8Array,
): AuditProof {
  requireKey(key);
  return createProof(envelope, actor_id, action, key);
}

/**
 * Check that a simple proof matches this envelope and its own details.
 *
 * A no-op proof proves nothing and is rejected. So is a keyed proof, which
 * needs {@link verifyKeyedProof}.
 */
export function verifyAuditProof(envelope: EnvelopeAuditable, proof: AuditProof): boolean {
  return matches(envelope, proof, 'simple_hash');
}

/**
 * Check that a holder of `key` made this proof for this envelope.
 *
 * A simple proof is rejected, so nobody can swap one in for a keyed proof.
 */
export function verifyKeyedProof(
  envelope: EnvelopeAuditable, proof: AuditProof, key: Uint8Array,
): boolean {
  requireKey(key);
  return matches(envelope, proof, 'hmac_sha256', key);
}

/**
 * No-op auditor that does nothing.
 *
 * Useful for development and when audit trail is not required.
 */
export class NoOpAuditor implements Auditor {
  /**
   * Create a minimal no-op proof.
   *
   * @param envelope - The envelope (ignored)
   * @param action - The action (ignored)
   * @returns A minimal no-op proof
   */
  createProof(_envelope: EnvelopeAuditable, _action: string): AuditProof {
    return {
      proof_id: uuidv4(),
      proof_type: 'noop',
      proof_data: new Uint8Array(0),
      created_at: nowHlcStub(),
      verified: true,
    };
  }

  /**
   * Always returns true for no-op proofs.
   *
   * @param envelope - The envelope (ignored)
   * @param proof - The proof (ignored)
   * @returns Always true
   */
  verifyProof(_envelope: EnvelopeAuditable, _proof: AuditProof): boolean {
    return true;
  }

  /**
   * Create a minimal audit record without storing it.
   *
   * @param envelope - The envelope being audited
   * @param action - The action being performed
   * @param proof - Optional proof to attach
   * @returns A minimal audit record
   */
  record(envelope: EnvelopeAuditable, action: string, proof?: AuditProof): AuditRecord {
    return {
      record_id: uuidv4(),
      envelope_id: envelope.message_id ?? 'unknown',
      action,
      actor_id: envelope.producer_id ?? 'unknown',
      timestamp: nowHlcStub(),
      proof,
    };
  }

  /**
   * Always returns empty array.
   *
   * @param envelope_id - The envelope ID (ignored)
   * @returns Empty array
   */
  query(_envelope_id: string): AuditRecord[] {
    return [];
  }
}

/**
 * In-memory auditor for testing and development.
 *
 * Stores audit records in memory and supports basic querying. The records are
 * lost when the process ends.
 */
export class InMemoryAuditor implements Auditor {
  private _records: Map<string, AuditRecord[]>;
  private readonly actorId?: string;
  private readonly key?: Uint8Array;

  /**
   * Initialize with empty record storage.
   *
   * `actorId` is the agent using this auditor. It defaults to the producer of
   * each envelope, which is wrong for an agent that received it. With `key` the
   * auditor makes and accepts keyed proofs only; without it anyone can make a
   * valid proof.
   */
  constructor(options: { actorId?: string; key?: Uint8Array } = {}) {
    if (options.key !== undefined) requireKey(options.key);
    this._records = new Map();
    this.actorId = options.actorId;
    this.key = options.key;
  }

  /**
   * Create a keyed proof if the auditor has a key, else a simple one.
   *
   * @param envelope - The envelope to create proof for
   * @param action - The action being performed
   * @returns The proof
   */
  createProof(envelope: EnvelopeAuditable, action: string): AuditProof {
    return createProof(envelope, this.actor(envelope), action, this.key);
  }

  /**
   * Check a proof of the kind this auditor creates.
   *
   * @param envelope - The envelope the proof should match
   * @param proof - The proof to verify
   * @returns True if proof is valid, false otherwise
   */
  verifyProof(envelope: EnvelopeAuditable, proof: AuditProof): boolean {
    return this.key === undefined
      ? verifyAuditProof(envelope, proof)
      : verifyKeyedProof(envelope, proof, this.key);
  }

  private actor(envelope: EnvelopeAuditable): string {
    return this.actorId ?? envelope.producer_id ?? 'unknown';
  }

  /**
   * Create and store an audit record.
   *
   * @param envelope - The envelope being audited
   * @param action - The action being performed
   * @param proof - Optional proof to attach
   * @returns The created audit record
   */
  record(envelope: EnvelopeAuditable, action: string, proof?: AuditProof): AuditRecord {
    const record: AuditRecord = {
      record_id: uuidv4(),
      envelope_id: envelope.message_id ?? 'unknown',
      action,
      actor_id: this.actor(envelope),
      timestamp: nowHlcStub(),
      proof,
    };

    // Store the record
    const envelope_id = record.envelope_id;
    if (!this._records.has(envelope_id)) {
      this._records.set(envelope_id, []);
    }
    this._records.get(envelope_id)!.push(record);

    return record;
  }

  /**
   * Query all audit records for a specific envelope.
   *
   * @param envelope_id - The message_id of the envelope to query
   * @returns List of audit records for this envelope
   */
  query(envelope_id: string): AuditRecord[] {
    return this._records.get(envelope_id) ?? [];
  }

  /**
   * Get all audit records (useful for testing).
   *
   * @returns All audit records across all envelopes
   */
  getAllRecords(): AuditRecord[] {
    const allRecords: AuditRecord[] = [];
    for (const records of this._records.values()) {
      allRecords.push(...records);
    }
    return allRecords;
  }

  /**
   * Clear all stored records (useful for testing).
   */
  clear(): void {
    this._records.clear();
  }
}
