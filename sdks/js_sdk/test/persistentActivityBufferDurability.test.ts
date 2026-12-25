import { afterEach, describe, expect, it, vi } from 'vitest';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import {
  ActivityBufferLoadError,
  JSONFilePersistence,
  PersistentActivityBuffer,
} from '../src/persistentActivityBuffer.js';

const tempDirs: string[] = [];
function tempFile(): string {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'sw4rm-js-buffer-'));
  tempDirs.push(dir);
  return path.join(dir, 'activity.json');
}

afterEach(() => {
  for (const dir of tempDirs.splice(0)) fs.rmSync(dir, { recursive: true, force: true });
});

describe('PersistentActivityBuffer durability', () => {
  it.each(['recordIncoming', 'recordOutgoing'] as const)('restores retries without duplicate ordering through %s', (method) => {
    const file = tempFile();
    const buffer = new PersistentActivityBuffer({ persistence: new JSONFilePersistence(file), maxItems: 1 });
    buffer[method]({ message_id: 'm1', payload: 'first' });
    buffer[method]({ message_id: 'm1', payload: 'retry' });
    buffer.flush();
    const restored = new PersistentActivityBuffer({ persistence: new JSONFilePersistence(file), maxItems: 1 });
    expect(restored.size).toBe(1);
    expect(restored.get('m1')?.envelope.payload).toBe('retry');
  });

  it.each([
    {},
    { records: {}, order: ['lost'] },
    { records: { m1: { message_id: 'm1', direction: 'in', envelope: {} } }, order: [] },
    { records: { m1: { message_id: 'm1', direction: 'in', envelope: {} } }, order: ['m1', 'm1', 'lost'] },
    { records: { m1: { message_id: 'wrong', direction: 'in', envelope: {} } }, order: ['m1'] },
    { records: { m1: { message_id: 'm1', direction: 'in', envelope: { payload: '!!!', _payload_is_b64: true } } }, order: ['m1'] },
  ])('rejects structurally damaged snapshots: %j', (snapshot) => {
    const file = tempFile();
    fs.writeFileSync(file, JSON.stringify(snapshot));
    expect(() => new JSONFilePersistence(file).load()).toThrow(ActivityBufferLoadError);
  });

  it('loads an older file that repeats a redelivered message, keeping its latest place', () => {
    const file = tempFile();
    const record = (message_id: string) => ({ message_id, direction: 'in', envelope: {} });
    fs.writeFileSync(file, JSON.stringify({
      records: { a: record('a'), b: record('b'), c: record('c') },
      order: ['a', 'b', 'a', 'c', 'b'],
    }));
    const buffer = new PersistentActivityBuffer({ persistence: new JSONFilePersistence(file) });
    expect(ids(buffer)).toEqual(['a', 'c', 'b']);
  });

  it('round-trips a message called __proto__ through a full save', () => {
    const persistence = new JSONFilePersistence(tempFile());
    const buffer = new PersistentActivityBuffer({ persistence });
    buffer.recordIncoming({ message_id: '__proto__', content_type: 'x' });
    buffer.flush();
    const restored = new PersistentActivityBuffer({ persistence });
    expect(restored.get('__proto__')?.envelope.content_type).toBe('x');
  });

  it('uses a durable atomic file and round-trips byte payloads', () => {
    const file = tempFile();
    const first = new PersistentActivityBuffer({ persistence: new JSONFilePersistence(file) });
    first.recordOutgoing({ message_id: 'm1', idempotency_token: 'token-1', payload: Uint8Array.from([1, 2, 255]) });
    first.flush();

    const second = new PersistentActivityBuffer({ persistence: new JSONFilePersistence(file) });
    const record = second.getByIdempotencyToken('token-1');
    expect(record?.envelope.payload).toEqual(Uint8Array.from([1, 2, 255]));
    expect(fs.existsSync(`${file}.tmp`)).toBe(false);
  });

  it('writes the shared _bytes_fields marker Python snapshots use (R23)', () => {
    const file = tempFile();
    const first = new PersistentActivityBuffer({ persistence: new JSONFilePersistence(file) });
    first.recordOutgoing({ message_id: 'm1', payload: Uint8Array.from([9, 8, 7]) });
    first.flush();

    const snapshot = JSON.parse(fs.readFileSync(file, 'utf-8'));
    const envelope = snapshot.records.m1.envelope;
    expect(envelope._bytes_fields).toEqual(['payload']);
    expect(envelope._payload_is_b64).toBeUndefined();
  });

  it('loads Python-written snapshots carrying the shared _bytes_fields marker (R23)', () => {
    const file = tempFile();
    // Shape produced by sw4rm.persistence._encode_envelope (Python).
    const pythonSnapshot = {
      records: {
        m1: {
          message_id: 'm1',
          direction: 'in',
          envelope: { payload: Buffer.from([10, 20, 30]).toString('base64'), _bytes_fields: ['payload'] },
        },
      },
      order: ['m1'],
    };
    fs.writeFileSync(file, JSON.stringify(pythonSnapshot));

    const restored = new PersistentActivityBuffer({ persistence: new JSONFilePersistence(file) });
    expect(restored.get('m1')?.envelope.payload).toEqual(Uint8Array.from([10, 20, 30]));
  });

  it('rejects Python-written snapshots with an invalid byte-field marker', () => {
    const file = tempFile();
    const damaged = {
      records: { m1: { message_id: 'm1', direction: 'in', envelope: { payload: 'AAA=', _bytes_fields: ['nope'] } } },
      order: ['m1'],
    };
    fs.writeFileSync(file, JSON.stringify(damaged));
    expect(() => new JSONFilePersistence(file).load()).toThrow(ActivityBufferLoadError);
  });

  it('fails closed on corrupt state by default', () => {
    const file = tempFile();
    fs.writeFileSync(file, '{"records":');
    expect(() => new PersistentActivityBuffer({ persistence: new JSONFilePersistence(file) })).toThrow(ActivityBufferLoadError);
  });

  it('allows an explicit degraded empty start and logs it loudly', () => {
    const file = tempFile();
    fs.writeFileSync(file, '{"records":');
    const error = vi.spyOn(console, 'error').mockImplementation(() => undefined);
    const buffer = new PersistentActivityBuffer({
      persistence: new JSONFilePersistence(file),
      loadFailureMode: 'empty',
    });
    expect(buffer.size).toBe(0);
    expect(error).toHaveBeenCalled();
    error.mockRestore();
  });

  it('replaces the damaged file on the first flush of a degraded start', () => {
    const file = tempFile();
    fs.writeFileSync(file, '{"records":');
    const error = vi.spyOn(console, 'error').mockImplementation(() => undefined);
    new PersistentActivityBuffer({
      persistence: new JSONFilePersistence(file), loadFailureMode: 'empty',
    }).flush();
    error.mockRestore();
    expect(new PersistentActivityBuffer({ persistence: new JSONFilePersistence(file) }).size).toBe(0);
  });

  it.each(['', '.journal'])('never starts empty because activity.json%s cannot be read', (suffix) => {
    const file = tempFile();
    const first = new PersistentActivityBuffer({ persistence: new JSONFilePersistence(file) });
    first.recordIncoming({ message_id: 'm1' });
    first.flush();
    fs.rmSync(`${file}${suffix}`, { force: true });
    fs.mkdirSync(`${file}${suffix}`); // Reading a directory fails even for root.
    const start = () => new PersistentActivityBuffer({
      persistence: new JSONFilePersistence(file), loadFailureMode: 'empty',
    });
    expect(start).toThrow(/EISDIR/);
    expect(start).not.toThrow(ActivityBufferLoadError);
  });

  it('propagates save failures so durability is observable', () => {
    const persistence = {
      load: () => ({ records: {}, order: [] }),
      save: () => { throw new Error('disk full'); },
      clear: () => undefined,
    };
    const buffer = new PersistentActivityBuffer({ persistence });
    buffer.recordOutgoing({ message_id: 'm1' });
    expect(() => buffer.flush()).toThrow('disk full');
  });

  const FULFILLED = 3;
  const ids = (buffer: PersistentActivityBuffer) => buffer.recent().map((r) => r.message_id);

  it('drops the oldest finished record when full and never an unfinished one', () => {
    const persistence = new JSONFilePersistence(tempFile());
    const buffer = new PersistentActivityBuffer({ persistence, maxItems: 2, evictFinished: true });
    buffer.recordIncoming({ message_id: 'a' });
    buffer.recordIncoming({ message_id: 'b', idempotency_token: 'token-b' });
    buffer.ack({ ack_for_message_id: 'b', ack_stage: FULFILLED });

    buffer.recordOutgoing({ message_id: 'c' });
    expect(ids(buffer)).toEqual(['a', 'c']);
    expect(buffer.getByIdempotencyToken('token-b')).toBeUndefined();
    expect(() => buffer.recordIncoming({ message_id: 'd' })).toThrow('full');

    buffer.flush();
    expect(ids(new PersistentActivityBuffer({ persistence }))).toEqual(['a', 'c']);
  });

  it('forgets the token of a message recorded again with another one', () => {
    const buffer = new PersistentActivityBuffer({
      persistence: new JSONFilePersistence(tempFile()), maxItems: 1, evictFinished: true,
    });
    buffer.recordIncoming({ message_id: 'a', idempotency_token: 't1' });
    buffer.recordOutgoing({ message_id: 'a', idempotency_token: 't2' });
    expect(buffer.getByIdempotencyToken('t1')).toBeUndefined();
    expect(buffer.getByIdempotencyToken('t2')?.message_id).toBe('a');
    buffer.ack({ ack_for_message_id: 'a', ack_stage: FULFILLED });
    buffer.recordIncoming({ message_id: 'b' }); // drops a
    buffer.ack({ ack_for_message_id: 'b', ack_stage: FULFILLED });
    buffer.recordIncoming({ message_id: 'a' });
    expect(buffer.getByIdempotencyToken('t1')).toBeUndefined();
  });

  it('keeps rejecting when full unless eviction is enabled', () => {
    const persistence = new JSONFilePersistence(tempFile());
    const buffer = new PersistentActivityBuffer({ persistence, maxItems: 1 });
    buffer.recordIncoming({ message_id: 'a' });
    buffer.ack({ ack_for_message_id: 'a', ack_stage: FULFILLED });
    expect(() => buffer.recordIncoming({ message_id: 'b' })).toThrow('full');
  });

  it('keeps unfinished records when loading into a smaller evicting buffer', () => {
    const persistence = new JSONFilePersistence(tempFile());
    const buffer = new PersistentActivityBuffer({ persistence });
    for (const id of ['a', 'b', 'c', 'd']) buffer.recordIncoming({ message_id: id });
    buffer.ack({ ack_for_message_id: 'c', ack_stage: FULFILLED });
    buffer.flush();
    const smaller = new PersistentActivityBuffer({ persistence, maxItems: 2, evictFinished: true });
    expect(ids(smaller)).toEqual(['a', 'b', 'd']);
  });
});
