import { mkdirSync, readFileSync, existsSync, chmodSync } from 'node:fs'
import { replaceFileSync } from '../../internal/files.js'
import { join, dirname } from 'node:path'
import type { SecretsBackend } from '../backend.js'
import { SecretBackendError, SecretNotFound, SecretPermissionError } from '../errors.js'
import { Scope, SecretKey, SecretValue } from '../types.js'

function defaultPath(): string {
  const isWin = process.platform === 'win32'
  if (isWin) {
    const base = process.env.APPDATA || join(process.env.USERPROFILE || '', 'AppData', 'Roaming')
    return join(base, 'sw4rm', 'secrets.json')
  }
  const xdg = process.env.XDG_CONFIG_HOME
  const base = xdg && xdg.length > 0 ? xdg : join(process.env.HOME || '', '.config')
  return join(base, 'sw4rm', 'secrets.json')
}

type Buckets = Record<string, Record<string, string>>

/** A copy without a prototype, so that no key has a built-in meaning. */
function plain<T>(value: unknown): Record<string, T> {
  if (typeof value !== 'object' || value === null || Array.isArray(value)) {
    throw new Error('expected an object')
  }
  return Object.assign(Object.create(null), value)
}

function parseBuckets(text: string): Buckets {
  const buckets = plain<Record<string, string>>(JSON.parse(text))
  for (const scope of Object.keys(buckets)) {
    buckets[scope] = plain<string>(buckets[scope])
    if (!Object.values(buckets[scope]).every((secret) => typeof secret === 'string')) {
      throw new Error('expected string values')
    }
  }
  return buckets
}

/** Stores secrets as plain text in a file that only its owner can read. */
export class FileBackend implements SecretsBackend {
  private path: string
  constructor(path?: string) {
    this.path = path ?? defaultPath()
    // The mode applies only to directories that this call creates.
    mkdirSync(dirname(this.path), { recursive: true, mode: 0o700 })
    if (!existsSync(this.path)) {
      this.safeWrite({})
      this.enforceFilePerms()
    } else {
      this.enforceFilePerms()
    }
  }

  private enforceFilePerms() {
    if (process.platform !== 'win32') {
      try { chmodSync(this.path, 0o600) } catch (e: any) { throw new SecretPermissionError(String(e)) }
    }
  }

  private safeWrite(obj: Buckets) {
    try {
      replaceFileSync(this.path, JSON.stringify(obj, null, 2), 0o600)
      this.enforceFilePerms()
    } catch (e: any) {
      throw new SecretBackendError(String(e))
    }
  }

  private load(): Buckets {
    let text: string
    try {
      text = readFileSync(this.path, { encoding: 'utf8' })
    } catch (e: any) {
      if (e.code === 'ENOENT') return Object.create(null)
      throw new SecretBackendError(`cannot read the secrets file ${this.path}: ${e.code}`)
    }
    try {
      return parseBuckets(text)
    } catch {
      // The parser's message could quote a secret.
      throw new SecretBackendError(`the secrets file ${this.path} is damaged`)
    }
  }

  async set(scope: Scope, key: SecretKey, value: SecretValue): Promise<void> {
    const data = this.load()
    const bucket = (data[scope.label()] ??= Object.create(null))
    bucket[key.key] = value.value
    this.safeWrite(data)
  }

  async get(scope: Scope, key: SecretKey): Promise<string> {
    const data = this.load()
    const v = data[scope.label()]?.[key.key]
    if (v == null) throw new SecretNotFound(scope.label(), key.key)
    return v
  }

  async list(scope?: Scope | null): Promise<Map<[string | null, string], string>> {
    const data = this.load()
    const out = new Map<[string | null, string], string>()
    if (scope) {
      for (const [k, v] of Object.entries(data[scope.label()] || {})) out.set([scope.name, k], v)
      return out
    }
    for (const [s, bucket] of Object.entries(data)) {
      for (const [k, v] of Object.entries(bucket)) out.set([s === 'global' ? null : s, k], v)
    }
    return out
  }
}
