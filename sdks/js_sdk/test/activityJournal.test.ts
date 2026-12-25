import { execFileSync } from 'node:child_process';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import {
  ActivityBufferLoadError,
  JSONFilePersistence,
  PersistentActivityBuffer,
  type EnvelopeRecord,
} from '../src/persistentActivityBuffer.js';
import { hasPython, python } from './pythonSupport.js';

const RECEIVED = 1;
const FULFILLED = 3;
const REJECTED = 4;

let dir: string;
let file: string;
let journal: string;
beforeEach(() => {
  dir = fs.mkdtempSync(path.join(os.tmpdir(), 'sw4rm-js-journal-'));
  file = path.join(dir, 'activity.json');
  journal = `${file}.journal`;
});
afterEach(() => fs.rmSync(dir, { recursive: true, force: true }));

type Options = NonNullable<ConstructorParameters<typeof PersistentActivityBuffer>[0]>;
const open = (options: Options = {}, target = file) =>
  new PersistentActivityBuffer({ persistence: new JSONFilePersistence(target), ...options });

function filled(count: number, options: Options = {}): PersistentActivityBuffer {
  const buffer = open(options);
  for (let i = 0; i < count; i += 1) {
    buffer.recordIncoming({ message_id: `m${i}`, payload: new Uint8Array(200) });
  }
  buffer.flush();
  return buffer;
}

function ack(buffer: PersistentActivityBuffer, id: string, stage = FULFILLED): void {
  buffer.ack({ ack_for_message_id: id, ack_stage: stage });
  buffer.flush();
}

const ids = (buffer: PersistentActivityBuffer) => buffer.recent(10_000).map((r) => r.message_id);
const stages = (buffer: PersistentActivityBuffer) => buffer.recent(10_000).map((r) => r.ack_stage);

/** Run Python on a copy of the files, because this process has locked the originals. */
function runPython(code: string): void {
  const copy = fs.mkdtempSync(path.join(os.tmpdir(), 'sw4rm-js-journal-py-'));
  try {
    fs.cpSync(dir, copy, { recursive: true });
    execFileSync(python, ['-c', code, path.join(copy, 'activity.json')], {
      env: { ...process.env, PYTHONPATH: path.resolve(import.meta.dirname, '../../py_sdk') }, stdio: 'pipe',
    });
    fs.cpSync(copy, dir, { recursive: true });
  } finally {
    fs.rmSync(copy, { recursive: true, force: true });
  }
}

