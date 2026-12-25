# 6.14. Negotiation Room Client

The Negotiation Room Client implements the producer-critic-coordinator pattern for multi-agent artifact approval. Use it to:

- Submit artifacts for review.
- Collect critic votes.
- Aggregate votes and store final decisions.
- Wait for decisions or inspect proposals.

The client is SDK-local and backed by a pluggable `NegotiationRoomStore`. Python and JS/TS default to a shared in-memory store per process, while Rust `new()` creates an isolated store. For remote `NegotiationRoomService` calls, use the [complete wire interface](../sdk-parity.md). The Python reference implementation supplies that service separately from the local helpers.

## 6.14.1. Data Model

Field names are snake_case in Python/Rust and camelCase in JS/TS.

### ArtifactType values

| Value | Description |
|-------|-------------|
| `ARTIFACT_TYPE_UNSPECIFIED` | Unspecified artifact type |
| `REQUIREMENTS` | Requirements documentation |
| `PLAN` | Planning artifacts |
| `CODE` | Code artifacts |
| `DEPLOYMENT` | Deployment artifacts |

### DecisionOutcome values

| Value | Description |
|-------|-------------|
| `DECISION_OUTCOME_UNSPECIFIED` | Unspecified outcome |
| `APPROVED` | Artifact approved |
| `REVISION_REQUESTED` | Revision requested |
| `ESCALATED_TO_HITL` | Escalated to human-in-the-loop |

### NegotiationProposal fields

| Field | Type | Description |
|-------|------|-------------|
| `artifact_type` | enum | Artifact category (`ArtifactType`) |
| `artifact_id` | string | Unique artifact identifier |
| `producer_id` | string | Agent ID of the producer |
| `artifact` | bytes | Binary artifact payload |
| `artifact_content_type` | string | MIME/content type |
| `requested_critics` | list[string] | Critic agent IDs |
| `negotiation_room_id` | string | Negotiation room identifier |
| `created_at` | datetime | Creation timestamp (auto-set if omitted) |

### NegotiationVote fields

| Field | Type | Description |
|-------|------|-------------|
| `artifact_id` | string | Artifact identifier |
| `critic_id` | string | Critic agent ID |
| `score` | float | Score (0.0-10.0) |
| `confidence` | float | Confidence (0.0-1.0) |
| `passed` | bool | Whether artifact meets minimum criteria |
| `strengths` | list[string] | Strengths noted by critic |
| `weaknesses` | list[string] | Weaknesses noted by critic |
| `recommendations` | list[string] | Suggestions for improvement |
| `negotiation_room_id` | string | Negotiation room identifier |
| `voted_at` | datetime | Vote timestamp (auto-set if omitted) |

### AggregatedScore fields

| Field | Type | Description |
|-------|------|-------------|
| `mean` | float | Arithmetic mean score |
| `min_score` | float | Minimum score |
| `max_score` | float | Maximum score |
| `std_dev` | float | Standard deviation |
| `weighted_mean` | float | Confidence-weighted mean |
| `vote_count` | int | Number of votes |

### NegotiationDecision fields

| Field | Type | Description |
|-------|------|-------------|
| `artifact_id` | string | Artifact identifier |
| `outcome` | enum | Final decision (`DecisionOutcome`) |
| `votes` | list[NegotiationVote] | Full vote list |
| `aggregated_score` | AggregatedScore | Statistical summary |
| `policy_version` | string | Policy version used |
| `reason` | string | Human-readable rationale |
| `negotiation_room_id` | string | Negotiation room identifier |
| `decided_at` | datetime | Decision timestamp (auto-set if omitted) |

## 6.14.2. Constructors

### Python

`NegotiationRoomClient(store: NegotiationRoomStore | None = None)`

- `store`: Optional storage backend. If omitted, uses a shared in-memory store within the process.

### JavaScript/TypeScript

`new NegotiationRoomClient(options?: { store?: NegotiationRoomStore })`

- `options.store`: Optional storage backend. If omitted, uses a shared in-memory store within the process.

### Rust

`NegotiationRoomClient::new() -> NegotiationRoomClient`

- Creates a new client with an isolated in-memory store.

`NegotiationRoomClient::with_store(store: Arc<dyn NegotiationRoomStore>) -> NegotiationRoomClient`

- Uses a shared store for producer/critic/coordinator coordination.

## 6.14.3. Key Methods

### Default store helpers (Python)

`get_default_store() -> InMemoryNegotiationRoomStore`

- Returns the shared in-memory store used when constructing `NegotiationRoomClient()` without a store.
- Useful for explicitly sharing state across multiple client instances in the same process.

`reset_default_store() -> None`

