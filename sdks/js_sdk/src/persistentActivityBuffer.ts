// Persistent Activity Buffer with Three-ID model support
// Tracks inbound/outbound envelopes by message_id and records ACK progression.
// Supports deduplication via idempotency_token, workflow linking via correlation_id.

import { existsSync, mkdirSync, renameSync, unlinkSync } from 'node:fs';
import { dirname } from 'node:path';
import { randomUUID } from 'node:crypto';
import { ActivityJournal } from './internal/activityJournal.js';
import { finishLoading, lockFile } from './internal/fileLock.js';
import { readFileIfPresentSync, replaceFileSync } from './internal/files.js';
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
  /** Keep damaged data under another name before starting empty. Returns the new names. */
  setAside?(): string[];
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

/**
 * Bytes as release 0.6.0 stored them, `{"0":104,"1":105}`, or as JSON shows a
 * Buffer. Anything else is returned as it is.
 */
function bytesFromPlainJson(value: unknown): unknown {
  if (!isObject(value)) return value;
  const isBuffer = value.type === 'Buffer' && Array.isArray(value.data);
  const numbers = isBuffer ? (value.data as unknown[]) : Object.values(value);
  const inOrder = isBuffer || Object.keys(value).every((key, index) => key === String(index));
  const areBytes = numbers.every((n) => Number.isInteger(n) && (n as number) >= 0 && (n as number) < 256);
  return inOrder && areBytes ? Uint8Array.from(numbers as number[]) : value;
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
  for (const field of byteFields) {
    if (!marked.includes(field) && field in decoded) {
      decoded[field] = bytesFromPlainJson(decoded[field]);
    }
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

const recordDefaults = { ts_ms: 0, ack_stage: 0, error_code: 0, ack_note: '' };
const recordFields = new Set(['message_id', 'direction', 'envelope', ...Object.keys(recordDefaults)]);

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
  for (const field of Object.keys(record)) {
    if (!recordFields.has(field)) throw new Error(`record ${messageId} has an unknown field ${field}`);
  }
  for (const [field, initial] of Object.entries(recordDefaults)) {
    const value = record[field] ?? initial;
    const valid = typeof initial === 'string'
      ? typeof value === 'string'
      : Number.isInteger(value) && (value as number) >= 0;
    if (!valid) {
      throw new Error(`record ${messageId} has an invalid ${field}`);
    }
  }
  return {
    ...recordDefaults,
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
  follows?: unknown;
} {
  if (!isObject(data)) throw new Error('top-level value must be an object');
  const { records: rawRecords, order: rawOrder, version, generation, follows, ...others } = data;
  // An unknown version or field means a newer release, whose data would be lost.
  if (version !== undefined && version !== '1.0') {
    throw new Error(`unsupported version ${JSON.stringify(version)}; this release reads 1.0`);
  }
  if (Object.keys(others).length > 0) {
    throw new Error(`unknown fields ${Object.keys(others).join(', ')}`);
  }
  if (!isObject(rawRecords)) throw new Error('records must be an object');
  if (!Array.isArray(rawOrder) || !rawOrder.every((id) => typeof id === 'string')) {
    throw new Error('order must be an array of message IDs');
  }
  // Older releases listed a message again each time it was redelivered. Keep
  // the latest place.
  const order = [...new Set<string>([...rawOrder].reverse())].reverse();
  const records: Record<string, EnvelopeRecord> = Object.create(null);
  for (const [messageId, rawRecord] of Object.entries(rawRecords)) {
    records[messageId] = parseRecord(messageId, rawRecord);
  }
  if (order.length !== Object.keys(records).length ||
      !order.every((id) => Object.hasOwn(records, id))) {
    throw new Error('order and records must contain the same message IDs');
  }
  return {
    records,
    order,
    generation: typeof generation === 'string' ? generation : undefined,
    // Releases up to 0.6.0 stored neither, and had no log.
    follows: generation === undefined ? follows ?? null : follows,
  };
}

/** Not the name that the other SDKs use, because each agent keeps its own data. */
function defaultActivityFile(): string {
  const file = 'sw4rm_activity_js.json';
  const before = 'sw4rm_activity.json';
  if (existsSync(before) && !existsSync(file)) {
    console.warn(
      `[ActivityBuffer] The default activity file is now ${file}. ${before} is not read. ` +
        `If a JavaScript agent wrote it with SDK 0.6.0, rename it to ${file} to keep its records.`,
    );
  }
  return file;
}

/**
 * JSON file persistence backend.
 *
 * `filePath` holds a full snapshot. Later changes are added to
 * `<filePath>.journal`, so saving an ACK writes one record rather than all of
 * them. Once that log is as large as the snapshot, the next save writes a new
 * snapshot. Move or copy the two files together.
 *
 * One buffer writes a file at a time. On Linux and Windows a second process gets
 * an error until the first one ends. A buffer that could not load the file does not
 * keep it. Within a process a newer buffer takes the file over, and saving through the
 * older one throws. Processes in different containers do not see each other.
 */
export class JSONFilePersistence implements PersistenceBackend {
  private readonly journal: ActivityJournal;

  private loaded = false;

  constructor(private filePath: string = defaultActivityFile()) {
    this.journal = new ActivityJournal(`${filePath}.journal`, filePath);
  }

  /** Become the only writer, or, with `renew`, check that this still is. */
  private own(renew: boolean): void {
    if (!lockFile(this.filePath, this, renew && this.loaded)) {
      throw new Error(
        `Activity file ${this.filePath} is in use by another buffer or process. Use another file.`,
      );
    }
    if (renew) finishLoading(this, true); // Whoever writes the file has it for good.
    this.loaded = true;
  }

  load(): { records: Record<string, EnvelopeRecord>; order: string[] } {
    if (existsSync(dirname(this.filePath))) {
      this.own(false);
    }
    this.loaded = true; // Without a directory there is nothing to lock yet.
    this.journal.stop();
    // Reading happens outside the `try`: a file that cannot be read is not
    // corrupt, and starting without its records would be wrong.
    const text = readFileIfPresentSync(this.filePath);
    const log = this.journal.read();
    if (text === undefined) {
      if (log === '') return { records: {}, order: [] };
      throw new ActivityBufferLoadError(
        `Activity file ${this.filePath} is missing, but its log ${this.filePath}.journal is there`,
      );
    }
    try {
      const { records, order, generation, follows } = parseSnapshot(JSON.parse(text));
      const current = new Map(order.map((id) => [id, records[id]]));
      for (const { remove, put } of this.journal.replay(log, generation, follows, text.length)) {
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
    this.own(true);
    const serializableRecords = Object.fromEntries(
      Object.entries(records).map(([messageId, record]) => [messageId, storedRecord(record)]),
    );
    const generation = randomUUID();
    const follows = this.journal.generationOnDisk();
    const snapshot = { records: serializableRecords, order, version: '1.0', generation, follows };
    const text = JSON.stringify(snapshot, null, 2);
    this.journal.stop();
    replaceFileSync(this.filePath, text);
    this.journal.clear();
    this.journal.start(generation, text.length);
  }

  /** Durably log the changes. Returns false if a full save is due. */
  saveChanges(changed: EnvelopeRecord[], removed: string[]): boolean {
    if (!existsSync(this.filePath)) return false;
    this.own(true);
    return this.journal.append({ remove: removed, put: changed.map(storedRecord) });
  }

  clear(): void {
    if (existsSync(this.filePath)) {
      this.own(true);
      // The log goes first: without its snapshot it would count as damage.
      this.journal.clear();
      unlinkSync(this.filePath);
    }
    this.journal.clear();
  }

  setAside(): string[] {
    const suffix = `damaged-${new Date().toISOString().replace(/\D/g, '')}-${process.pid}`;
    this.journal.stop();
    return [this.filePath, `${this.filePath}.journal`].filter(existsSync).map((file) => {
      const kept = `${file}.${suffix}`;
      renameSync(file, kept);
      return kept;
    });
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
 * A full buffer refuses every new record with BufferFullError. With
 * `evictFinished: true` it first drops its oldest finished records (fulfilled,
 * rejected, failed or timed out) to make room. Unfinished records are never
 * dropped: when only those are left, a new record is refused all the same.
 * Dropping a record also forgets its idempotency token, so size the buffer to
 * cover the deduplication window.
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
    if (typeof this.persistence.load !== 'function') {
      throw new TypeError(
        'persistence must have synchronous load, save and clear methods',
      );
    }
    this.loadFailureMode = opts?.loadFailureMode ?? 'raise';
    if (this.loadFailureMode !== 'raise' && this.loadFailureMode !== 'empty') {
      throw new TypeError("loadFailureMode must be 'raise' or 'empty'");
    }
    try {
      this.loadFromPersistence();
      finishLoading(this.persistence, true);
    } catch (error) {
      finishLoading(this.persistence, false); // Another process or an older buffer may use the file.
      throw error;
    }
  }

  private loadFromPersistence(): void {
    try {
      const { records, order } = this.persistence.load();
      this.byId = new Map(Object.entries(records));
      this.order = order.filter((messageId) => this.byId.has(messageId));

      // Rebuild idempotency token index
      for (const mid of this.order) this.claimToken(this.byId.get(mid)!);
    } catch (error) {
      // Only a classified corrupt-file error may opt into degraded startup;
      // backend availability/configuration failures must remain visible.
      if (!(error instanceof ActivityBufferLoadError)) throw error;
      if (this.loadFailureMode !== 'empty') throw error;
      const kept = this.persistence.setAside?.() ?? [];
      console.error(
        '[ActivityBuffer] CORRUPTED persistence; starting DEGRADED with an empty buffer — recovery state was not restored'
        + (kept.length > 0 ? `; the damaged data is in ${kept.join(' and ')}` : ''),
        error,
      );
      this.byId = new Map();
      this.byIdempotencyToken = new Map();
      this.order = [];
      this.saveAll = true;
    }
  }

  private saveToPersistence(): void {
    if (!this.saveAll && this.changed.size === 0 && this.removed.size === 0) return;
    const changed = [...this.changed].map((mid) => this.byId.get(mid)!);
    if (this.saveAll || !this.persistence.saveChanges?.(changed, [...this.removed])) {
      this.persistence.save(Object.fromEntries(this.byId), this.order);
      this.saveAll = false;
    }
    this.changed.clear();
    this.removed.clear();
  }

  private forgetToken(rec: EnvelopeRecord): void {
    const token = rec.envelope.idempotency_token;
    if (typeof token === 'string' && this.byIdempotencyToken.get(token) === rec.message_id) {
      this.byIdempotencyToken.delete(token);
    }
  }

  /**
   * Point the record's idempotency token at it, unless an earlier attempt with
   * the same token succeeded or is still going on.
   */
  private claimToken(rec: EnvelopeRecord): void {
    const token = rec.envelope.idempotency_token;
    if (typeof token !== 'string' || token === '') return;
    const holderId = this.byIdempotencyToken.get(token);
    const holder = holderId === undefined ? undefined : this.byId.get(holderId);
    const done = rec.ack_stage === AckStage.FULFILLED;
    const replaces = !holder || holder === rec || (
      holder.ack_stage !== AckStage.FULFILLED && (done || isFinished(holder))
    );
    if (replaces) this.byIdempotencyToken.set(token, rec.message_id);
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
      this.forgetToken(rec);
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

  private record(direction: 'in' | 'out', envelope: Record<string, unknown>): EnvelopeRecord {
    const mid = String(envelope.message_id ?? '');
    const previous = this.byId.get(mid);
    const repeated = previous?.direction === direction ? previous : undefined;
    // Delivered again after it was finished: the outcome stays.
    if (repeated && isFinished(repeated)) return repeated;
    if (previous) {
      this.forgetToken(previous);
    } else {
      this.checkCapacity();
      this.order.push(mid);
    }
    const rec: EnvelopeRecord = {
      message_id: mid,
      direction,
      envelope,
      ts_ms: Date.now(),
      ack_stage: repeated?.ack_stage ?? AckStage.ACK_STAGE_UNSPECIFIED,
      error_code: ErrorCode.ERROR_CODE_UNSPECIFIED,
      ack_note: repeated?.ack_note ?? '',
    };

    this.byId.set(mid, rec);

    this.cleanupExpiredDedupEntries();
    this.claimToken(rec);
    this.changed.add(mid);
    return rec;
  }

  /**
   * Record an incoming envelope. Throws BufferFullError if buffer is at capacity.
   *
   * A message that is already finished keeps its record, which is returned.
   */
  recordIncoming(envelope: Record<string, unknown>): EnvelopeRecord {
    return this.record('in', envelope);
  }

  /**
   * Record an outgoing envelope. Throws BufferFullError if buffer is at capacity.
   */
  recordOutgoing(envelope: Record<string, unknown>): EnvelopeRecord {
    return this.record('out', envelope);
  }

  /**
   * Process an ACK for a previously recorded message.
   *
   * The first final stage stays and a stage never goes back; a later ACK that
   * would change that, or one with an unknown stage, is logged and ignored.
   */
  ack(ackMsg: {
    ack_for_message_id: string;
    ack_stage?: number;
    error_code?: number;
    note?: string;
  }): EnvelopeRecord | undefined {
    const target = String(ackMsg.ack_for_message_id);
    const rec = this.byId.get(target);
    const stage = ackMsg.ack_stage ?? AckStage.ACK_STAGE_UNSPECIFIED;
    if (rec && this.advance(rec, stage)) {
      rec.error_code = ackMsg.error_code ?? ErrorCode.ERROR_CODE_UNSPECIFIED;
      rec.ack_note = ackMsg.note ?? '';
    }
    return rec;
  }

  /** Move a record on to `stage`. Returns false if that would undo progress. */
  private advance(rec: EnvelopeRecord, stage: number): boolean {
    const known = stage !== AckStage.ACK_STAGE_UNSPECIFIED && AckStage[stage] !== undefined;
    if (!known || isFinished(rec) || (stage < rec.ack_stage && AckStage[rec.ack_stage] !== undefined)) {
      if (stage !== rec.ack_stage) {
        console.warn(
          `[ActivityBuffer] ignored ACK stage ${AckStage[stage] ?? stage} for ` +
          `${JSON.stringify(rec.message_id)}, which is ${AckStage[rec.ack_stage] ?? rec.ack_stage}`,
        );
      }
      return false;
    }
    rec.ack_stage = stage;
    // The two enums list the same stages, but SENT comes first in EnvelopeState.
    rec.envelope.state = stage + 1;
    this.claimToken(rec);
    this.changed.add(rec.message_id);
    return true;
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

  /** Get all records whose final stage is not known yet. */
  unacked(): EnvelopeRecord[] {
    return [...this.byId.values()].filter((r) => !isFinished(r));
  }

  /** Get N most recent records. */
  recent(n = 50): EnvelopeRecord[] {
    const ids = this.order.slice(-n);
    return ids.map((id) => this.byId.get(id)).filter(Boolean) as EnvelopeRecord[];
  }

  /** Update envelope state for a message, and its ACK stage. Follows the rules of {@link ack}. */
  updateState(messageId: string, newState: EnvelopeState): EnvelopeRecord | undefined {
    const rec = this.byId.get(messageId);
    if (rec && newState >= EnvelopeState.RECEIVED) {
      this.advance(rec, newState - 1);
    } else if (rec && rec.ack_stage === AckStage.ACK_STAGE_UNSPECIFIED) {
      rec.envelope.state = newState;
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
    this.saveAll = false;
  }

  /** Get the count of records. */
  get size(): number {
    return this.byId.size;
  }
}