describe('activity log', () => {
  it('writes only the acknowledged record', () => {
    const buffer = filled(1000);
    const snapshot = fs.readFileSync(file, 'utf-8');
    ack(buffer, 'm500');
    expect(fs.readFileSync(file, 'utf-8') === snapshot).toBe(true);
    expect(fs.statSync(journal).size).toBeLessThan(1000);
    expect(open().get('m500')?.ack_stage).toBe(FULFILLED);
  });

  it('writes a new snapshot only after the log has grown as large as the old one', () => {
    const persistence = new JSONFilePersistence(file);
    const buffer = filled(300, { persistence });
    const size = fs.statSync(file).size;
    const snapshots = vi.spyOn(persistence, 'save');
    for (let i = 0; i < 900; i += 1) {
      ack(buffer, `m${i % 300}`, RECEIVED + Math.floor(i / 300));
      if (fs.existsSync(journal)) expect(fs.statSync(journal).size).toBeLessThan(2 * size);
    }
    expect(JSON.parse(fs.readFileSync(file, 'utf-8')).records.m0.ack_stage).toBeGreaterThan(0);
    expect(snapshots.mock.calls.length).toBeGreaterThanOrEqual(1);
    expect(snapshots.mock.calls.length).toBeLessThanOrEqual(5);
    expect(new Set(stages(open()))).toEqual(new Set([FULFILLED]));
  });

  it('restores exactly what the buffer held', () => {
    const buffer = filled(4, { maxItems: 4, evictFinished: true });
    ack(buffer, 'm1');
    buffer.recordOutgoing({ message_id: 'new', payload: Uint8Array.from([255]) }); // drops m1
    buffer.updateState('m2', 3);
    buffer.recordIncoming({ message_id: 'm0', payload: Uint8Array.from([7]) }); // keeps its place
    buffer.flush();
    expect(open().recent()).toEqual(buffer.recent());
    expect(ids(open())).toEqual(['m0', 'm2', 'm3', 'new']);
  });

  it('puts a dropped record that returns last', () => {
    const buffer = filled(3, { maxItems: 3, evictFinished: true });
    ack(buffer, 'm0');
    buffer.recordIncoming({ message_id: 'x' });
    ack(buffer, 'm1');
    buffer.recordIncoming({ message_id: 'm0' });
    buffer.flush();
    expect(ids(open())).toEqual(['m2', 'x', 'm0']);
  });

  it('loses only the unfinished save wherever the log is cut', () => {
    const buffer = filled(3);
    const ends = ['m0', 'm1', 'm2'].map((id) => {
      ack(buffer, id);
      return fs.statSync(journal).size;
    });
    const log = fs.readFileSync(journal);
    const copy = path.join(dir, 'copy.json');
    for (let cut = 0; cut <= log.length; cut += 7) {
      fs.copyFileSync(file, copy);
      fs.writeFileSync(`${copy}.journal`, log.subarray(0, cut));
      const restored = open({}, copy);
      expect(stages(restored)).toEqual(ends.map((end) => (end <= cut ? FULFILLED : 0)));
      ack(restored, 'm2', REJECTED);
      expect(open({}, copy).get('m2')?.ack_stage).toBe(REJECTED);
    }
  });

  it.each([
    ['a broken line', (h: string, a: string, b: string) => [h, '{', b]],
    ['no header', (_h: string, a: string) => ['{}', a]],
    ['a wrong entry', (h: string) => [h, '[]']],
    ['a wrong record', (h: string) => [h, '{"remove":[],"put":[{}]}']],
  ])('reports %s', (_name, damage) => {
    const buffer = filled(2);
    ack(buffer, 'm0');
    ack(buffer, 'm1');
    const [header, first, second] = fs.readFileSync(journal, 'utf-8').split('\n');
    fs.writeFileSync(journal, `${damage(header, first, second).join('\n')}\n`);
    expect(() => open()).toThrow(ActivityBufferLoadError);

    // Starting empty anyway must not bring the old records back later.
    const empty = open({ loadFailureMode: 'empty' });
    empty.recordIncoming({ message_id: 'new' });
    empty.flush();
    expect(ids(open())).toEqual(['new']);
  });

  it('ignores a log that belongs to an earlier snapshot', () => {
    const buffer = filled(2);
    ack(buffer, 'm0', RECEIVED);
    const stale = fs.readFileSync(journal);
    const { records, order } = new JSONFilePersistence(file).load();
    records.m0.ack_stage = FULFILLED;
    new JSONFilePersistence(file).save(records, order);
    fs.writeFileSync(journal, stale);
    const restored = open();
    expect(stages(restored)).toEqual([FULFILLED, 0]);
    ack(restored, 'm1');
    expect(stages(open())).toEqual([FULFILLED, FULFILLED]);
  });

  it.each([
    ['of another full save', (snapshot: string) => snapshot],
    ['from release 0.6.0', (snapshot: string) => {
      const { records, order, version } = JSON.parse(snapshot);
      return JSON.stringify({ records, order, version });
    }],
  ])('refuses a snapshot %s beside a log with changes, and keeps both', (_name, change) => {
    const older = filled(2);
    const snapshot = change(fs.readFileSync(file, 'utf-8'));
    ack(older, 'm0');
    for (let i = 0; i < 2; i += 1) {
      const { records, order } = new JSONFilePersistence(file).load();
      new JSONFilePersistence(file).save(records, order);
    }
    ack(open(), 'm1');
    fs.writeFileSync(file, snapshot);
    const log = fs.readFileSync(journal, 'utf-8');

    expect(() => open()).toThrow(/holds changes to another snapshot/);
    expect(fs.readFileSync(file, 'utf-8')).toBe(snapshot);
    expect(fs.readFileSync(journal, 'utf-8')).toBe(log);
    if (hasPython) {
      expect(() => runPython([
        'import sys', 'from sw4rm.persistence import JSONFilePersistence',
        'JSONFilePersistence(sys.argv[1]).load_records()',
      ].join('\n'))).toThrow(/holds changes to another snapshot/);
    }
  });

  it('keeps a message called __proto__', () => {
    const buffer = filled(1);
    buffer.recordIncoming({ message_id: '__proto__' });
    buffer.flush();
    ack(buffer, '__proto__');
    expect(ids(open())).toEqual(['m0', '__proto__']);
    expect(stages(open())).toEqual([0, FULFILLED]);
  });

  it.each(['snapshot', 'journal'])('writes a %s deleted while running again', (lost) => {
    const buffer = filled(2);
    ack(buffer, 'm0');
    fs.rmSync(lost === 'snapshot' ? file : journal);
    ack(buffer, 'm1');
    expect(stages(open())).toEqual([FULFILLED, FULFILLED]);
  });

  it('refuses a log without its snapshot', () => {
    ack(filled(2), 'm0');
    fs.rmSync(file);
    expect(() => open()).toThrow(/activity\.json is missing, but its log/);
  });

  it('gives a backend without saveChanges everything', () => {
    const saved: string[][] = [];
    const persistence = {
      load: () => ({ records: {}, order: [] }),
      save: (records: Record<string, EnvelopeRecord>) => { saved.push(Object.keys(records)); },
      clear: () => undefined,
    };
    const buffer = new PersistentActivityBuffer({ persistence });
    for (const id of ['a', 'b']) {
      buffer.recordIncoming({ message_id: id });
      buffer.flush();
    }
    expect(saved).toEqual([['a'], ['a', 'b']]);
  });

  (hasPython ? it : it.skip)('is readable by Python, and the other way round', () => {
    const buffer = filled(2);
    ack(buffer, 'm0');
    const script = [
      'import sys',
      'from sw4rm.activity_buffer import PersistentActivityBuffer',
      'from sw4rm.persistence import JSONFilePersistence',
      'b = PersistentActivityBuffer(persistence=JSONFilePersistence(sys.argv[1]))',
      `assert b.get("m0").ack_stage == ${FULFILLED} and b.get("m0").envelope["payload"] == bytes(200)`,
      `b.ack({"ack_for_message_id": "m1", "ack_stage": ${REJECTED}})`,
      'b.flush()',
    ].join('\n');
    runPython(script);
    expect(stages(open())).toEqual([FULFILLED, REJECTED]);

    // Python writes the snapshot too.
    fs.rmSync(file);
    fs.rmSync(`${file}.journal`);
    runPython([
      ...script.split('\n').slice(0, 4),
      ...['m0', 'm1'].map((id) => `b.record_incoming({"message_id": "${id}"})`),
      'b.flush()',
      `b.ack({"ack_for_message_id": "m1", "ack_stage": ${REJECTED}})`,
      'b.flush()',
    ].join('\n'));
    expect(stages(open())).toEqual([0, REJECTED]);
  });

  (hasPython && process.platform === 'linux' ? it : it.skip)('is refused to Python while this process uses it', () => {
    const buffer = filled(1);
    expect(() => execFileSync(python, ['-c', [
      'import sys', 'from sw4rm.persistence import JSONFilePersistence',
      'JSONFilePersistence(sys.argv[1]).load_records()',
    ].join('\n'), file], {
      env: { ...process.env, PYTHONPATH: path.resolve(import.meta.dirname, '../../py_sdk') }, stdio: 'pipe',
    })).toThrow(/Another process is using this file/);
    ack(buffer, 'm0');
    expect(stages(open())).toEqual([FULFILLED]);
  });
});
