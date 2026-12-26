import { spawn, spawnSync } from 'node:child_process';
import { createRequire } from 'node:module';
import { once } from 'node:events';
import { afterEach, describe, expect, it, vi } from 'vitest';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import {
  ActivityBufferLoadError,
  JSONFilePersistence,
  PersistentActivityBuffer,
} from '../src/persistentActivityBuffer.js';
import { JSONFilePersistence as RuntimeFiles } from '../src/persistence/persistence.js';

const tempDirs: string[] = [];
function tempFile(): string {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'sw4rm-js-buffer-'));
  tempDirs.push(dir);
  // A new directory can get the inode of a deleted one, whose file name this process still holds.
  return path.join(dir, `${path.basename(dir)}.json`);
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

  it.each([{}, { evictFinished: false }])('refuses new records when full unless eviction is on: %j', (options) => {
    const persistence = new JSONFilePersistence(tempFile());
    const buffer = new PersistentActivityBuffer({ persistence, maxItems: 1, ...options });
    buffer.recordIncoming({ message_id: 'a' });
    buffer.ack({ ack_for_message_id: 'a', ack_stage: FULFILLED });
    expect(() => buffer.recordIncoming({ message_id: 'b' })).toThrow('full');
  });

  it('loads everything into a smaller buffer and then keeps the unfinished records', () => {
    const persistence = new JSONFilePersistence(tempFile());
    const buffer = new PersistentActivityBuffer({ persistence });
    for (const id of ['a', 'b', 'c', 'd']) buffer.recordIncoming({ message_id: id });
    buffer.ack({ ack_for_message_id: 'c', ack_stage: FULFILLED });
    buffer.flush();
    const smaller = new PersistentActivityBuffer({ persistence, maxItems: 2, evictFinished: true });
    expect(ids(smaller)).toEqual(['a', 'b', 'c', 'd']);
    expect(() => smaller.recordIncoming({ message_id: 'e' })).toThrow('full');
    expect(ids(smaller)).toEqual(['a', 'b', 'd']);
  });

  const open = (file: string, loadFailureMode?: 'empty') =>
    new PersistentActivityBuffer({ persistence: new JSONFilePersistence(file), loadFailureMode });
  const stored = (record: object, more: object = {}) => JSON.stringify({
    records: { m1: { message_id: 'm1', direction: 'out', envelope: {}, ...record } }, order: ['m1'], ...more,
  });

  it('restores the bytes that release 0.6.0 stored as numbered fields', () => {
    const file = tempFile();
    const envelope = {
      payload: { 0: 104, 1: 0, 2: 255 }, audit_proof: { type: 'Buffer', data: [1, 2] }, note: { 0: 1 },
    };
    fs.writeFileSync(file, stored({ envelope }, { version: '1.0' }));
    const buffer = open(file);
    const restored = {
      payload: Uint8Array.of(104, 0, 255), audit_proof: Uint8Array.of(1, 2), note: { 0: 1 },
    };
    expect(buffer.get('m1')?.envelope).toEqual(restored);
    buffer.recordIncoming({ message_id: 'm2' });
    buffer.flush();
    expect(open(file).get('m1')?.envelope).toEqual(restored);
  });

  it('round-trips any Unicode text', () => {
    const file = tempFile();
    const text = 'e\u0301 \u{1F600}\u2028\nline "two"\u0000';
    const buffer = open(file);
    buffer.recordOutgoing({ message_id: text, note: text });
    buffer.ack({ ack_for_message_id: text, ack_stage: 1, note: text });
    buffer.flush();
    expect(open(file).get(text)).toEqual(buffer.get(text));
  });

  it.each([
    ['a newer version', stored({}, { version: '9.0' })],
    ['an unknown field', stored({}, { extra: 1 })],
    ['an unknown record field', stored({ ack_stagf: 3 })],
    ['a stage that is text', stored({ ack_stage: 'zz' })],
    ['a note that is a number', stored({ ack_note: 1 })],
  ])('refuses a file with %s', (_name, text) => {
    const file = tempFile();
    fs.writeFileSync(file, text);
    expect(() => open(file)).toThrow(ActivityBufferLoadError);
    expect(fs.readFileSync(file, 'utf8')).toBe(text);
  });

  it('keeps the damaged file when it starts empty, and says where', () => {
    const file = tempFile();
    fs.writeFileSync(file, '{"records":');
    const error = vi.spyOn(console, 'error').mockImplementation(() => undefined);
    open(file, 'empty').flush();
    const kept = fs.readdirSync(path.dirname(file)).filter((name) => name.includes('.damaged-'));
    expect(kept).toHaveLength(1);
    expect(fs.readFileSync(path.join(path.dirname(file), kept[0]), 'utf8')).toBe('{"records":');
    expect(error.mock.calls[0][0]).toContain(kept[0]);
    error.mockRestore();
  });

  it('creates files only the owner can read', () => {
    const file = tempFile();
    const buffer = open(file);
    buffer.recordIncoming({ message_id: 'a' });
    buffer.flush();
    expect(fs.statSync(file).mode & 0o777).toBe(0o600);
  });

  it('keeps the first final stage, never goes back and ignores unknown stages', () => {
    const warn = vi.spyOn(console, 'warn').mockImplementation(() => undefined);
    const buffer = open(tempFile());
    const ack = (ack_stage: number) => {
      buffer.ack({ ack_for_message_id: 'a', ack_stage, note: String(ack_stage) });
      const { envelope, ...record } = buffer.get('a')!;
      return [record.ack_stage, record.ack_note, envelope.state];
    };
    buffer.recordOutgoing({ message_id: 'a' });
    ack(99);
    expect(buffer.unacked()).toHaveLength(1);
    expect(ack(2)).toEqual([2, '2', 3]);
    expect(ack(1)).toEqual([2, '2', 3]);
    expect(ack(5)).toEqual([5, '5', 6]);
    expect(ack(3)).toEqual([5, '5', 6]);
    expect(warn).toHaveBeenCalledTimes(3);
    warn.mockRestore();

    buffer.recordOutgoing({ message_id: 'b' });
    buffer.updateState('b', 4);
    expect(buffer.get('b')?.ack_stage).toBe(FULFILLED);
    expect(buffer.unacked()).toEqual([]);
  });

  it('remembers the successful attempt of a token, whatever comes later', () => {
    const file = tempFile();
    const buffer = open(file);
    const attempt = (message_id: string, ack_stage?: number) => {
      buffer.recordIncoming({ message_id, idempotency_token: 't' });
      if (ack_stage) buffer.ack({ ack_for_message_id: message_id, ack_stage });
      return buffer.getByIdempotencyToken('t')?.message_id;
    };
    expect(attempt('failed', 5)).toBe('failed');
    expect(attempt('done', FULFILLED)).toBe('done');
    expect(attempt('late', 5)).toBe('done');
    expect(attempt('done')).toBe('done'); // delivered again
    expect(buffer.get('done')?.ack_stage).toBe(FULFILLED);
    buffer.flush();
    expect(open(file).getByIdempotencyToken('t')?.message_id).toBe('done');
  });

  it('finds a token although a message without an ID is recorded', () => {
    const buffer = new PersistentActivityBuffer({ persistence: new JSONFilePersistence(tempFile()) });
    buffer.recordIncoming({});
    buffer.recordIncoming({ message_id: 'm1', idempotency_token: 't' });
    expect(buffer.getByIdempotencyToken('t')?.message_id).toBe('m1');
  });

  it('says what a persistence backend needs', () => {
    const persistence = new RuntimeFiles(path.dirname(tempFile()));
    expect(() => new PersistentActivityBuffer({ persistence: persistence as never }))
      .toThrow(/synchronous load/);
  });
});

