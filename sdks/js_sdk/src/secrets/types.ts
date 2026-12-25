import { inspect } from 'node:util'
import { SecretValidationError } from './errors.js'

export enum SecretSource {
  CLI = 'cli',
  ENV = 'env',
  SCOPED = 'scoped',
  GLOBAL = 'global',
}

export class Scope {
  /** The scope called `name`, or the global scope without one. */
  constructor(public readonly name: string | null = null) {
    // Backends store the global scope under this label.
    if (name === 'global') {
      throw new SecretValidationError('a scope cannot be named "global"; use new Scope() for the global scope')
    }
  }
  get isGlobal(): boolean { return this.name === null }
  label(): string { return this.name ?? 'global' }
}

export class SecretKey {
  constructor(public readonly key: string) {
    if (!key || key.split('.').some((p) => p.trim() === '')) {
      throw new SecretValidationError('secret key must be dotted identifiers without empty segments')
    }
  }
}

export class SecretValue {
  static MAX_LEN = 8 * 1024
  // Private, so that printing or serializing the object never shows it.
  readonly #value: string
  constructor(value: string) {
    this.#value = value
    if (value.length > SecretValue.MAX_LEN) {
      throw new SecretValidationError('secret value exceeds maximum allowed length (8KB)')
    }
  }
  get value(): string { return this.#value }
  toString(): string { return '[secret]' }
  toJSON(): string { return '[secret]' }
  [inspect.custom](): string { return '[secret]' }
}
