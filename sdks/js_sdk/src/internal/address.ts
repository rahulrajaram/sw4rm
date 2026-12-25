/**
 * Turn an `http://host:port` address into the `host:port` that gRPC needs.
 *
 * The environment variables are shared with SDKs that use the URL form.
 * `https://` is kept, so that asking for TLS never ends in plaintext.
 */
export function plaintextTarget(address: string): string {
  return /^http:\/\//i.test(address) ? address.slice('http://'.length).replace(/\/+$/, '') : address;
}

/** The target for a client connection. Throws if the address asks for TLS. */
export function clientTarget(address: string): string {
  if (/^https:\/\//i.test(address)) {
    throw new Error(
      `cannot connect to ${address}: this SDK has no TLS support, and it will not use an insecure connection instead. `
      + 'Pass host:port for a plaintext connection.',
    );
  }
  return plaintextTarget(address);
}
