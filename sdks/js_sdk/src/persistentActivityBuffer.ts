// Persistent Activity Buffer with Three-ID model support
// Tracks inbound/outbound envelopes by message_id and records ACK progression.
// Supports deduplication via idempotency_token, workflow linking via correlation_id.

import { existsSync, mkdirSync, readFileSync, unlinkSync } from 'node:fs';
import { dirname } from 'node:path';
import { randomUUID } from 'node:crypto';
import { ActivityJournal } from './internal/activityJournal.js';
import { replaceFileSync } from './internal/files.js';
import {
  EnvelopeState,
  AckStage,
} from './constants/index.js';
import { ErrorCode, BufferFullError } from './internal/errorMapping.js';

export interface EnvelopeRecord {
  message_id: string;
  direction: 'in' | 'out';
  envelope: Record<string, unknown>;
  ts_ms: number;
  ack_stage: number;
  error_code: number;
  ack_note: string;
}

export interface PersistenceBackend {
  load(): { records: Record<string, EnvelopeRecord>; order: string[] };
  save(records: Record<string, EnvelopeRecord>, order: string[]): void;
  /**
   * Store only what changed since the last save. `removed` applies first. A
   * changed record keeps its place in the order unless it was also removed; a
   * new one goes last. Without this method, or when it returns false, the
   * buffer calls `save` with everything instead.
   */
  saveChanges?(changed: EnvelopeRecord[], removed: string[]): boolean;
  clear(): void;
}

/** Raised when an existing activity file cannot be safely restored. */
export class ActivityBufferLoadError extends Error {
  constructor(message: string, options?: { cause?: unknown }) {
    super(message, options);
    this.name = 'ActivityBufferLoadError';
  }
}

const byteFields = ['payload', 'audit_proof'] as const;
// Shared snapshot marker written and read by the Python persistence layer.
const BYTE_FIELDS_MARKER = '_bytes_fields';

function encodeEnvelope(envelope: Record<string, unknown>): Record<string, unknown> {
  const encoded = { ...envelope };
  const marked: string[] = [];
  for (const field of byteFields) {
    const value = encoded[field];
    if (value instanceof Uint8Array) {
      encoded[field] = Buffer.from(value).toString('base64');
      marked.push(field);
    }
  }
  // Write the shared `_bytes_fields` representation so Python round-trips
  // JS snapshots natively (the legacy per-field marker remains only a
  // read-compatibility path).
  if (marked.length > 0) encoded[BYTE_FIELDS_MARKER] = marked;
  return encoded;
}

function decodeEnvelope(envelope: Record<string, unknown>): Record<string, unknown> {
  const decoded = { ...envelope };
  const marked: string[] = [];
  // Shared `_bytes_fields` marker (Python-written snapshots).
  const shared = decoded[BYTE_FIELDS_MARKER];
  if (shared !== undefined) {
    if (!Array.isArray(shared) ||
        !shared.every((field) => typeof field === 'string' &&
                               (byteFields as readonly string[]).includes(field))) {
      throw new Error('invalid envelope byte-field marker');
    }
    marked.push(...shared);
    delete decoded[BYTE_FIELDS_MARKER];
  }
  // Legacy per-field markers remain readable for older JS snapshots.
  for (const field of byteFields) {
    const legacy = `_${field}_is_b64`;
    const marker = decoded[legacy];
    if (marker !== undefined && typeof marker !== 'boolean') {
      throw new Error(`invalid byte marker for ${field}`);
    }
    if (marker === true) marked.push(field);
    delete decoded[legacy];
  }
  for (const field of [...new Set(marked)]) {
    const value = decoded[field];
    if (typeof value !== 'string' || Buffer.from(value, 'base64').toString('base64') !== value) {
      throw new Error(`invalid base64 for ${field}`);
    }
    decoded[field] = Uint8Array.from(Buffer.from(value, 'base64'));
  }
  return decoded;
}

