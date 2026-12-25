# SW4RM

A coordination protocol and SDK toolkit for independently implemented agents.

[![Python CI](https://github.com/rahulrajaram/sw4rm/actions/workflows/ci-python.yml/badge.svg)](https://github.com/rahulrajaram/sw4rm/actions/workflows/ci-python.yml)
[![Rust CI](https://github.com/rahulrajaram/sw4rm/actions/workflows/ci-rust.yml/badge.svg)](https://github.com/rahulrajaram/sw4rm/actions/workflows/ci-rust.yml)
[![JS CI](https://github.com/rahulrajaram/sw4rm/actions/workflows/ci-js.yml/badge.svg)](https://github.com/rahulrajaram/sw4rm/actions/workflows/ci-js.yml)

## What is this?

SW4RM gives agents a common vocabulary for messages, handoffs, proposals, review
votes, and decisions. Applications supply the agents and their work; SDKs expose
the protocol in Python, JavaScript/TypeScript, Rust, Elixir, and Common Lisp.

The repository includes Python reference services for Registry, Router, Scheduler,
NegotiationRoom, Handoff, and Workflow. Handoff and Workflow keep their state in
memory and lose it on restart. The Scheduler records tasks but does not run them. Other protocol services have contracts and client
helpers but no reference backend. See [implementation coverage](https://github.com/rahulrajaram/sw4rm/blob/master/documentation/protocol/implementation.md)
before choosing a deployment architecture. This is an experimental toolkit,
with a narrower implemented surface than the full specification.

Since version 0.7.0 the router requires consumer delivery acknowledgements.
Read [release status and migration](https://github.com/rahulrajaram/sw4rm/blob/master/documentation/release-status.md) before
mixing SDK/server versions.

## Features

- A typed protobuf contract for messages and coordination operations.
- A Python reference router with SQLite-backed pending deliveries, explicit
  consumer acknowledgements, and redelivery after disconnect or lease expiry.
- A negotiation-room service that persists proposals, votes, and decisions.
- Local score aggregation, quorum, handoff, cancellation, and workflow helpers,
  with language-specific APIs and per-SDK tests.
- Persistent activity buffers with explicit failure handling on supported
  backends. Applications remain responsible for idempotent external effects.
- An [A2A gateway](https://github.com/rahulrajaram/sw4rm/blob/master/a2a_gateway/README.md) exposing a subset of task operations.

The [generated release reference](https://github.com/rahulrajaram/sw4rm/blob/master/documentation/reference/release-contract.md)
lists the actual RPCs and every version carrier. Counts are generated from source;
passing test counts are reported by CI rather than copied into this README.

## Installation

Until 0.7.0 is published, these commands install 0.6.0. The Elixir line needs 0.7.0.

```bash
pip install sw4rm-sdk          # Python
npm install @sw4rm/js-sdk      # JavaScript/TypeScript
cargo add sw4rm-sdk            # Rust
```

```elixir title="Illustrative: a line for mix.exs"
# mix.exs: deps/0
[{:sw4rm_sdk, "~> 0.7.0"}]
```

The packages contain the client libraries. The reference servers run from a
checkout of this repository; use the tag of the version that you installed. To
work on the SDK itself, set up the checkout for Python:

```bash
python -m pip install -e ".[dev,test]"
python scripts/smoke_protos.py
```

| SDK | Setup, API, and tests |
|---|---|
| Python | [SDK README](https://github.com/rahulrajaram/sw4rm/blob/master/sdks/py_sdk/README.md) |
| JavaScript/TypeScript | [SDK README](https://github.com/rahulrajaram/sw4rm/blob/master/sdks/js_sdk/README.md) |
| Rust | [SDK README](https://github.com/rahulrajaram/sw4rm/blob/master/sdks/rust_sdk/README.md) |
| Elixir | [SDK README](https://github.com/rahulrajaram/sw4rm/blob/master/sdks/ex_sdk/README.md) |
| Common Lisp | [SDK README](https://github.com/rahulrajaram/sw4rm/blob/master/sdks/cl_sdk/README.md) |

Common Lisp is loaded as an ASDF system from the checkout; the linked README
states its transport and persistence platform requirements. A package version
does not imply identical runtime implementations or, beyond the activity files of Python, JavaScript and Rust, interchangeable snapshot files.

## Quick start

Start the Python reference stack from a prepared source checkout:

```bash
cd sdks/py_sdk/reference-services
bash start_services.sh --local
```

Or build the container stack from the repository root. It publishes the A2A
gateway, so Compose stops with an error unless `A2A_API_KEY` is set:

```bash
export A2A_API_KEY="$(openssl rand -hex 32)"
docker compose up --build -d
```

A2A clients send that value as `Authorization: Bearer <key>`. Keep it set, or put
it in an untracked `.env` file: later commands such as `docker compose down` need it too.

The usual stack runs Registry on 50052, Router on 50051, Scheduler on 50053, and
the A2A gateway on 8080. NegotiationRoom is a separate service.
Follow [Your first agent](https://github.com/rahulrajaram/sw4rm/blob/master/documentation/quickstart/first-agent.md) for a producer
and consumer that explicitly acknowledge deliveries. Registry registration alone
does not demonstrate completed work.

## Delivery and recovery

A consumer preserves `StreamItem.seq`, completes processing or durably transfers
responsibility, and calls `AckDelivery`. The router retains unacknowledged rows
for redelivery. Application ACK stages such as `READ` and `FULFILLED` report
progress separately; they do not release a delivery row.

This is at-least-once delivery. If an external side effect succeeds and the
consumer dies before persisting completion, the effect may happen again.
A deduplication token alone cannot close that transaction boundary. See
[the router contract](https://github.com/rahulrajaram/sw4rm/blob/master/documentation/clients/router.md) and
[recovery limits](https://github.com/rahulrajaram/sw4rm/blob/master/documentation/release-status.md).

## Protocol, architecture, and configuration

- [Overview](https://github.com/rahulrajaram/sw4rm/blob/master/documentation/overview.md): concepts and operating boundaries.
- [Specification](https://github.com/rahulrajaram/sw4rm/blob/master/documentation/protocol/spec.md): normative requirements.
- [Implementation coverage](https://github.com/rahulrajaram/sw4rm/blob/master/documentation/protocol/implementation.md): service-backed and local features.
- [SDK clients](https://github.com/rahulrajaram/sw4rm/blob/master/documentation/clients/index.md): language-specific APIs.
- [Examples](https://github.com/rahulrajaram/sw4rm/blob/master/documentation/examples/index.md): runnable and illustrative examples.
- [A2A gateway](https://github.com/rahulrajaram/sw4rm/blob/master/a2a_gateway/README.md): implemented HTTP/JSON-RPC endpoints.

The default reference deployment assumes a trusted environment. Identity fields
are not authentication, and the repository does not supply replicated consensus
or a general production authorization boundary. Configure storage, authentication,
TLS, and process supervision for the application being deployed.

## CLI reference

The Python package installs a local diagnostic command. It checks generated
bindings and reports configured addresses; it does not contact services.

```text
usage: sw4rm-doctor [-h] [--version]

Check local SDK bindings and configured service addresses; does not contact
servers.

options:
  -h, --help  show this help message and exit
  --version   show program's version number and exit
```

Run the command without arguments for its JSON diagnostic result.

## Development and documentation checks

With the existing development dependencies installed:

```bash
python scripts/release_contract.py
python scripts/check_documentation.py
python scripts/smoke_protos.py
python -m pytest -q sdks/py_sdk/tests
```

The release-contract check covers all five SDK versions, exported versions,
lockfiles, packaged proto copies, and generated reference pages. The Elixir SDK
takes its exported version from `mix.exs`, which the check reads. Behavioral
parity is exercised by SDK tests and shared conformance vectors. Documentation
CI runs on source changes too. See [documentation maintenance](https://github.com/rahulrajaram/sw4rm/blob/master/documentation/documentation-contract.md)
for updating generated material and testing drift detection.

For the Python package, generate the protobuf bindings, then build and import the
artifact before publishing. The bindings are not tracked, and the build does not
generate them:

```bash
python scripts/smoke_protos.py
python -m build
python scripts/check_python_artifact.py dist/*.whl
```

## Release

Use the version tool to prepare a local release candidate:

```bash
python scripts/bump_version.py X.Y.Z
python scripts/release_contract.py
```

Publishing is tag-driven and requires explicit maintainer review. The release
workflows generate/check package contents before upload. No release is implied by
a manifest bump. See [RELEASES](https://github.com/rahulrajaram/sw4rm/blob/master/RELEASES.md), [CONTRIBUTING](https://github.com/rahulrajaram/sw4rm/blob/master/CONTRIBUTING.md) and
[release migration](https://github.com/rahulrajaram/sw4rm/blob/master/documentation/release-status.md).

## Security

Report a vulnerability privately; see the [security policy](https://github.com/rahulrajaram/sw4rm/blob/master/SECURITY.md).

## License

[Apache License 2.0](https://github.com/rahulrajaram/sw4rm/blob/master/LICENSE).
