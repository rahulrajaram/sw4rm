# 4. Use Cases

Two designs that use SW4RM. They are sketches: the repository has no ready implementation of either. Parts marked **you build** are not in the SDKs or reference services.

Related resources: [Examples overview](./index.md) · [Deployment Patterns](./deployment.md)

## 4.1 DevOps Automation and Infrastructure Orchestration

Agents run the stages of a deployment and ask a person before the risky ones.

The core flow: a pipeline agent receives each stage as a router delivery, runs the deployment step, escalates a gate to HITL when approval is required, and only then acknowledges delivery — so a crash before acknowledgement redelivers the stage instead of losing it.

- From SW4RM: durable delivery, the approval and worktree messages, audit proofs for envelopes.
- **You build:** the deployment steps (Git, Kubernetes), the approval service and its user interface, the pipeline state, and the audit log storage.
- Architectural reference: approvals and policies in the [HITL client](../clients/hitl.md), repository context in the [Worktree client](../clients/worktree.md), delivery semantics in [Acknowledgements](../protocol/acks.md).

## 4.2 Data Processing and ETL Pipeline Management

Agents process records with handlers that are safe to repeat, and keep failed records for review.

The core flow: records arrive as at-least-once router deliveries, an idempotency token (or a persisted activity buffer) suppresses reprocessing of completed work, and records that exhaust retries are saved to your own failure store and then released with a permanent-failure acknowledgement. The reference routers have no dead letter queue, so an unsaved record is lost.

- From SW4RM: redelivery after a crash, and duplicate detection by idempotency token.
- **You build:** the record handlers, checkpoints, schema changes, quality checks, data lineage and the failure store.
- Architectural reference: delivery and redelivery in the [Router client](../clients/router.md), deduplication in the [Activity buffer](../protocol/activity-buffer.md), operator-side DLQ rules in [Error Handling Patterns](../clients/error-handling.md).

## 4.3 Where to Start


- Run example agents locally: see [Running the Examples](./index.md) and `sdks/py_sdk/examples/` (equivalents in `sdks/js_sdk/`, `sdks/rust_sdk/`, `sdks/cl_sdk/`, `sdks/ex_sdk/`).
- Map requirements to primitives: approvals (HITL), repository context (Worktree), durable delivery (Router/ACK), and observability (audit).
- To run the services, see [Deployment Patterns](./deployment.md).
