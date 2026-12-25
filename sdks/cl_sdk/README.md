# SW4RM Common Lisp SDK

Reference Common Lisp SDK for the SW4RM Agentic Protocol. This is one of five SDKs in this repository (Python, Rust, JavaScript, Elixir, Common Lisp) and provides a full peer implementation with idiomatic CL condition/restart error handling patterns.

## Complete wire interface

`sw4rm-sdk:protocol-client`, `call-protocol-rpc`, and `stream-protocol-rpc` cover
all 15 canonical services and 57 RPCs. Messages are keyword plists; maps are alists
and bytes are octet vectors. Use `wait-for-stream` to join a stream and surface
remote errors. This complete interface complements the older convenience clients.
Those also have a few methods whose RPC is not in the SW4RM protocol, for example
`list-providers`; the reference services answer them with `UNIMPLEMENTED`.

Native gRPC was tested on Linux x86-64 with SBCL 2.2.9 and libgrpc 1.51.1. The
loader accepts the runtime library `libgrpc.so.29` as well as `libgrpc.so`; a
separate development symlink is not required. Other platforms and native ABIs
need separate qualification.

See the [SDK parity contract](../../documentation/sdk-parity.md) for message
representations, portable idempotency, local-only helpers and verification.


## Features

- **Canonical protocol coverage**: `protocol-client` covers all 15 services and 57 RPCs
- **Condition/restart error handling**: Idiomatic CL error recovery via `with-sw4rm-error-handling`
- **Envelope helpers**: Three-ID model envelope construction with HLC timestamps
- **Activity buffer and ACK manager**: In-memory tracking of tasks and ACK stages. They
  do not survive a restart and do not detect duplicates; `json-file-persistence` saves
  records that your code passes to it, for example `(list-buffer-activities buffer)`
- **Worktree state**: Policy-driven binding management
- **Voting aggregation**: Confidence-weighted strategies for negotiation decisions
- **Secret management**: Environment and file backends; the file holds plaintext with mode 0600 and can only be written on SBCL
- **State machine**: 12-state agent lifecycle matching the protocol spec. It has no
  timers: your code has to apply the state timeouts of the spec
- **LLM client layer**: Provider-agnostic Groq/Anthropic/mock clients with adaptive rate limiting

### Receiving messages

This consumer handles its messages one by one, opens a new stream when the router
restarts, and ends cleanly on Ctrl-C:

<!-- first-example -->
```lisp
(ql:quickload '(:sw4rm-sdk :cl-json))
(use-package :sw4rm-sdk)

(defun recipient (envelope)
  "By convention, a JSON payload names its recipient in the field \"to\"."
  (ignore-errors
   (cdr (assoc :to (json:decode-json-from-string
                    (babel:octets-to-string (getf envelope :payload)))))))

(defun consume (address agent-id process)
  (let ((client (make-instance 'router-client :address address)))
    (flet ((handle (envelope)
             (when envelope             ; NIL means that the stream ended
               (when (member (recipient envelope) (list nil agent-id) :test #'equal)
                 (funcall process envelope))
               (ack-delivery client agent-id (stream-item-seq envelope)
                             :message-id (getf envelope :message-id)))))
      (unwind-protect
           (loop
             (handler-case (wait-for-stream (open-stream client agent-id #'handle))
               (rpc-error (e) (format *error-output* "~&Stream ended: ~A~%" e)))
             (sleep 1))
        (disconnect client)))))

(handler-case
    (consume "127.0.0.1:50051" "worker-1"
             (lambda (envelope)
               (format t "~&~A~%" (babel:octets-to-string (getf envelope :payload)))
               (finish-output)))
  #+sbcl (sb-sys:interactive-interrupt () (format t "~&Stopped~%")))
```

- An envelope has no recipient field. The reference router delivers each message to
  every agent that has opened a stream, except the sender. Each agent has to skip the
  messages for others, and to acknowledge them, as above.
- Call `ack-delivery` only after the side effect completes. If the handler signals an
  error, the SDK warns, leaves the message unacknowledged and goes on with the next one.
- The reference router delivers an unacknowledged message again after its lease, 30
  seconds by default, or on a new stream. A handler that takes longer gets the message
  again after it returns. `:recorded nil` means that the delivery was already
  released or is unknown.
- A router older than 0.7.0 has no `AckDelivery`. The call signals `rpc-error` with
  the status `UNIMPLEMENTED`; upgrade the router first.