function isObject(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

function parseRecord(messageId: string, record: unknown): EnvelopeRecord {
  if (!isObject(record)) {
    throw new Error(`record ${messageId} must be an object`);
  }
  if (record.message_id !== messageId || !['in', 'out'].includes(record.direction as string)) {
    throw new Error(`record ${messageId} has invalid identity or direction`);
  }
  if (!isObject(record.envelope)) {
    throw new Error(`record ${messageId} has no envelope object`);
  }
  return {
    ...(record as unknown as EnvelopeRecord),
    envelope: decodeEnvelope(record.envelope),
  };
}

function storedRecord(record: EnvelopeRecord): EnvelopeRecord {
  return { ...record, envelope: encodeEnvelope(record.envelope) };
}

function parseSnapshot(data: unknown): {
  records: Record<string, EnvelopeRecord>;
  order: string[];
  generation?: string;
} {
  if (!isObject(data)) throw new Error('top-level value must be an object');
  const { records: rawRecords, order } = data;
  if (!isObject(rawRecords)) throw new Error('records must be an object');
  if (!Array.isArray(order) || !order.every((id) => typeof id === 'string')) {
    throw new Error('order must be an array of message IDs');
  }
  const records: Record<string, EnvelopeRecord> = Object.create(null);
  for (const [messageId, rawRecord] of Object.entries(rawRecords)) {
    records[messageId] = parseRecord(messageId, rawRecord);
  }
  if (new Set(order).size !== order.length || order.length !== Object.keys(records).length ||
      !order.every((id) => Object.hasOwn(records, id))) {
    throw new Error('order and records must contain the same distinct message IDs');
  }
  return {
    records,
    order,
    generation: typeof data.generation === 'string' ? data.generation : undefined,
  };
}

/**
 * JSON file persistence backend.
 *
 * `filePath` holds a full snapshot. Later changes are added to
 * `<filePath>.journal`, so saving an ACK writes one record rather than all of
 * them. Once that log is as large as the snapshot, the next save writes a new
 * snapshot. Move or copy the two files together.
 */
export class JSONFilePersistence implements PersistenceBackend {
  private readonly journal: ActivityJournal;

  constructor(private filePath: string = 'sw4rm_activity.json') {
    this.journal = new ActivityJournal(`${filePath}.journal`);
  }

  load(): { records: Record<string, EnvelopeRecord>; order: string[] } {
    if (!existsSync(this.filePath)) {
      return { records: {}, order: [] };
    }
    try {
      const text = readFileSync(this.filePath, 'utf-8');
      const { records, order, generation } = parseSnapshot(JSON.parse(text));
      const current = new Map(order.map((id) => [id, records[id]]));
      for (const { remove, put } of this.journal.replay(generation, text.length)) {
        for (const id of remove) current.delete(id);
        for (const stored of put) {
          const id = isObject(stored) ? String(stored.message_id) : '';
          current.set(id, parseRecord(id, stored));
        }
      }
      return {
        records: Object.assign(Object.create(null), Object.fromEntries(current)),
        order: [...current.keys()],
      };
    } catch (error) {
      this.journal.stop();
      throw new ActivityBufferLoadError(
        `Activity buffer persistence file is corrupted: ${this.filePath}: ${error instanceof Error ? error.message : String(error)}`,
        { cause: error },
      );
    }
  }

  save(records: Record<string, EnvelopeRecord>, order: string[]): void {
    const dir = dirname(this.filePath);
    if (dir && !existsSync(dir)) {
      mkdirSync(dir, { recursive: true });
    }
    const serializableRecords: Record<string, EnvelopeRecord> = {};
    for (const [messageId, record] of Object.entries(records)) {
      serializableRecords[messageId] = storedRecord(record);
    }
    const tempPath = `${this.filePath}.tmp`;
    const generation = randomUUID();
    const snapshot = { records: serializableRecords, order, version: '1.0', generation };
    const text = JSON.stringify(snapshot, null, 2);
    this.journal.stop();
    replaceFileSync(tempPath, this.filePath, text);
    this.journal.clear();
    this.journal.start(generation, text.length);
  }

  /** Durably log the changes. Returns false if a full save is due. */
  saveChanges(changed: EnvelopeRecord[], removed: string[]): boolean {
    if (!existsSync(this.filePath)) return false;
    return this.journal.append({ remove: removed, put: changed.map(storedRecord) });
  }

  clear(): void {
    if (existsSync(this.filePath)) {
      unlinkSync(this.filePath);
    }
    this.journal.clear();
  }
}

/** Whether a record needs no further ACK activity. */
function isFinished(record: EnvelopeRecord): boolean {
  return (
    record.ack_stage === AckStage.FULFILLED ||
    record.ack_stage === AckStage.REJECTED ||
    record.ack_stage === AckStage.FAILED ||
    record.ack_stage === AckStage.TIMED_OUT
  );
}

/**
 * Persistent Activity Buffer with Three-ID model support.
 *
 * Tracks inbound/outbound envelopes by message_id and records ACK progression.
 * Supports multiple persistence backends (JSON file, etc.) and provides
 * reconciliation on startup to restore previous state.
 *
 * A save stores only the records changed since the last one, if the backend
 * supports it. Change records through this class: an edit made directly to a
 * returned record is not noticed.
 *
 * When the buffer is full, new records are REJECTED with BufferFullError
 * per spec compliance (not silently pruned).
 *
 * With `evictFinished: true` a full buffer first drops its oldest finished
 * records (fulfilled, rejected, failed or timed out). Unfinished records are
 * never dropped. Dropping a record also forgets its idempotency token, so size
 * the buffer to cover the deduplication window.
 */
export class PersistentActivityBuffer {
  private byId: Map<string, EnvelopeRecord> = new Map();
  private byIdempotencyToken: Map<string, string> = new Map(); // token -> message_id
  private order: string[] = [];
  private maxItems: number;
  private persistence: PersistenceBackend;
  private dedupWindowS: number;
  // What the next save has to store.
  private changed = new Set<string>();
  private removed = new Set<string>();
  private saveAll = false; // the stored state does not match ours
  private loadFailureMode: 'raise' | 'empty';
  private evictFinished: boolean;

  constructor(opts?: {
    maxItems?: number;
    persistence?: PersistenceBackend;
    dedupWindowS?: number;
    loadFailureMode?: 'raise' | 'empty';
    evictFinished?: boolean;
  }) {
    this.evictFinished = opts?.evictFinished ?? false;
    this.maxItems = opts?.maxItems ?? 10000;
    this.persistence = opts?.persistence ?? new JSONFilePersistence();
    this.dedupWindowS = opts?.dedupWindowS ?? 3600;
    this.loadFailureMode = opts?.loadFailureMode ?? 'raise';
    if (this.loadFailureMode !== 'raise' && this.loadFailureMode !== 'empty') {
      throw new TypeError("loadFailureMode must be 'raise' or 'empty'");
    }
    this.loadFromPersistence();
  }

  private loadFromPersistence(): void {
    try {
      const { records, order } = this.persistence.load();
      this.byId = new Map(Object.entries(records));
      this.order = order.filter((messageId) => this.byId.has(messageId));

      // Rebuild idempotency token index
      for (const [mid, rec] of this.byId) {
        const token = (rec.envelope as any)?.idempotency_token;
        if (token) {
          this.byIdempotencyToken.set(token, mid);
        }
      }
      if (this.evictFinished) this.dropFinishedUntil(this.maxItems);
    } catch (error) {
      // Only a classified corrupt-file error may opt into degraded startup;
      // backend availability/configuration failures must remain visible.
      if (!(error instanceof ActivityBufferLoadError)) throw error;
      if (this.loadFailureMode !== 'empty') throw error;
      console.error(
        '[ActivityBuffer] CORRUPTED persistence; starting DEGRADED with an empty buffer — recovery state was not restored',
        error,
      );
      this.byId = new Map();
      this.byIdempotencyToken = new Map();
      this.order = [];
      this.saveAll = true;
    }
  }

  private saveToPersistence(): void {
    if (this.changed.size === 0 && this.removed.size === 0) return;
    const changed = [...this.changed].map((mid) => this.byId.get(mid)!);
    if (this.saveAll || !this.persistence.saveChanges?.(changed, [...this.removed])) {
      this.persistence.save(Object.fromEntries(this.byId), this.order);
      this.saveAll = false;
    }
    this.changed.clear();
    this.removed.clear();
  }

  /** Drop the oldest finished records until at most `limit` records remain. */
  private dropFinishedUntil(limit: number): void {
    let excess = this.byId.size - limit;
    if (excess <= 0) return;
    this.order = this.order.filter((mid) => {
      const rec = this.byId.get(mid);
      if (excess <= 0 || !rec || !isFinished(rec)) return true;
      excess -= 1;
      this.byId.delete(mid);
      const token = rec.envelope.idempotency_token;
      if (typeof token === 'string' && this.byIdempotencyToken.get(token) === mid) {
        this.byIdempotencyToken.delete(token);
      }
      this.changed.delete(mid);
      this.removed.add(mid);
      return false;
    });
  }

  private checkCapacity(): void {
    if (this.evictFinished) this.dropFinishedUntil(this.maxItems - 1);
    if (this.byId.size >= this.maxItems) {
      throw new BufferFullError(
        `Activity buffer is full (max ${this.maxItems} items). Reject per spec.`,
        ErrorCode.BUFFER_FULL
      );
    }
  }

  private cleanupExpiredDedupEntries(): void {
    const nowMs = Date.now();
    const windowMs = this.dedupWindowS * 1000;
    const expired: string[] = [];

    for (const [token, mid] of this.byIdempotencyToken) {
      const rec = this.byId.get(mid);
      if (rec && (nowMs - rec.ts_ms) > windowMs) {
        expired.push(token);
      }
    }

    for (const token of expired) {
      this.byIdempotencyToken.delete(token);
    }
  }

  /**
   * Record an incoming envelope. Throws BufferFullError if buffer is at capacity.
   */
  recordIncoming(envelope: Record<string, unknown>): EnvelopeRecord {
    const mid = String(envelope.message_id ?? '');
    if (!this.byId.has(mid)) {
      this.checkCapacity();
      this.order.push(mid);
    }
    const rec: EnvelopeRecord = {
      message_id: mid,
      direction: 'in',
      envelope,
      ts_ms: Date.now(),
      ack_stage: AckStage.ACK_STAGE_UNSPECIFIED,
      error_code: ErrorCode.ERROR_CODE_UNSPECIFIED,
      ack_note: '',
    };

    this.byId.set(mid, rec);

    const token = (envelope as any).idempotency_token;
    if (token) {
      this.byIdempotencyToken.set(token, mid);
    }

    this.cleanupExpiredDedupEntries();
    this.changed.add(mid);
    return rec;
  }

  /**
   * Record an outgoing envelope. Throws BufferFullError if buffer is at capacity.
   */
  recordOutgoing(envelope: Record<string, unknown>): EnvelopeRecord {
    const mid = String(envelope.message_id ?? '');
    if (!this.byId.has(mid)) {
      this.checkCapacity();
      this.order.push(mid);
    }
    const rec: EnvelopeRecord = {
      message_id: mid,
      direction: 'out',
      envelope,
      ts_ms: Date.now(),
      ack_stage: AckStage.ACK_STAGE_UNSPECIFIED,
      error_code: ErrorCode.ERROR_CODE_UNSPECIFIED,
      ack_note: '',
    };

    this.byId.set(mid, rec);

    const token = (envelope as any).idempotency_token;
    if (token) {
      this.byIdempotencyToken.set(token, mid);
    }

    this.cleanupExpiredDedupEntries();
    this.changed.add(mid);
    return rec;
  }

  /**
   * Process an ACK for a previously recorded message.
   */
  ack(ackMsg: {
    ack_for_message_id: string;
    ack_stage?: number;
    error_code?: number;
    note?: string;
  }): EnvelopeRecord | undefined {
    const target = String(ackMsg.ack_for_message_id);
    const rec = this.byId.get(target);
    if (rec) {
      rec.ack_stage = ackMsg.ack_stage ?? AckStage.ACK_STAGE_UNSPECIFIED;
      rec.error_code = ackMsg.error_code ?? ErrorCode.ERROR_CODE_UNSPECIFIED;
      rec.ack_note = ackMsg.note ?? '';
      this.changed.add(target);
    }
    return rec;
  }

  /** Get record by message ID. */
  get(messageId: string): EnvelopeRecord | undefined {
    return this.byId.get(messageId);
  }

  /** Get record by idempotency token (for deduplication). */
  getByIdempotencyToken(token: string): EnvelopeRecord | undefined {
    this.cleanupExpiredDedupEntries();
    const mid = this.byIdempotencyToken.get(token);
    if (mid) return this.byId.get(mid);
    return undefined;
  }

  /** Get all un-ACKed records. */
  unacked(): EnvelopeRecord[] {
    return [...this.byId.values()].filter(
      (r) =>
        r.ack_stage === AckStage.ACK_STAGE_UNSPECIFIED ||
        r.ack_stage === AckStage.RECEIVED ||
        r.ack_stage === AckStage.READ
    );
  }

  /** Get N most recent records. */
  recent(n = 50): EnvelopeRecord[] {
    const ids = this.order.slice(-n);
    return ids.map((id) => this.byId.get(id)).filter(Boolean) as EnvelopeRecord[];
  }

  /** Update envelope state for a message. */
  updateState(messageId: string, newState: EnvelopeState): EnvelopeRecord | undefined {
    const rec = this.byId.get(messageId);
    if (rec) {
      (rec.envelope as any).state = newState;
      this.changed.add(messageId);
    }
    return rec;
  }

  /** Return unacked outgoing messages for reconciliation. */
  reconcile(): EnvelopeRecord[] {
    return this.unacked().filter((r) => r.direction === 'out');
  }

  /** Save every change so far. Returns once the backend has stored it. */
  flush(): void {
    this.saveToPersistence();
  }

  /** Clear all records. */
  clear(): void {
    this.byId.clear();
    this.byIdempotencyToken.clear();
    this.order = [];
    this.persistence.clear();
    this.changed.clear();
    this.removed.clear();
  }

  /** Get the count of records. */
  get size(): number {
    return this.byId.size;
  }
}
