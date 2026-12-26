# SW4RM Elixir SDK

Elixir SDK for the SW4RM Agentic Protocol. It has typed gRPC clients for all 15
canonical services (57 RPCs) and local helpers for envelopes, acknowledgements,
negotiation, handoffs and workflows.

It is a client library: it contains no servers. The local helpers keep their
state in the memory of one process and contact no service.

## Install

```elixir
# mix.exs
def deps do
  [{:sw4rm_sdk, "~> 0.7.0"}]
end
```

Then run `mix deps.get`. To work from a checkout, use
`{:sw4rm_sdk, path: "../sw4rm/sdks/ex_sdk"}` instead.

Elixir 1.16 with Erlang/OTP 26 is the oldest supported version. The first
compilation of the `grpc` dependency prints warnings about undefined `:gun`
functions. They are harmless: this SDK connects with `mint`.

The application starts what the clients need. You do not have to add anything to
your supervision tree.

## Start the reference services

The registry, router and scheduler are Python programs in the repository. Clone
the tag of the version that you use, then run:

```bash
export A2A_API_KEY="$(openssl rand -hex 32)"
docker compose up --build -d registry router scheduler
```

Addresses come from these variables. Each is `host:port` or `http://host:port`:

| Variable | Default |
|---|---|
| `SW4RM_ROUTER_ADDR` | `http://localhost:50051` |
| `SW4RM_REGISTRY_ADDR` | `http://localhost:50052` |
| `SW4RM_SCHEDULER_ADDR` | `http://localhost:50053` |

`Sw4rm.Config.default_endpoints/0` lists the other services. You can also pass
`endpoint:` to any client function.

**TLS is not supported.** An `https://` address is refused, and all traffic is
clear text. Across machines, use a local TLS proxy or a private network.

## Quick start: two agents

Save this as `agents.exs` in your project and run `mix run agents.exs`. The writer
asks for a review and prints the reviewer's answer.

```elixir
defmodule Worker do
  require Logger

  alias Sw4rm.Clients.{Registry, Router}
  alias Sw4rm.Envelope
  alias Sw4rm.Proto.Registry.{AgentDescriptor, HeartbeatRequest, RegisterAgentRequest}
  alias Sw4rm.Proto.Router.{SendMessageRequest, StreamRequest}

  @heartbeat_ms 10_000
  @pause_ms 1_000

  def start(id, handler) do
    spawn_link(fn -> stay_registered(id) end)
    spawn_link(fn -> consume(id, handler) end)
  end

  # `accepted: true` means that the router queued the message, not that anybody has
  # handled it. `accepted: false` means that nothing was queued.
  def send_json(from, to, payload, opts \\ []) do
    envelope =
      Envelope.new(
        [
          producer_id: from,
          message_type: :DATA,
          payload: Jason.encode!(Map.put(payload, "to", to))
        ] ++ opts
      )

    case Router.send_message(%SendMessageRequest{msg: Envelope.to_proto(envelope)}) do
      {:ok, %{accepted: true}} -> :ok
      {:ok, %{reason: reason}} -> {:error, reason}
      {:error, error} -> {:error, Exception.message(error)}
    end
  end

  # A heartbeat with `ok: false` means that the registry does not know the agent,
  # for example after a restart.
  defp stay_registered(id) do
    with {:ok, %{ok: false}} <- Registry.heartbeat(%HeartbeatRequest{agent_id: id, state: :RUNNING}) do
      agent = %AgentDescriptor{agent_id: id, name: id, communication_class: :STANDARD}

      with {:ok, %{accepted: false, reason: reason}} <-
             Registry.register_agent(%RegisterAgentRequest{agent: agent}),
           do: Logger.error("#{id} was not registered: #{reason}")
    end
    |> log_error("registry")

    Process.sleep(@heartbeat_ms)
    stay_registered(id)
  end

  # The stream ends when the router stops. Open it again after a pause.
  defp consume(id, handler) do
    with {:ok, stream} <- Router.stream_incoming(%StreamRequest{agent_id: id}) do
      Enum.each(stream, fn
        {:ok, item} -> receive_item(id, handler, item)
        {:error, _} = error -> log_error(error, "stream")
      end)
    end
    |> log_error("router")

    Process.sleep(@pause_ms)
    consume(id, handler)
  end

  defp receive_item(id, handler, item) do
    case Jason.decode(item.msg.payload) do
      {:ok, %{"to" => ^id} = payload} -> handler.(payload, item.msg)
      # The router sends every message to every agent. This one is for another.
      {:ok, _for_another_agent} -> :ok
      {:error, _} -> Logger.warning("#{id} dropped a message that is not JSON")
    end

    acknowledge(id, item)
  rescue
    # Without an acknowledgement, the router sends the message again when its lease
    # ends. One bad message must not end the stream.
    error -> Logger.error("#{id} failed: " <> Exception.format(:error, error, __STACKTRACE__))
  end

  defp acknowledge(id, item) do
    Router.ack_delivery(id, item.seq, message_id: item.msg.message_id) |> log_error("ack")
  end

  defp log_error({:error, error}, what), do: Logger.warning("#{what}: #{Exception.message(error)}")
  defp log_error(_ok, _what), do: :ok
end

parent = self()

Worker.start("writer", fn payload, message ->
  send(parent, {:answer, message.correlation_id, payload["review"]})
end)

Worker.start("reviewer", fn %{"text" => text}, message ->
  # The answer has the correlation ID of the question.
  :ok =
    Worker.send_json("reviewer", "writer", %{"review" => "I read: #{text}"},
      correlation_id: message.correlation_id
    )
end)

question = Sw4rm.Envelope.generate_uuid()
token = Sw4rm.Envelope.compute_idempotency_token("writer", "review", question)

# The reviewer may not be connected yet, so try again. Each attempt is a new
# message with the same token and correlation ID.
Enum.reduce_while(0..20, nil, fn attempt, _ ->
  case Worker.send_json("writer", "reviewer", %{"text" => "Hello, 世界 👋"},
         correlation_id: question,
         idempotency_token: token,
         retry_count: attempt
       ) do
    :ok ->
      {:halt, :ok}

    {:error, reason} ->
      IO.puts("not sent yet: #{reason}")
      Process.sleep(500)
      {:cont, :error}
  end
end)

receive do
  {:answer, ^question, review} -> IO.puts("The review: " <> review)
after
  30_000 -> IO.puts("No answer")
end
```

