import { randomBytes } from 'node:crypto';
import {
  closeSync, constants, fchmodSync, fsyncSync, openSync, readFileSync, renameSync, rmSync, statSync,
  writeFileSync,
} from 'node:fs';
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

/** Whether a file operation failed because the file does not exist. */
export function isMissing(error: unknown): boolean {
  return (error as NodeJS.ErrnoException).code === 'ENOENT';
}

/** Return the text of `file`, or undefined if it does not exist. */
export function readFileIfPresentSync(file: string): string | undefined {
  try {
    return readFileSync(file, 'utf-8');
  } catch (error) {
    if (isMissing(error)) return undefined;
    throw error;
  }
}

/**
 * Add `data` to `file` and return once it is on disk.
 *
 * With `create` the file starts out empty; without it a missing file throws
 * ENOENT. After a crash or an error the file may end partway through `data`.
 * A created file gets the permissions of `like`, the file it belongs to.
 */
export function appendFileDurablySync(file: string, data: string, create: boolean, like: string): void {
  const flags = create
    ? constants.O_WRONLY | constants.O_CREAT | constants.O_TRUNC
    : constants.O_WRONLY | constants.O_APPEND;
  const mode = create ? permissionsOf(like) : undefined;
  const fd = openSync(file, flags, mode ?? 0o600);
  try {
    if (mode !== undefined) fchmodSync(fd, mode);
    writeFileSync(fd, data);
    fsyncSync(fd);
  } finally {
    closeSync(fd);
  }
  if (create) syncDirectorySync(dirname(file));
}

/** The permission bits of `file`, or undefined if it does not exist. */
function permissionsOf(file: string): number | undefined {
  const stats = statSync(file, { throwIfNoEntry: false });
  return stats && stats.mode & 0o777;
}

/** A name next to `file` that nobody can predict, and so nobody can plant. */
function temporaryName(file: string): string {
  return `${file}.${randomBytes(8).toString('hex')}.tmp`;
}

/**
 * Replace `file` so that a crash leaves either the old or the new contents.
 *
 * The new file gets the permissions `mode` or, without it, those of the file it
 * replaces, before anything is written to it. Without either, only its owner can
 * read it. Everything is on disk before this returns, and a failure leaves no
 * temporary file behind.
 */
export function replaceFileSync(file: string, data: string, mode = permissionsOf(file)): void {
  const temp = temporaryName(file);
  // 'wx' fails if the name exists, so this never writes through a planted link.
  const fd = openSync(temp, 'wx', mode ?? 0o600);
  try {
    try {
      if (mode !== undefined) fchmodSync(fd, mode);
      writeFileSync(fd, data);
      fsyncSync(fd);
    } finally {
      closeSync(fd);
    }
    renameSync(temp, file);
  } catch (error) {
    rmSync(temp, { force: true });
    throw error;
  }
  syncDirectorySync(dirname(file));
}

/** Like {@link replaceFileSync}, without blocking the event loop. */
export async function replaceFile(file: string, data: string): Promise<void> {
  const mode = permissionsOf(file);
  const temp = temporaryName(file);
  const handle = await fsp.open(temp, 'wx', mode ?? 0o600);
  try {
    try {
      if (mode !== undefined) await handle.chmod(mode);
      await handle.writeFile(data, 'utf8');
      await handle.sync();
    } finally {
      await handle.close();
    }
    await fsp.rename(temp, file);
  } catch (error) {
    await fsp.rm(temp, { force: true });
    throw error;
  }
  if (!canSyncDirectories) return;
  const directory = await fsp.open(dirname(file), 'r');
  try {
    await directory.sync();
  } finally {
    await directory.close();
  }
}
