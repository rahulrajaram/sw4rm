# Security policy

## Report a vulnerability

Report it privately through GitHub: open the
[Security tab](https://github.com/rahulrajaram/sw4rm/security/advisories/new) of
this repository and choose "Report a vulnerability". Do not open a public issue.

Tell us which SDK or service and version is affected, what an attacker can do,
and how to reproduce it. We will answer in the private report, and publish an
advisory when a fixed version is available.

## Supported versions

Only the latest minor version gets security fixes, in all five SDKs. Because
the project is before 1.0, the fix may be released as a new minor version.

## What to expect from this software

The reference services are for development and trusted networks:

- They do not verify who an agent is, unless you turn on the optional JWT check.
- Every known agent receives every message, except the one that sent it. Only an ACK
  goes to one agent: the producer of the message that it names.
- They use no TLS. Put a TLS proxy in front of them if traffic leaves the machine.

This behaviour is documented and is not a vulnerability by itself. A way around a
limit that the documentation does promise is one. Examples are the JWT check, the
gateway's bearer token, and the opt-in for demo agents to run commands.