What to know before you build on this:

- **Every agent but the sender gets every message.** An envelope has no recipient. Agents agree on
  a field in the payload, here `to`, and acknowledge what is not for them.
- **Delivery is at least once.** Until you call `ack_delivery/3`, the router sends a
  message again when its lease ends, 30 seconds in the reference router
  (`SW4RM_DELIVERY_LEASE_SECONDS`), or when you connect again. Acknowledge work
  that takes longer as soon as you have stored it, and use `idempotency_token` to
  recognize what you have done already.
- **Give up on a message** with `permanent_failure: true` in `ack_delivery/3`.
  Otherwise a message that always fails comes back for ever.
- **Limits.** The reference router accepts envelopes up to 4 MiB. Store larger data
  elsewhere and send a reference.
- **Upgrade routers before agents.** A 0.6.0 router has no `AckDelivery`. The call
  returns an error with `status_code: 12`, and messages still arrive.

## Calls, deadlines and errors

A client function returns `{:ok, response}` or `{:error, exception}`. It does not
raise when a service is down. A response can also say no, so check fields such as
`accepted` and `ok`.

| Error | Meaning |
|---|---|
| `Sw4rm.Error.RPCUnavailable` | No answer from the address in `endpoint` |
| `Sw4rm.Error.RPCTimeout` | The time for the call was over |
| `Sw4rm.Error.RPC` | The service refused; `status_code` is the gRPC status |
| `Sw4rm.Error.Validation` | The address or a value cannot be used; nothing was sent |

Each unary RPC but `ack_delivery` has a timeout profile (SW4-002,
`Sw4rm.TimeoutProfiles`) with a default and limits. `ack_delivery` has 30 seconds by
default and no limits. The time covers the whole call with its retries. `timeout:` in milliseconds
changes it within the limits. Streams have no deadline unless you pass `timeout:`.