- Clears the default store singleton (primarily for tests).
- The next `NegotiationRoomClient()` without a store will allocate a fresh in-memory store.

### `submit_proposal` / `submitProposal`

**Python**
`submit_proposal(proposal: NegotiationProposal) -> str`

**JavaScript/TypeScript**
`submitProposal(proposal: NegotiationProposal): Promise<string>`

**Rust**
`submit_proposal(&self, proposal: NegotiationProposal) -> Result<String>`

### `submit_vote` / `submitVote`

**Python**
`submit_vote(vote: NegotiationVote) -> None`

**JavaScript/TypeScript**
`submitVote(vote: NegotiationVote): Promise<void>`

**Rust**
`submit_vote(&self, vote: NegotiationVote) -> Result<()>`

### `get_votes` / `getVotes`

**Python**
`get_votes(artifact_id: str) -> list[NegotiationVote]`

**JavaScript/TypeScript**
`getVotes(artifactId: string): Promise<NegotiationVote[]>`

**Rust**
`get_votes(&self, artifact_id: &str) -> Result<Vec<NegotiationVote>>`

### `get_decision` / `getDecision`

**Python**
`get_decision(artifact_id: str) -> NegotiationDecision | None`

**JavaScript/TypeScript**
`getDecision(artifactId: string): Promise<NegotiationDecision | null>`

**Rust**
`get_decision(&self, artifact_id: &str) -> Result<Option<NegotiationDecision>>`

### `store_decision` / `storeDecision`

**Python**
`store_decision(decision: NegotiationDecision) -> None`

**JavaScript/TypeScript**
`storeDecision(decision: NegotiationDecision): Promise<void>`

**Rust**
`store_decision(&self, decision: NegotiationDecision) -> Result<()>`

### `wait_for_decision` / `waitForDecision`

**Python**
`wait_for_decision(artifact_id: str, timeout_s: float = 30.0, poll_interval_s: float = 0.1) -> NegotiationDecision`

**JavaScript/TypeScript**
`waitForDecision(artifactId: string, timeoutMs: number = 30000, pollIntervalMs: number = 100): Promise<NegotiationDecision>`

**Rust**
`wait_for_decision(&self, artifact_id: &str, timeout: Duration) -> Result<NegotiationDecision>`

### `get_proposal` / `getProposal`

**Python**
`get_proposal(artifact_id: str) -> NegotiationProposal | None`

**JavaScript/TypeScript**
`getProposal(artifactId: string): Promise<NegotiationProposal | null>`

**Rust**
`get_proposal(&self, artifact_id: &str) -> Result<Option<NegotiationProposal>>`

### `list_proposals` / `listProposals`

**Python**
`list_proposals(negotiation_room_id: str | None = None) -> list[NegotiationProposal]`

**JavaScript/TypeScript**
`listProposals(negotiationRoomId?: string): Promise<NegotiationProposal[]>`

**Rust**
`list_proposals(&self, negotiation_room_id: Option<&str>) -> Result<Vec<NegotiationProposal>>`

## 6.14.4. Custom Coordinator Guide

```mermaid
sequenceDiagram
    autonumber
    participant Pr as Producer
    participant Cr as Critics (1..N)
    participant Co as Coordinator
    Pr->>Co: submit_proposal (NegotiationProposal)
    Cr->>Co: submit_vote (NegotiationVote)
    note over Co: aggregate votes via a<br/>VotingAggregator strategy
    Co->>Co: store_decision (NegotiationDecision)
    Pr->>Co: wait_for_decision (artifact_id, timeout)
    Co-->>Pr: NegotiationDecision
```

**No RPC records a decision.** `GetDecision` and `WaitForDecision` of the reference
service find one only if code in the server's own process called `store_decision`. The
SDKs' `NegotiationRoomClient` works on a store in your process, so the producer, the
critics and the coordinator must share that process or store. The Elixir room is one
process too, and has no function that waits. In Common Lisp, every method of
`negotiation-room-client` signals `UNIMPLEMENTED`; use `in-memory-negotiation-room-store`.
If your agents run apart, send the decision to them in a message through the
[Router](router.md).

Coordinator agents typically:

- Fetch all votes for an artifact.
- Aggregate scores to apply a decision policy.
- Store the final decision for producers to retrieve.

Python example:

