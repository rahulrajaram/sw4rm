import { closeSync, constants, fsyncSync, openSync, renameSync, rmSync, writeFileSync } from 'node:fs';
import fsp from 'node:fs/promises';
import { dirname } from 'node:path';

// Windows cannot open a directory to sync it.
const canSyncDirectories = process.platform !== 'win32';

function syncDirectorySync(directory: string): void {
  if (!canSyncDirectories) return;
  const fd = openSync(directory, 'r');
  try {
    fsyncSync(fd);
  } finally {
    closeSync(fd);
  }
}

/**
 * Add `data` to `file` and return once it is on disk.
 *
 * With `create` the file starts out empty; without it a missing file throws
 * ENOENT. After a crash or an error the file may end partway through `data`.
 */
export function appendFileDurablySync(file: string, data: string, create: boolean): void {
  const flags = create
    ? constants.O_WRONLY | constants.O_CREAT | constants.O_TRUNC
    : constants.O_WRONLY | constants.O_APPEND;
  const fd = openSync(file, flags, 0o666);
  try {
    writeFileSync(fd, data);
    fsyncSync(fd);
  } finally {
    closeSync(fd);
  }
  if (create) syncDirectorySync(dirname(file));
}

/**
 * Replace `file` so that a crash leaves either the old or the new contents.
 *
 * `temp` must be in the same directory. Everything is on disk before this
 * returns, and a failure leaves no temporary file behind.
 */
export function replaceFileSync(temp: string, file: string, data: string, mode = 0o666): void {
  try {
    const fd = openSync(temp, 'w', mode);
    try {
      writeFileSync(fd, data);
      fsyncSync(fd);
    } finally {
      closeSync(fd);
    }
    renameSync(temp, file);
    syncDirectorySync(dirname(file));
  } catch (error) {
    rmSync(temp, { force: true });
    throw error;
  }
}

/** Like {@link replaceFileSync}, without blocking the event loop. */
export async function replaceFile(temp: string, file: string, data: string): Promise<void> {
  const writeAndSync = async (path: string, flags: string, contents?: string) => {
    const handle = await fsp.open(path, flags);
    try {
      if (contents !== undefined) await handle.writeFile(contents, 'utf8');
      await handle.sync();
    } finally {
      await handle.close();
    }
  };
  try {
    await writeAndSync(temp, 'w', data);
    await fsp.rename(temp, file);
    if (canSyncDirectories) await writeAndSync(dirname(file), 'r');
  } catch (error) {
    await fsp.rm(temp, { force: true });
    throw error;
  }
}