The SDK repeats a call that was not sent, or that is safe to repeat, such as a
heartbeat. A sent message or tool call could take effect twice, so it is repeated
only if you pass `retry: [max_attempts: 3]`. A repeated message is the same envelope
with the same `message_id`. The specification asks for a new one for each attempt; this
is a [known deviation](https://github.com/rahulrajaram/sw4rm/blob/master/documentation/release-status.md#known-deviations).

`Sw4rm.Clients.Tool.call_stream/2` ends with an `{:error, exception}` item if the
result is cut or incomplete.

`Sw4rm.Interceptor.Chain` is a helper that you call yourself. The clients do not run
interceptors.

## Local helpers

A negotiation room collects votes. The coordinator records the decision:

```elixir
alias Sw4rm.NegotiationRoom
alias Sw4rm.NegotiationRoom.{Critique, Proposal}

{:ok, room} = NegotiationRoom.start_link(room_id: "room-1")

{:ok, "art-1"} =
  NegotiationRoom.submit_proposal(room, %Proposal{
    artifact_id: "art-1",
    producer_id: "writer",
    artifact: "code payload",
    requested_critics: ["reviewer"]
  })

:ok =
  NegotiationRoom.add_critique(room, "art-1", %Critique{
    critic_id: "reviewer",
    score: 8.5,
    confidence: 0.9,
    passed: true
  })

votes = NegotiationRoom.get_votes(room, "art-1")
outcome = if Enum.all?(votes, & &1.passed), do: :approved, else: :revision_requested
:ok = NegotiationRoom.decide(room, "art-1", outcome)
:approved = NegotiationRoom.get_decision(room, "art-1")
```

Without a decision, the room records one itself after `vote_collection_timeout_s`
(300 seconds). It approves only what the votes approve; see `Sw4rm.NegotiationRoom`.

A workflow tells you which steps can run. You run them and report the result:

```elixir
{:ok, engine} = Sw4rm.Workflow.start_link()

{:ok, id} =
  Sw4rm.Workflow.submit(engine, %{
    nodes: [%{node_id: "write", agent_id: "writer"}, %{node_id: "review", agent_id: "reviewer"}],
    edges: [%{from_node: "write", to_node: "review"}]
  })

{:ok, [%{node_id: "write"}]} = Sw4rm.Workflow.ready_nodes(engine, id)
:ok = Sw4rm.Workflow.update_node(engine, id, "write", :completed, "draft 1")
{:ok, [%{node_id: "review"}]} = Sw4rm.Workflow.ready_nodes(engine, id)
```

Other modules: `Sw4rm.AckManager` (application acknowledgements),
`Sw4rm.ActivityBuffer`, `Sw4rm.StateMachine` (agent lifecycle), `Sw4rm.WorktreeState`,
`Sw4rm.Handoff`, `Sw4rm.QuorumPolicy` and `Sw4rm.Voting`.
`Sw4rm.Voting.aggregate_votes/1` returns the mean, the population standard deviation
and the confidence-weighted mean, which is the plain mean if every confidence is
zero. The Borda strategy takes ranked lists of choices, unlike the Python one.

### Files

`Sw4rm.Persistence.JsonFile` and `Sw4rm.Secrets.FileBackend` write plain-text JSON.
Only the owner can read a new file. The secrets backend removes the access of others
to an existing file; `JsonFile` keeps the permissions that it has. Both refuse a damaged file and leave it as it is. Use a
file from one process at a time.

```elixir
dir = Path.join(System.tmp_dir!(), "sw4rm-readme-#{System.unique_integer([:positive])}")
{:ok, store} = Sw4rm.Persistence.JsonFile.start_link(base_directory: dir)
{:ok, 1} = Sw4rm.Persistence.JsonFile.save_records(store, [%{"task" => "t1"}], namespace: "tasks")
{:ok, [%{"task" => "t1"}]} = Sw4rm.Persistence.JsonFile.load_records(store, namespace: "tasks")
```

## LLM client

**The factory gives you a mock that returns made-up text** unless you set
`LLM_CLIENT_TYPE` or `:client_type` to `"anthropic"` or `"groq"`. It logs a warning
once.

```elixir
{:ok, {module, client}} =
  Sw4rm.LLM.Factory.create_llm_client(client_type: "mock", responses: ["Hello!"])

{:ok, response} =
  module.query("Summarise this diff.", client: client, system_prompt: "Be concise.")

IO.puts(response.content)
# response also has :model, :usage (%{input_tokens, output_tokens}) and :metadata
```

Each provider looks for its key in this order and ignores blank values:

1. `:api_key` option
2. `GROQ_API_KEY` or `ANTHROPIC_API_KEY`
3. The first line of `~/.groq` or `~/.anthropic`

`max_tokens` is 16000 by default. For a model that thinks before it answers, this
includes the thinking. `temperature` is sent only if you set it, and
`claude-sonnet-5-6` refuses it. Requests are not repeated and redirects are not
followed. `stream_query/2` of these two returns the whole answer as one chunk. The
mock returns one for each word.

| Error | Meaning |
|---|---|
| `{:authentication, msg}` | Invalid or missing credentials |
| `{:rate_limit, msg}` | API rate limit exceeded (HTTP 429) |
| `{:timeout, msg}` | The request, or the wait for the rate limiter, took too long |
| `{:api_error, status, msg}` | Other API error, or an answer that cannot be used |
| `{:network, msg}` | Connection-level failure |

The Groq and Anthropic clients share one `Sw4rm.LLM.RateLimiter`. A 429 response lowers the budget to
70%; after a pause and 20 successes it rises again in steps of 10%. A request that
is larger than the whole budget fails at once. Pass `rate_limiter: nil` to a
client to do without.

| Variable | Default | Description |
|---|---|---|
| `LLM_CLIENT_TYPE` | `mock` | Provider of `Factory.create_llm_client/1` |
| `LLM_DEFAULT_MODEL` | per provider | Model of the factory's client |
| `GROQ_DEFAULT_MODEL` | `openai/gpt-oss-120b` | Groq model |
| `ANTHROPIC_DEFAULT_MODEL` | `claude-sonnet-5-6` | Anthropic model |
| `LLM_RATE_LIMIT_ENABLED` | `1` | `0` turns the rate limiter off |
| `LLM_RATE_LIMIT_TOKENS_PER_MIN` | `250000` | Token budget |
| `LLM_RATE_LIMIT_ADAPTIVE` | `1` | `0` keeps the budget fixed |

## Upgrade from 0.6.0

- The SDK needs `grpc` 1.1 and `protobuf` 0.17.1. Remove `GRPC.Client.Supervisor` and
  `Sw4rm.Transport.ChannelManager` from your supervision tree: both start by
  themselves. If you also run a gRPC server, it now needs the `grpc_server` package.
- `https://` addresses are refused. They were used in clear text before.
- A timed-out or lost send or tool call is not repeated unless you pass `:retry`.
- `Envelope.new/1` numbers envelopes. Before, every one had `sequence_number: 1`.
- `AckManager` keeps the first final stage, and `reconcile_stale/1` marks messages
  that nobody received as `:timed_out`.
- A closed vote window can end in `:revision_requested`, and `decide/3` refuses a
  second decision.
- `Handoff.complete/3` needs an accepted handoff. `Workflow.update_node/5` refuses to
  run a node before its dependencies are completed. `Workflow.submit/2` refuses a
  graph without nodes and a workflow ID that is in use.
- `JsonFile` refuses namespaces that leave its directory and does not save over a
  damaged file.
- LLM defaults changed: the models, `max_tokens` 16000 and no `temperature`.

## Generated protocol bindings

`lib/sw4rm/proto/*.pb.ex` are generated from the repository-canonical
`protos/` directory (`mix proto.gen`).  They are a documented superset of a
fresh regeneration:

- `Sw4rm.Proto.NegotiationRoom.NegotiationProposal` and
  `Sw4rm.Proto.NegotiationRoom.NegotiationDecision` carry the hand-maintained
  SW4-001 failure-semantics fields (vote collection timeout, quorum policy,
  quorum bookkeeping on decisions).
- `Sw4rm.Proto.Common.TimeoutProfile` and
  `Sw4rm.Proto.Common.StreamingTimeoutPolicy` implement the SW4-002 timeout
  profiles and have no canonical proto yet.

These extension fields are marked with `# SW4-001 extension` / `# SW4-002
extension` comments in the generated files.  Regenerating with `mix
proto.gen` drops them, so after a regeneration re-apply them from git or by
hand.  Promoting them into canonical `protos/` is a possible future protocol
change.

`scripts/check_elixir_proto_drift.py` (run in CI) verifies the containment
property that a naive byte-diff cannot: every canonical message and field
name/number from `protos/` is present in the committed bindings, and the
documented hand-maintained extension fields are still present.

## Running tests

```bash
mix test
```

The normal suite needs no services. In a checkout with the Python SDK's
dependencies, `SW4RM_RUN_REFERENCE_INTEGRATION=1 mix test` also runs against the
Python reference router. With Docker and no local Elixir, from `sdks/ex_sdk`:

```bash
docker run --rm -v "$(pwd)/../..:/app" -w /app/sdks/ex_sdk elixir:1.16 bash -c \
  "mix local.hex --force && mix local.rebar --force && mix deps.get && mix test"
```

## Links

- [SDK parity contract](https://github.com/rahulrajaram/sw4rm/blob/master/documentation/sdk-parity.md)
- [Protocol documentation](https://github.com/rahulrajaram/sw4rm/tree/master/documentation/protocol)
- [Release status and migration](https://github.com/rahulrajaram/sw4rm/blob/master/documentation/release-status.md)

## License

Apache-2.0. See [LICENSE](LICENSE).
