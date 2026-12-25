import fs from 'node:fs';
import fsp from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { replaceFile, replaceFileSync } from '../src/internal/files.js';
import { JSONFilePersistence, PersistentActivityBuffer } from '../src/persistentActivityBuffer.js';
import { FileBackend } from '../src/secrets/backends/file.js';

const { events } = vi.hoisted(() => ({ events: [] as string[] }));

vi.mock('node:fs', async (load) => {
  const real = await load<typeof import('node:fs')>();
  const spies = {
    fsyncSync: (fd: number) => {
      events.push(real.fstatSync(fd).isDirectory() ? 'sync directory' : 'sync file');
      real.fsyncSync(fd);
    },
    renameSync: (from: string, to: string) => {
      events.push('replace');
      real.renameSync(from, to);
    },
  };
  return { ...real, ...spies, default: { ...real, ...spies } };
});

let directory: string;
let file: string;
beforeEach(() => {
  directory = fs.mkdtempSync(path.join(os.tmpdir(), 'sw4rm-files-'));
  file = path.join(directory, 'state.json');
  events.length = 0;
});
afterEach(() => {
  vi.restoreAllMocks();
  fs.rmSync(directory, { recursive: true, force: true });
});

const inOrder = ['sync file', 'replace', 'sync directory'];

describe.each([['replaceFileSync', replaceFileSync], ['replaceFile', replaceFile]])('%s', (_, replace) => {
  it('replaces the contents and leaves no temporary file', async () => {
    await replace(file, 'old');
    await replace(file, 'new');
    expect(fs.readFileSync(file, 'utf8')).toBe('new');
    expect(fs.readdirSync(directory)).toEqual(['state.json']);
  });

  it('removes the temporary file when it cannot replace the target', async () => {
    fs.mkdirSync(file);
    await expect((async () => replace(file, 'new'))()).rejects.toThrow();
    expect(fs.readdirSync(directory)).toEqual(['state.json']);
  });

  it('does not touch a file or link planted at a predictable temporary name', async () => {
    const other = path.join(directory, 'other');
    fs.writeFileSync(other, 'mine');
    fs.symlinkSync(other, `${file}.tmp`);
    await replace(file, 'new');
    expect(fs.readFileSync(other, 'utf8')).toBe('mine');
    expect(fs.readlinkSync(`${file}.tmp`)).toBe(other);
    expect(fs.readFileSync(file, 'utf8')).toBe('new');
  });

  it.each([0o600, 0o640, 0o666])('keeps the permissions %i of the file it replaces', async (mode) => {
    fs.writeFileSync(file, 'old');
    fs.chmodSync(file, mode);
    await replace(file, 'new');
    expect(fs.statSync(file).mode & 0o777).toBe(mode);
  });
});

describe('activity snapshot', () => {
  it('keeps its permissions, and gives them to its log', () => {
    fs.writeFileSync(`${file}.tmp`, 'mine');
    const open = () => new PersistentActivityBuffer({ persistence: new JSONFilePersistence(file) });
    fs.writeFileSync(file, '{"records":{},"order":[]}');
    fs.chmodSync(file, 0o600);
    const buffer = open();
    for (const message_id of ['snapshot', 'log']) {
      buffer.recordIncoming({ message_id });
      buffer.flush();
    }
    for (const saved of [file, `${file}.journal`]) expect(fs.statSync(saved).mode & 0o777).toBe(0o600);
    expect(fs.readFileSync(`${file}.tmp`, 'utf8')).toBe('mine');
  });
});

describe('order of operations', () => {
  it('syncs the file, replaces the target, then syncs the directory', () => {
    replaceFileSync(file, 'new');
    expect(events).toEqual(inOrder);
  });

  it('does the same without blocking', async () => {
    const realOpen = fsp.open;
    vi.spyOn(fsp, 'open').mockImplementation(async (...args) => {
      const handle = await realOpen(...args);
      const realSync = handle.sync.bind(handle);
      handle.sync = async () => {
        events.push((await handle.stat()).isDirectory() ? 'sync directory' : 'sync file');
        await realSync();
      };
      return handle;
    });
    const realRename = fsp.rename;
    vi.spyOn(fsp, 'rename').mockImplementation(async (from, to) => {
      events.push('replace');
      await realRename(from, to);
    });
    await replaceFile(file, 'new');
    expect(events).toEqual(inOrder);
  });

  it('applies to secrets, which only the owner can read', () => {
    const secrets = path.join(directory, 'secrets.json');
    new FileBackend(secrets);
    expect(events).toEqual(inOrder);
    expect(fs.statSync(secrets).mode & 0o777).toBe(0o600);
  });
});
