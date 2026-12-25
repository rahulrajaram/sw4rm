# 2.1 Installation

The SDKs are on the public registries:

```bash
pip install sw4rm-sdk
npm install @sw4rm/js-sdk
cargo add sw4rm-sdk
```

For Elixir, add `{:sw4rm_sdk, "~> 0.7.0"}` to `deps` in `mix.exs`. Common Lisp is
loaded from a source checkout.

The packages contain only the libraries. The reference servers run from a source
checkout, and installing a package does not upgrade them. Use the same version for
both; see [release status and migration](../release-status.md).

Install only the toolchains you need. The repo checkout is the source of truth for local example runs and proto generation.

## Supported Toolchains

| SDK | Minimum | Install |
|---|---|---|
| Python | 3.9+ for the package. 3.11 or later for the services and the A2A gateway. The package is tested with 3.9, 3.12 and 3.14, the services with 3.12 and 3.14, the gateway with 3.12 | Editable install from the repo root |
| Rust | 1.89 | Cargo install or local cargo run |
| JavaScript/TypeScript | Node.js 20+ | npm install in `sdks/js_sdk` |
| Common Lisp | Tested with SBCL 2.2.9 | Load the ASDF system from `sdks/cl_sdk` |
| Elixir | Elixir 1.16+ | Work from the local `sdks/ex_sdk` checkout with `mix` |

## Supported Platforms

Everything is developed and tested on Linux x86-64. The Python and JavaScript
packages contain no native code of their own and may work elsewhere, but nobody has
tested macOS, Windows or ARM. On Windows, use WSL 2. The start and stop scripts of
the reference services need Bash.

## Repo Setup

```bash
make protos
```

Run that once from the repository root if your SDK or example depends on generated protobufs.

## Python

```bash
cd sdks/py_sdk
python -m pip install -e ".[dev]"
python examples/echo_agent.py --agent-id echo-1
```

## Rust

```bash
cd sdks/rust_sdk
cargo run --example echo_agent
```

This example runs by itself. An agent that uses `AgentRuntime` needs the Registry, the
Router and the Scheduler to be running, or it does not start.

## JavaScript / TypeScript

```bash
cd sdks/js_sdk
npm install
npx tsx examples/echoAgent.ts --agent-id echo-1
```

## Common Lisp

Install [Quicklisp](https://www.quicklisp.org/) first; it fetches the dependencies.
The first load builds native bindings, which needs `gcc` and `libffi-dev`. Network calls
also need the libgrpc runtime library.

```bash
cd sdks/cl_sdk
sbcl --load ~/quicklisp/setup.lisp \
     --eval '(push (truename ".") asdf:*central-registry*)' \
     --eval '(load "examples/echo-agent.lisp")'
```

## Elixir

```bash
cd sdks/ex_sdk
mix deps.get
mix run examples/basic_agent.exs
mix run examples/handoff.exs
```

## Notes

- Use the example matrix in `../examples/index.md` to pick the smallest runnable demo for a feature.
- Python remains the recommended first install path for new users.
