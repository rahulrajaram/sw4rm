# 6.22. SDK Extensions Reference

SDK extensions are developer-convenience features that go beyond the normative protocol specification. See [sdk_extensions.md](../protocol/sdk_extensions.md) for the canonical extension catalog.

## Summary

Each row links to the page that documents the feature in use.

| Feature | SDKs | Primary modules | Documented at |
|---|---|---|---|
| Secret Management | Python, JavaScript/TypeScript, Rust, Common Lisp, Elixir | `secrets/`, `sw4rm.secrets`, `sw4rm_sdk::secrets`, `src/secrets.lisp`, `Sw4rm.Secrets` | [secrets example (Python)](https://github.com/rahulrajaram/sw4rm/tree/master/sdks/py_sdk/examples/secrets_example.py) |
| Negotiation Room Store | Python, JavaScript/TypeScript, Rust, Common Lisp, Elixir | `negotiation_room_store`, negotiation-room helpers | [Negotiation Room Client](negotiation-room.md) |
| Negotiation Coordinator | Python | `sw4rm.negotiation_coordinator` | [Negotiation Room Client](negotiation-room.md) |
| Shared Context Manager | Python | `sw4rm.shared_context` | [Shared Context Client](shared-context.md) |
| Feature Flags | Python | `sw4rm.feature_flags` | — (Python-only utility; not yet documented in its own page) |
| Content Types | Python | `sw4rm.content_types` | [Content Types](../protocol/content-types.md) |
| Preemption Manager | Rust | `sw4rm_sdk::runtime::preemption` | [State Machines](../architecture/state-machines.md) |
| CONTROL Message Content Types | JavaScript/TypeScript | content-type helpers and client constants | [Content Types](../protocol/content-types.md) |
| Colony / Agent Spawning | Python | `colony/` | [SW4-014: Dynamic Swarm Spawning](../protocol/extensions/SW4-014-dynamic-swarm-spawning.md) |
| LLM Integration | Python, JavaScript/TypeScript, Rust, Common Lisp, Elixir | `llm/` modules and factories | [Python README](https://github.com/rahulrajaram/sw4rm/blob/master/sdks/py_sdk/README.md#llm-clients) · [Common Lisp README](https://github.com/rahulrajaram/sw4rm/blob/master/sdks/cl_sdk/README.md#llm-client) |
| Envelope-Level Message Tracking | Python | `ActivityBuffer` | [Activity Buffer](../protocol/activity-buffer.md) |
| Extended Envelope Fields | Python, JavaScript/TypeScript, Rust | envelope builders and proto adapters | [Message Types](../protocol/messages.md) |
| Voting / Aggregation Analytics | Python, JavaScript/TypeScript, Rust, Common Lisp, Elixir | voting helpers and aggregators | [Voting Strategies](../protocol/voting-strategies.md) |
| Audit Proofs | Python, JavaScript/TypeScript, Rust, Common Lisp, Elixir | `audit` modules | [Audit Proofs](audit-proofs.md) |
| Persistence Backends | Python, JavaScript/TypeScript, Rust, Common Lisp, Elixir | JSON file stores. In Elixir and Common Lisp, nothing in the SDK uses the store on its own: your code saves and loads. The Elixir activity buffer, negotiation room, handoff and workflow helpers keep their state in memory only | [Persistence and recovery](../quickstart/persistence.md) |

## Notes

- The protocol page is the canonical source for cross-SDK extension coverage.
- Python remains the reference bar for extension behavior; SDK-specific helper differences should be explicit in the language docs.