- The SDK does not enforce `:ttl-ms` and does not detect duplicates. Compare
  `:idempotency-token` with your own record of finished work.

When libgrpc is unavailable, the SDK loads with a warning, and each network call
signals `rpc-error` with the status `UNIMPLEMENTED`.

### Time limits, retries and TLS

- `:timeout-ms` of a client is the time limit of a unary call, 30 seconds by default.
  Streams have none. `escalate` waits for `:timeout-seconds` of the invocation, and
  `call-tool` for `:timeout-ms` of the call.
- A call is sent once. `:retry-max-attempts 3` sends a call again if the service was
  unavailable or the time limit passed. The first attempt may have taken effect, so
  use it only for operations that may happen twice. The time limit covers all
  attempts. Each resend of an envelope has a new `:message-id`, the same
  `:idempotency-token` and the next `:retry-count`; the result of `send-envelope`
  names the ID that the router answered.
- An address is `host:port` or `http://host:port`. An `https://` address is refused
  without a TLS channel. `:tls` is `t` for the default root certificates of libgrpc,
  or a file with the certificates to trust. Client certificates are not supported:

  ```lisp
  (make-instance 'router-client
                 :address "https://router.example.org:443"
                 :channel (make-grpc-channel "https://router.example.org:443" :tls t))
  ```

### Local state

The JSON file persistence backend writes a synced temporary file, atomically
renames it, and syncs the containing directory on SBCL/POSIX. Other Common
Lisp implementations retain atomic rename but cannot claim fsync durability
without a platform-specific sync API.

- One process at a time may write a namespace of `json-file-persistence`. A second one
  gets `persistence-error`. The secret and policy files accept several writers.
  Only SBCL has these locks. On another implementation, use a file from one process.
- On SBCL, new files can only be read by their owner. Elsewhere, persistence and
  policy files get the default permissions. A damaged file is an error and stays as it is.
- SDK 0.6.0 used the plain name of a namespace as the file name. Such a file stays in
  use. If its name can also mean another namespace, as `a%2Fb.json` can mean `a%2Fb` and
  `a/b`, using `a%2Fb` is a `persistence-error` that says which file to rename.
- Property lists and structures, such as activity entries, come back as association lists.
- SDK 0.6.0 wrote characters above U+FFFF, such as emoji, in a form that JSON reads as
  other characters. If such a file has two possible readings, loading it is an error
  that says how to choose one. The file is not changed.

`aggregate-votes` returns a `score-summary` with arithmetic mean, min/max,
population standard deviation, and confidence-weighted mean. With all
confidence values zero, the weighted mean falls back to the arithmetic mean;
empty input signals an error. This follows the shared `score-summary-v1`
contract.

## Install

