import { ValidationError } from './errorMapping.js';

/**
 * Turn an `http://host:port` address into the `host:port` that gRPC needs.
 *
 * The environment variables are shared with SDKs that use the URL form.
 * `https://` is kept, so that asking for TLS never ends in plaintext.
 */
export function plaintextTarget(address: string): string {
  return /^http:\/\//i.test(address) ? address.slice('http://'.length).replace(/\/+$/, '') : address;
}

// host:port or [IPv6]:port, or one of gRPC's own schemes.
const HOST_PORT = /^(?:\[[0-9a-f:.%\w]+\]|[^\s:/[\]]+):(\d{1,5})$/i;
const GRPC_SCHEME = /^(?:dns|ipv4|ipv6|unix|unix-abstract):\S+$/i;

/** The target for a client connection. Throws unless it is a plaintext `host:port`. */
export function clientTarget(address: string): string {
  if (/^https:\/\//i.test(address)) {
    throw new Error(
      `cannot connect to ${address}: this SDK has no TLS support, and it will not use an insecure connection instead. `
      + 'Pass host:port for a plaintext connection.',
    );
  }
  const target = plaintextTarget(address);
  const port = Number(HOST_PORT.exec(target)?.[1] ?? NaN);
  if (!(port >= 1 && port <= 65535) && !GRPC_SCHEME.test(target)) {
    throw new ValidationError(
      `${JSON.stringify(address)} is not a server address; expected host:port, for example localhost:50051`,
    );
  }
  return target;
}
