import { createHash } from 'node:crypto';
import { statSync } from 'node:fs';
import net from 'node:net';
import { basename, dirname, resolve } from 'node:path';

interface Lock {
  owner: object;
  server?: net.Server;
  /** While the owner loads the file: who had it before, if anyone did. */
  loading?: { previous?: object };
}

// One table per process, even if both the ESM and the CommonJS build are loaded.
const TABLE = Symbol.for('sw4rm.fileLocks');
const locks: Map<string, Lock> = ((globalThis as Record<symbol, unknown>)[TABLE] ??= new Map()) as
  Map<string, Lock>;

/** One name per file, however the path to it is written. */
function lockName(file: string): string {
  const full = resolve(file);
  const { dev, ino } = statSync(dirname(full), { bigint: true });
  return createHash('sha256').update(`${dev}:${ino}:${basename(full)}`).digest('hex');
}

/**
 * Listen on a name that the operating system gives to one process at a time
 * and frees when that process ends, however it ends.
 *
 * Node has no file locks. Linux and Windows have such names; elsewhere this
 * returns undefined and other processes are not kept out.
 */
function listen(name: string): net.Server | undefined {
  const path = {
    linux: `\0sw4rm-${name}`,
    win32: `\\\\.\\pipe\\sw4rm-${name}`,
  }[process.platform as string];
  if (path === undefined) return undefined;
  const server = net.createServer((socket) => socket.destroy());
  // Also reported by `listening`, which is up to date as soon as listen() returns.
  server.on('error', () => undefined);
  server.listen({ path, exclusive: true });
  server.unref();
  return server;
}

/**
 * Make `owner` the only writer of `file`. Its directory must exist.
 *
 * Returns false if another process is the writer. Within this process a new
 * owner replaces the old one, which finds out when it asks again with `renew`.
 * The lock lasts until the process ends. Without `renew`, `finishLoading` has to follow.
 */
export function lockFile(file: string, owner: object, renew: boolean): boolean {
  const name = lockName(file);
  const held = locks.get(name);
  if (held) {
    if (held.owner !== owner && renew) return false;
    if (!renew) held.loading = { previous: held.owner };
    held.owner = owner;
    return true;
  }
  const server = listen(name);
  if (server && !server.listening) return false;
  locks.set(name, { owner, server, loading: renew ? undefined : {} });
  return true;
}

/** Keep what `owner` locked to load it, or, if that failed, give it back or free it. */
export function finishLoading(owner: object, loaded: boolean): void {
  for (const [name, held] of locks) {
    if (held.owner !== owner || !held.loading) continue;
    const { previous } = held.loading;
    held.loading = undefined;
    if (loaded) continue;
    if (previous) {
      held.owner = previous;
    } else {
      held.server?.close();
      locks.delete(name);
    }
  }
}