Requires [SBCL](http://www.sbcl.org/) and [Quicklisp](https://www.quicklisp.org/).
It is not in the Quicklisp distribution: use a clone or release archive of this
repository. On Debian or Ubuntu, install the system packages:

```bash
sudo apt-get install sbcl gcc libffi-dev libssl3 libgrpc29
```

`gcc` and `libffi-dev` build the foreign function bindings the first time you load
the SDK. `libgrpc` is needed only for network calls. On Debian 13 and Ubuntu 24.04,
the packages have the names `libgrpc29t64` and `libssl3t64`.

```lisp
;; Add the SDK to your ASDF load path, in each session or in ~/.sbclrc:
(push (truename "/path/to/sdks/cl_sdk/") asdf:*central-registry*)

;; Load the SDK
(ql:quickload :sw4rm-sdk)
```

Dependencies (resolved automatically via Quicklisp):
- `alexandria` - Common utilities
- `bordeaux-threads` - Thread portability
- `local-time` - Time handling
- `ironclad` - Cryptographic operations
- `uuid` - UUID generation
- `jonathan` - Fast JSON parsing/encoding
- `cl-ppcre` - Regular expressions
- `split-sequence`, `cl-json`, `babel` - Codec and string support
- `cffi`, `cffi-libffi` - Native gRPC bindings, including structs passed by value
- `drakma` - HTTP for optional LLM clients

## Quick Start

Start the reference services from a clone of this repository. They need Python; see
[their README](../py_sdk/reference-services/README.md):

```bash
cd sdks/py_sdk/reference-services
bash start_services.sh --local
```

Run the consumer from [Receiving messages](#receiving-messages) in one terminal, and
this sender in another:

```lisp
(ql:quickload :sw4rm-sdk)
(use-package :sw4rm-sdk)

(defvar *envelope*
  (make-envelope
   :producer-id "sender-1"
   :message-type +data+
   :content-type "application/json"
   :payload (babel:string-to-octets "{\"to\": \"worker-1\", \"text\": \"Hello\"}")))

(defvar *client* (make-instance 'router-client :address "127.0.0.1:50051"))

(let ((answer (send-envelope *client* *envelope*)))
  (if (getf answer :accepted)
      (format t "Accepted~%")
      (format t "Refused: ~A~%" (getf answer :reason))))
```

A refused message is a normal return, so check `:accepted`. The router refuses the
message if it knows no agent but the sender. It knows an agent from its first stream
on, and keeps messages for it while it has none.

## Examples

- **Echo agent**: [`examples/echo-agent.lisp`](examples/echo-agent.lisp) - Core message loop pattern with Three-ID envelopes, state transitions, and retry semantics
- **Negotiation voting**: [`examples/negotiation-voting.lisp`](examples/negotiation-voting.lisp) - Multi-agent voting and aggregation strategies
- **Secret management**: [`examples/secret-management.lisp`](examples/secret-management.lisp) - Environment and file backends behind one resolver

Run an example:

```bash
cd sdks/cl_sdk
sbcl --load examples/echo-agent.lisp
```

## Testing

Run the FiveAM test suite:

```bash
# Via Makefile (from repo root)
make test-lisp

# Directly with SBCL
cd sdks/cl_sdk
sbcl --non-interactive --load ~/quicklisp/setup.lisp \
     --eval '(push (truename ".") asdf:*central-registry*)' \
     --eval '(ql:quickload :sw4rm-sdk)' \
     --eval '(ql:quickload :fiveam)' \
     --eval '(asdf:test-system :sw4rm-sdk)'
```

Some checks are skipped unless their tool is there: the TLS test needs libgrpc and the
`openssl` command, and the wire tests need the environment variable `SW4RM_WIRE_TARGET`,
which `tests/sdk_parity/with_wire_server.py` sets.

## LLM Client

The SDK includes a provider-agnostic LLM client layer with Groq, Anthropic, and mock backends.

### Class Hierarchy

```
llm-client              ;; abstract base (CLOS class)
  groq-client           ;; Groq API (OpenAI-compatible endpoint)
  anthropic-client      ;; Anthropic Claude Messages API
  mock-llm-client       ;; deterministic responses for testing
```

All concrete clients implement the `llm-query` generic function and return response plists of the form `(:content "..." :model "..." :usage (:input-tokens N :output-tokens N))`.

### Factory Usage

The `create-llm-client` factory resolves the backend from an explicit argument, the `LLM_CLIENT_TYPE` environment variable, or defaults to `"mock"`, with a warning. The answers of the mock client are not real.

```lisp
;; Auto-detect from environment (defaults to Mock)
(defvar *llm* (create-llm-client))

;; Explicit Anthropic client with key
(defvar *llm* (create-llm-client :client-type "anthropic"
                                  :api-key "sk-ant-..."))

;; Mock client for tests -- no credentials needed
(defvar *llm* (create-llm-client :client-type "mock"))
```

### Credential Chain

Each real client resolves API keys in the same order:

1. `:api-key` constructor parameter
2. Environment variable (`GROQ_API_KEY` or `ANTHROPIC_API_KEY`)
3. Dotfile in home directory (`~/.groq` or `~/.anthropic`, first line)

If none are found, `llm-authentication-error` is signaled at construction time.

The SDK keeps keys and secrets out of its own stack frames. A backtrace still shows them
if they are literals in your code, or if you pass `set-secret` something that is not a
backend, because those frames belong to your code and to Lisp.

### Querying

```lisp
(let ((response (llm-query *llm* "Summarize the SW4RM protocol."
                           :system-prompt "You are a helpful assistant."
                           :max-tokens 1024
                           :temperature 0.7)))
  (format t "~A~%" (llm-response-content response))
  (format t "Model: ~A~%" (llm-response-model response))
  (format t "Tokens: ~A~%" (llm-response-usage response)))
```

The `:model` keyword overrides the client's default model for a single call.

### Mock Client for Testing

```lisp
;; Cycle through canned responses
(let ((client (make-mock-llm-client :responses '("alpha" "beta"))))
  (llm-query client "first")   ;; => :content "alpha"
  (llm-query client "second")  ;; => :content "beta"
  (llm-query client "third")   ;; => :content "alpha"  (cycles)
  (mock-client-call-count client)   ;; => 3
  (mock-client-call-history client) ;; list of recorded call plists
  (mock-client-reset client))       ;; reset counters

;; Dynamic responses via generator function
(let ((client (make-mock-llm-client
                :response-generator (lambda (prompt)
                                      (format nil "Echo: ~A" prompt)))))
  (llm-response-content (llm-query client "ping")))
  ;; => "Echo: ping"
```

### Rate Limiter

All real clients share a global token-bucket rate limiter (`*global-rate-limiter*`). It refills tokens at a steady rate and adaptively throttles on 429 responses.

```lisp
;; Access or create the global limiter (default: 250,000 TPM)
(get-global-rate-limiter)

;; Create a custom limiter
(make-rate-limiter :tokens-per-minute 100000
                   :reduction-factor 0.7d0
                   :recovery-factor 1.1d0
                   :cooldown-seconds 30.0d0
                   :successes-for-recovery 20
                   :max-wait-seconds 120.0d0)

;; Reset for test isolation
(reset-global-rate-limiter)
```

The limiter is thread-safe (bordeaux-threads lock) and automatically wired into Groq and Anthropic clients at construction.

### Condition Hierarchy

All LLM conditions inherit from `sw4rm-error` and integrate with `with-sw4rm-error-handling`.

| Condition | Signaled when |
|---|---|
| `llm-error` | Base condition for any LLM API failure, a redirect and an answer that was cut before any text included |
| `llm-authentication-error` | Invalid/missing API key, billing issues (401, 402, 403) |
| `llm-rate-limit-error` | Rate limit exceeded (HTTP 429) |
| `llm-timeout-error` | Request or rate-limiter wait timed out (408, 504) |

```lisp
(handler-case
    (llm-query *llm* "hello")
  (llm-rate-limit-error (c)
    (format t "Rate limited: ~A~%" (sw4rm-error-message c)))
  (llm-authentication-error (c)
    (format t "Auth failed: ~A~%" (sw4rm-error-message c)))
  (llm-error (c)
    (format t "LLM error: ~A~%" (sw4rm-error-message c))))
```

### Environment Variables

| Variable | Purpose | Default |
|---|---|---|
| `LLM_CLIENT_TYPE` | Factory backend (`"groq"`, `"anthropic"`, `"mock"`) | `"mock"` |
| `LLM_DEFAULT_MODEL` | Override default model for factory | per-client default |
| `GROQ_API_KEY` | Groq API key | none |
| `GROQ_DEFAULT_MODEL` | Groq model override | `openai/gpt-oss-120b` |
| `ANTHROPIC_API_KEY` | Anthropic API key | none |
| `ANTHROPIC_DEFAULT_MODEL` | Anthropic model override | `claude-sonnet-5-6` |

### Running LLM Tests

```bash
cd sdks/cl_sdk
sbcl --load test/run-llm-tests.lisp
```

The tests use the mock client and local servers. They need no API key.

## Architecture

The SDK follows the same layered pattern as the other SW4RM SDKs:

- **`src/`** - Core modules (constants, envelope, state machine, activity buffer, worktree, voting, persistence, errors)
- **`src/llm/`** - LLM client layer (base, factory, Groq, Anthropic, mock, rate limiter)
- **`src/clients/`** - Service clients for all protocol RPCs
- **`test/`** - FiveAM test suite
- **`examples/`** - Runnable example scripts

## Operational Contracts

For production deployments, see the **[Operational Contracts](../docs/OPERATIONAL_CONTRACTS.md)** documentation, which defines:

- Connection timeouts and keep-alive settings
- Retry policies and error handling
- Data consistency guarantees
- Idempotency contracts
- State persistence guarantees

These are protocol-level contracts that all SW4RM SDKs honor.

## Links

- Top-level README (overview and API): [`../../README.md`](../../README.md)
- Local reference services: [`../py_sdk/reference-services/README.md`](../py_sdk/reference-services/README.md)
- Operational Contracts: [`../docs/OPERATIONAL_CONTRACTS.md`](../docs/OPERATIONAL_CONTRACTS.md)
- Python SDK: [`../py_sdk/README.md`](../py_sdk/README.md)
- Rust SDK: [`../rust_sdk/README.md`](../rust_sdk/README.md)
- JavaScript SDK: [`../js_sdk/README.md`](../js_sdk/README.md)

## License

Apache License 2.0, see [LICENSE](LICENSE).
