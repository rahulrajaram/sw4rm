import { ValidationError } from './errorMapping.js';

/** Throw unless `id` is a non-empty string. */
export function requireId(name: string, id: unknown): asserts id is string {
  if (typeof id !== 'string' || id === '') throw new ValidationError(`${name} must not be empty`);
}
