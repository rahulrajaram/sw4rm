import fs from 'node:fs';
import fsp from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { replaceFile, replaceFileSync } from '../src/internal/files.js';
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
let temp: string;
beforeEach(() => {
  directory = fs.mkdtempSync(path.join(os.tmpdir(), 'sw4rm-files-'));
  file = path.join(directory, 'state.json');
  temp = `${file}.tmp`;
  events.length = 0;
});
afterEach(() => {
  vi.restoreAllMocks();
  fs.rmSync(directory, { recursive: true, force: true });
});

const inOrder = ['sync file', 'replace', 'sync directory'];

describe.each([['replaceFileSync', replaceFileSync], ['replaceFile', replaceFile]])('%s', (_, replace) => {
  it('replaces the contents and leaves no temporary file', async () => {
    await replace(temp, file, 'old');
    await replace(temp, file, 'new');
    expect(fs.readFileSync(file, 'utf8')).toBe('new');
    expect(fs.readdirSync(directory)).toEqual(['state.json']);
  });

  it('removes the temporary file when it cannot replace the target', async () => {
    fs.mkdirSync(file);
    await expect((async () => replace(temp, file, 'new'))()).rejects.toThrow();
    expect(fs.readdirSync(directory)).toEqual(['state.json']);
  });
});

describe('order of operations', () => {
  it('syncs the file, replaces the target, then syncs the directory', () => {
    replaceFileSync(temp, file, 'new');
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
    await replaceFile(temp, file, 'new');
    expect(events).toEqual(inOrder);
  });

  it('applies to secrets, which only the owner can read', () => {
    const secrets = path.join(directory, 'secrets.json');
    new FileBackend(secrets);
    expect(events).toEqual(inOrder);
    expect(fs.statSync(secrets).mode & 0o777).toBe(0o600);
  });
});