```python title="Illustrative: needs the proposal and votes from the steps above"
from sw4rm.clients import NegotiationRoomClient
from sw4rm.negotiation_types import (
    DecisionOutcome,
    NegotiationDecision,
    aggregate_votes,
)

client = NegotiationRoomClient()
votes = client.get_votes("artifact-123")
aggregated = aggregate_votes(votes)

decision = NegotiationDecision(
    artifact_id="artifact-123",
    outcome=DecisionOutcome.APPROVED,
    votes=votes,
    aggregated_score=aggregated,
    policy_version="policy-1",
    reason="Meets approval threshold",
    negotiation_room_id="room-1",
)

client.store_decision(decision)
```

For advanced policies, use the voting strategies in `sw4rm.voting` (Python) or `sw4rm_sdk::voting` (Rust) before storing a decision.

## 6.14.5. Voting Strategies

The voting helpers expose multiple aggregation strategies. Each strategy returns an `AggregatedScore` with the strategy result stored in `weighted_mean`.

### SimpleAverageAggregator

- Use when you want a transparent baseline.
- Computes the arithmetic mean across scores.
- Ignores critic confidence values (`weighted_mean == mean`).

### ConfidenceWeightedAggregator (recommended)

- Use for default negotiation room decisions.
- Weights each score by its critic confidence.
- Falls back to the simple mean if all confidences are zero.

Formula:

```
weighted_mean = sum(score_i * confidence_i) / sum(confidence_i)
```

### MajorityVoteAggregator

- Use for binary go/no-go reviews.
- Counts pass vs fail votes and maps the majority outcome to a score.

Score mapping:

- All passed: 10.0
- Majority passed (>50%): 7.5
- Tie: 5.0
- Majority failed (>50%): 2.5
- All failed: 0.0

Elixir's `MajorityVote` returns the winning vote and the counts, not a score.

### BordaCountAggregator

- Use when you want to reduce outlier influence.
- Ranks scores from highest to lowest and assigns Borda points by position
  (`n` points for the highest scored vote down to `1` for the lowest).
- The resulting `weighted_mean` is the Borda-points-weighted mean of the
  actual scores, so it depends on the vote scores, not just the vote count.
- The Lisp and Elixir SDKs implement classic Borda over ranked preference
  lists (`vote.choice`) — a distinct input format producing per-choice
  winners.

### Strategy Selection Guide

| Scenario | Recommended strategy |
|----------|----------------------|
| General purpose | ConfidenceWeightedAggregator |
| Binary approval | MajorityVoteAggregator |
| Outlier resistance | BordaCountAggregator |
| Baseline comparison | SimpleAverageAggregator |

### Python Example: Swapping Strategies

```python
from sw4rm.negotiation_types import NegotiationVote
from sw4rm.voting import (
    VotingAggregator,
    SimpleAverageAggregator,
    ConfidenceWeightedAggregator,
    MajorityVoteAggregator,
    BordaCountAggregator,
)

votes = [
    NegotiationVote(
        artifact_id="artifact-123",
        critic_id="critic-1",
        score=8.5,
        confidence=0.9,
        passed=True,
        strengths=["Clear API"],
        weaknesses=["Missing edge cases"],
        recommendations=["Add retries"],
        negotiation_room_id="room-1",
    ),
    NegotiationVote(
        artifact_id="artifact-123",
        critic_id="critic-2",
        score=6.5,
        confidence=0.6,
        passed=False,
        strengths=["Readable code"],
        weaknesses=["No tests"],
        recommendations=["Add unit tests"],
        negotiation_room_id="room-1",
    ),
]

strategies = [
    ("simple", SimpleAverageAggregator()),
    ("confidence", ConfidenceWeightedAggregator()),
    ("majority", MajorityVoteAggregator()),
    ("borda", BordaCountAggregator()),
]

for name, strategy in strategies:
    aggregator = VotingAggregator(strategy)
    aggregated = aggregator.aggregate(votes)
    print(name, aggregated.weighted_mean)
```

## 6.14.6. Usage Examples

=== "Python"
    ```python
    from sw4rm.clients import NegotiationRoomClient
    from sw4rm.negotiation_types import (
        ArtifactType,
        DecisionOutcome,
        NegotiationDecision,
        NegotiationProposal,
        NegotiationVote,
        aggregate_votes,
    )

    client = NegotiationRoomClient()

    proposal = NegotiationProposal(
        artifact_type=ArtifactType.CODE,
        artifact_id="code-123",
        producer_id="agent-producer",
        artifact=b"def hello(): pass",
        artifact_content_type="text/x-python",
        requested_critics=["critic-1"],
        negotiation_room_id="room-1",
    )

    client.submit_proposal(proposal)

    vote = NegotiationVote(
        artifact_id="code-123",
        critic_id="critic-1",
        score=8.5,
        confidence=0.9,
        passed=True,
        strengths=["Clean structure"],
        weaknesses=["Missing tests"],
        recommendations=["Add unit tests"],
        negotiation_room_id="room-1",
    )

    client.submit_vote(vote)

    # The coordinator decides. Nothing in the room decides by itself.
    votes = client.get_votes("code-123")
    client.store_decision(NegotiationDecision(
        artifact_id="code-123",
        outcome=DecisionOutcome.APPROVED,
        votes=votes,
        aggregated_score=aggregate_votes(votes),
        policy_version="policy-1",
        reason="Meets approval threshold",
        negotiation_room_id="room-1",
    ))

    decision = client.wait_for_decision("code-123", timeout_s=10.0)
    print(decision.outcome)
    ```