it.each([false, true])('has a default file of its own (old default file present: %s)', (old) => {
  const dir = path.dirname(tempFile());
  const before = path.join(dir, 'sw4rm_activity.json');
  if (old) fs.writeFileSync(before, 'records of another agent');
  const source = path.resolve(import.meta.dirname, '../src/persistentActivityBuffer.ts');
  // A process of its own, because the file is in the working directory.
  const child = spawnSync(process.execPath, ['--import', createRequire(import.meta.url).resolve('tsx'), '--input-type=module', '-e', `
    const { PersistentActivityBuffer } = await import(${JSON.stringify(source)});
    const buffer = new PersistentActivityBuffer();
    buffer.recordIncoming({ message_id: 'a' });
    buffer.flush();
  `], { cwd: dir, encoding: 'utf-8' });
  expect(child.status, child.stderr).toBe(0);
  expect(fs.existsSync(path.join(dir, 'sw4rm_activity_js.json'))).toBe(true);
  expect(child.stderr.includes('rename it to sw4rm_activity_js.json')).toBe(old);
  if (old) expect(fs.readFileSync(before, 'utf-8')).toBe('records of another agent');
}, 60_000);

describe('one writer per activity file', () => {
  const open = (file: string) => new PersistentActivityBuffer({ persistence: new JSONFilePersistence(file) });

  it('does not overwrite a newer buffer when both opened the file before its directory existed', () => {
    const temp = tempFile();
    const file = path.join(path.dirname(temp), 'later', path.basename(temp));
    const open = () => new PersistentActivityBuffer({ persistence: new JSONFilePersistence(file) });
    const older = open();
    const newer = open();
    newer.recordIncoming({ message_id: 'new' });
    newer.flush();
    older.recordIncoming({ message_id: 'old' });
    expect(() => older.flush()).toThrow('in use');
    expect(open().get('new')).toBeDefined();
  });

  it('lets a newer buffer in the process take over', () => {
    const file = tempFile();
    const older = open(file);
    older.recordIncoming({ message_id: 'a' });
    older.flush();
    const newer = open(path.join(path.dirname(file), '.', path.basename(file)));
    older.recordIncoming({ message_id: 'b' });
    expect(() => older.flush()).toThrow('is in use');
    newer.recordIncoming({ message_id: 'c' });
    newer.flush();
    expect(open(file).size).toBe(2);
  });

  it.runIf(process.platform === 'linux')('refuses another process until the first ends', async () => {
    const file = tempFile();
    const source = path.resolve(import.meta.dirname, '../src/persistentActivityBuffer.ts');
    const child = spawn(process.execPath, ['--import', 'tsx', '--input-type=module', '-e', `
      const { PersistentActivityBuffer, JSONFilePersistence } = await import(${JSON.stringify(source)});
      const persistence = new JSONFilePersistence(${JSON.stringify(file)});
      const buffer = new PersistentActivityBuffer({ persistence });
      buffer.recordIncoming({ message_id: 'a' });
      buffer.flush();
      console.log('ready');
      setInterval(() => buffer.size, 1000);
    `], { stdio: ['ignore', 'pipe', 'inherit'] });
    try {
      await once(child.stdout, 'data');
      expect(() => open(file)).toThrow('is in use');
    } finally {
      child.kill('SIGKILL');
      await once(child, 'exit');
    }
    expect(open(file).size).toBe(1);
  }, 60_000);

  it.runIf(process.platform === 'linux')('lets another process in after a failed load, but not after a good one', () => {
    const source = path.resolve(import.meta.dirname, '../src/persistentActivityBuffer.ts');
    const tsx = createRequire(import.meta.url).resolve('tsx');
    const elsewhere = (file: string) => spawnSync(process.execPath, ['--import', tsx, '--input-type=module', '-e', `
      const { PersistentActivityBuffer, JSONFilePersistence } = await import(${JSON.stringify(source)});
      new PersistentActivityBuffer({ persistence: new JSONFilePersistence(${JSON.stringify(file)}) });
    `], { encoding: 'utf-8' }).stderr;
    const file = tempFile();
    fs.writeFileSync(file, '{');
    expect(() => open(file)).toThrow('corrupted');
    expect(elsewhere(file)).toContain('corrupted');

    fs.unlinkSync(file);
    const first = open(file);
    first.recordIncoming({ message_id: 'a' });
    first.flush();
    fs.writeFileSync(file, '{');
    expect(() => open(file)).toThrow('corrupted'); // The first buffer took the lock before.
    expect(elsewhere(file)).toContain('is in use');
    expect(() => open(file)).toThrow('corrupted');
    first.recordIncoming({ message_id: 'b' });
    first.flush(); // It gets the file back.
    expect(elsewhere(file)).toContain('is in use');
  }, 60_000);

  it.each([
    ['loaded', (persistence: JSONFilePersistence) => void new PersistentActivityBuffer({ persistence })],
    ['saved', (persistence: JSONFilePersistence) => persistence.save({}, [])],
  ])('keeps the file that it %s when its persistence later fails to load', (_, take) => {
    const dir = path.join(path.dirname(tempFile()), 'keeps');
    fs.mkdirSync(dir);
    const file = path.join(dir, 'activity.json');
    const persistence = new JSONFilePersistence(file);
    const older = open(file);
    take(persistence);
    fs.renameSync(dir, `${dir}-away`);
    fs.writeFileSync(dir, ''); // Now the directory is a file.
    expect(() => new PersistentActivityBuffer({ persistence })).toThrow();
    fs.unlinkSync(dir);
    fs.renameSync(`${dir}-away`, dir);
    persistence.save({}, []);
    older.recordIncoming({ message_id: 'b' });
    expect(() => older.flush()).toThrow('is in use');
    fs.rmSync(dir, { recursive: true });
  });
});
