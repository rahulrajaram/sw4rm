import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { inspect } from 'node:util';
import { afterEach, beforeEach, describe, expect, it } from 'vitest';
import { Secrets } from '../src/secrets/backend.js';
import { FileBackend } from '../src/secrets/backends/file.js';
import { SecretBackendError, SecretNotFound, SecretValidationError } from '../src/secrets/errors.js';
import { Resolver } from '../src/secrets/resolver.js';
import { Scope, SecretKey, SecretSource, SecretValue } from '../src/secrets/types.js';

let dir: string;
let file: string;
beforeEach(() => {
  dir = fs.mkdtempSync(path.join(os.tmpdir(), 'sw4rm-secrets-'));
  file = path.join(dir, 'secrets.json');
});
afterEach(() => fs.rmSync(dir, { recursive: true, force: true }));

const key = new SecretKey('service.token');

describe('SecretValue', () => {
  it('shows its text only through value', () => {
    const secret = new SecretValue('hunter2-value');
    const holder = { secret };
    expect(secret.value).toBe('hunter2-value');
    expect(`${secret} ${inspect(holder, { showHidden: true })} ${JSON.stringify(holder)}`)
      .not.toContain('hunter2');
  });
});

describe('Scope', () => {
  it('refuses the name that means the global scope', () => {
    expect(() => new Scope('global')).toThrow(SecretValidationError);
  });
});

describe('FileBackend', () => {
  it('round-trips values under any name', async () => {
    const secrets = new Secrets(new FileBackend(file));
    const scopes = [new Scope(), new Scope('__proto__'), new Scope('constructor')];
    const keys = [key, new SecretKey('__proto__'), new SecretKey('constructor')];
    const value = 'e\u0301 \u{1F600}\nline two';
    for (const scope of scopes) for (const name of keys) {
      await expect(secrets.get(scope, name)).rejects.toBeInstanceOf(SecretNotFound);
      await secrets.set(scope, name, new SecretValue(value));
      expect(await secrets.get(scope, name)).toBe(value);
    }
    expect((await secrets.list()).size).toBe(9);
  });

  it('protects the directories it creates and leaves others alone', () => {
    fs.chmodSync(dir, 0o755);
    new FileBackend(file);
    new FileBackend(path.join(dir, 'new', 'secrets.json'));
    expect(fs.statSync(dir).mode & 0o777).toBe(0o755);
    expect(fs.statSync(path.join(dir, 'new')).mode & 0o777).toBe(0o700);
  });

  it.each(['[]', '{"global":[]}', '{"global":{"a":1}}', '{"global":{"a":"hunter2'])(
    'refuses the damaged file %s by name and keeps it', async (text) => {
      fs.writeFileSync(file, text);
      const backend = new FileBackend(file);
      const error = await backend.set(new Scope(), key, new SecretValue('x')).catch((e: unknown) => e);
      expect(error).toBeInstanceOf(SecretBackendError);
      expect(String(error)).toContain(file);
      expect(String(error)).not.toContain('hunter2');
      expect(fs.readFileSync(file, 'utf8')).toBe(text);
    });
});

describe('Resolver', () => {
  it('falls back to the global scope only for a missing secret', async () => {
    const backend = new FileBackend(file);
    const resolver = new Resolver(backend, {});
    await expect(resolver.resolve(key, new Scope('app'))).rejects.toThrow('scope=app');
    await backend.set(new Scope(), key, new SecretValue('shared'));
    expect(await resolver.resolve(key, new Scope('app'))).toEqual(['shared', SecretSource.GLOBAL]);
    fs.writeFileSync(file, '{');
    await expect(resolver.resolve(key, new Scope('app'))).rejects.toThrow('damaged');
  });
});