=== "JavaScript/TypeScript"
    ```ts title="Illustrative: only the Python samples are run in CI"
    import {
      NegotiationRoomClient,
      ArtifactType,
      DecisionOutcome,
      aggregateVotes,
    } from '@sw4rm/js-sdk';

    const client = new NegotiationRoomClient();

    await client.submitProposal({
      artifactType: ArtifactType.CODE,
      artifactId: 'code-123',
      producerId: 'agent-producer',
      artifact: new TextEncoder().encode('def hello(): pass'),
      artifactContentType: 'text/x-python',
      requestedCritics: ['critic-1', 'critic-2'],
      negotiationRoomId: 'room-1',
    });

    await client.submitVote({
      artifactId: 'code-123',
      criticId: 'critic-1',
      score: 8.5,
      confidence: 0.9,
      passed: true,
      strengths: ['Clean structure'],
      weaknesses: ['Missing tests'],
      recommendations: ['Add unit tests'],
      negotiationRoomId: 'room-1',
    });

    // The coordinator decides. Without this, waitForDecision times out.
    const votes = await client.getVotes('code-123');
    await client.storeDecision({
      artifactId: 'code-123',
      outcome: DecisionOutcome.APPROVED,
      votes,
      aggregatedScore: aggregateVotes(votes),
      policyVersion: 'policy-1',
      reason: 'Meets approval threshold',
      negotiationRoomId: 'room-1',
    });

    const decision = await client.waitForDecision('code-123', 10000);
    console.log(decision.outcome);
    ```

=== "Rust"
    ```rust title="Illustrative: only the Python samples are run in CI"
    use sw4rm_sdk::clients::negotiation_room_store::InMemoryNegotiationRoomStore;
    use sw4rm_sdk::clients::negotiation_room::{
        ArtifactType, DecisionOutcome, NegotiationDecision, NegotiationProposal,
        NegotiationRoomClient, NegotiationVote,
    };
    use sw4rm_sdk::voting::aggregate_votes;
    use std::sync::Arc;
    use std::time::Duration;

    let store = Arc::new(InMemoryNegotiationRoomStore::new());
    let producer = NegotiationRoomClient::with_store(store.clone());
    let critic = NegotiationRoomClient::with_store(store.clone());
    let coordinator = NegotiationRoomClient::with_store(store.clone());

    let proposal = NegotiationProposal::new(
        ArtifactType::Code,
        "code-123".to_string(),
        "agent-producer".to_string(),
        b"def hello(): pass".to_vec(),
        "text/x-python".to_string(),
        vec!["critic-1".to_string()],
        "room-1".to_string(),
    );

    producer.submit_proposal(proposal)?;

    let vote = NegotiationVote::new(
        "code-123".to_string(),
        "critic-1".to_string(),
        8.5,
        0.9,
        true,
        vec!["Clean structure".to_string()],
        vec!["Missing tests".to_string()],
        vec!["Add unit tests".to_string()],
        "room-1".to_string(),
    )?;

    critic.submit_vote(vote)?;

    // The coordinator decides. Without this, wait_for_decision times out.
    let votes = coordinator.get_votes("code-123")?;
    let score = aggregate_votes(&votes)?;
    coordinator.store_decision(NegotiationDecision::new(
        "code-123".to_string(),
        DecisionOutcome::Approved,
        votes,
        score,
        "policy-1".to_string(),
        "Meets approval threshold".to_string(),
        "room-1".to_string(),
    ))?;

    let decision = producer.wait_for_decision("code-123", Duration::from_secs(10))?;
    println!("{:?}", decision.outcome);
    ```

## Working Examples

For complete runnable examples demonstrating Negotiation Room usage:

- [:simple-rust: Rust negotiation room](https://github.com/rahulrajaram/sw4rm/tree/master/sdks/rust_sdk/examples/negotiation_room.rs)
- [:simple-typescript: TypeScript negotiation room](https://github.com/rahulrajaram/sw4rm/tree/master/sdks/js_sdk/examples/negotiationRoomExample.ts)
