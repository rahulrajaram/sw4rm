defmodule Sw4rm.Audit do
  @moduledoc """
  Audit behaviour with NoOp and InMemory implementations.
  """

  defmodule Proof do
    @moduledoc """
    Proof that an actor performed an action on an envelope.

    `proof_data` is lower-case hex and covers every other field here except
    `verified`, which the application may set and the SDK does not read.
    """
    @type t :: %__MODULE__{}
    defstruct [
      :proof_id,
      :proof_type,
      :proof_data,
      :created_at,
      :verified,
      actor_id: "",
      action: ""
    ]
  end

  defmodule AuditRecord do
    @moduledoc "Record of an auditable action."
    @type t :: %__MODULE__{}
    defstruct [:record_id, :envelope_id, :action, :actor_id, :timestamp, :proof, :metadata]

    @doc "Build an audit record from keyword options."
    def new(opts \\ []) do
      now = System.system_time(:second)

      %__MODULE__{
        record_id: Keyword.get(opts, :record_id, "record-#{now}-#{:rand.uniform(1_000_000)}"),
        envelope_id: Keyword.get(opts, :envelope_id),
        action: Keyword.get(opts, :action),
        actor_id: Keyword.get(opts, :actor_id),
        timestamp: now,
        proof: Keyword.get(opts, :proof),
        metadata: Keyword.get(opts, :metadata, %{})
      }
    end
  end

  @callback create_proof(auditor :: term(), envelope :: term(), policy :: term()) :: Proof.t()
  @callback verify_proof(auditor :: term(), proof :: Proof.t(), envelope :: term()) :: boolean()
  @callback record_audit(auditor :: term(), record :: AuditRecord.t()) :: String.t() | nil
  @callback query_records(auditor :: term(), opts :: keyword()) :: [AuditRecord.t()]

  # Every envelope field that travels on the wire, in proof order, except
  # timestamp and payload, which follow. The delivery state is left out because
  # it changes while the message is being handled.
  @covered [
    message_id: :text,
    idempotency_token: :text,
    producer_id: :text,
    correlation_id: :text,
    parent_correlation_id: :text,
    sequence_number: :integer,
    retry_count: :integer,
    message_type: :integer,
    content_type: :text,
    content_length: :integer,
    repo_id: :text,
    worktree_id: :text,
    hlc_timestamp: :text,
    ttl_ms: :integer
  ]
  @known Keyword.keys(@covered) ++
           [:timestamp, :payload] ++
           [:state, :audit_proof, :audit_policy_id, :effective_policy_id]

  @doc """
  Hash the wire fields of an envelope, except its delivery state.

  Takes a `Sw4rm.Envelope`, its protobuf form, or a map with the same keys.
  Raises `ArgumentError` for any other key, because leaving it out silently
  would give false assurance.
  """
  @spec compute_envelope_hash(map()) :: String.t()
  def compute_envelope_hash(envelope), do: hex(envelope_digest(envelope))

  @doc """
  Record that an actor performed an action on this exact envelope.

  Options: `:actor_id` (default: the envelope's producer) and `:action`
  (default: `""`; an atom is recorded by its name).

  The proof is a plain hash. It shows that the envelope, actor, action or time
  was changed by accident or mixed up, but anyone who can change them can also
  make a new proof. Use `create_keyed_proof/3` to prevent that. Any SDK can check
  the result.
  """
  @spec create_simple_proof(map(), keyword()) :: Proof.t()
  def create_simple_proof(envelope, opts \\ []), do: create(envelope, :sha256_hash, nil, opts)

  @doc """
  Like `create_simple_proof/2`, but only holders of `key` can make one.

  Every holder can, so a shared key does not show which of them did. Use a
  random key of at least 32 bytes.
  """
  @spec create_keyed_proof(map(), binary(), keyword()) :: Proof.t()
  def create_keyed_proof(envelope, key, opts \\ []) when is_binary(key) and key != "",
    do: create(envelope, :hmac_sha256, key, opts)

  @doc """
  Check that a simple proof matches this envelope and its own details.

  A no-op proof proves nothing and is rejected. So is a keyed proof, which needs
  `verify_keyed_proof/3`, and anything that is not a `Proof` struct.
  """
  @spec verify_simple_proof(term(), map()) :: boolean()
  def verify_simple_proof(%Proof{proof_type: :sha256_hash} = proof, envelope),
    do: proof.proof_data == proof_data(envelope, proof, nil)

  def verify_simple_proof(_proof, _envelope), do: false

  @doc """
  Check that a holder of `key` made this proof for this envelope.

  A simple proof is rejected, so nobody can swap one in for a keyed proof.
  So is anything that is not a `Proof` struct.
  """
  @spec verify_keyed_proof(term(), map(), binary()) :: boolean()
  def verify_keyed_proof(%Proof{proof_type: :hmac_sha256} = proof, envelope, key)
      when is_binary(key) and key != "" do
    is_binary(proof.proof_data) and
      same_bytes?(proof.proof_data, proof_data(envelope, proof, key))
  end

  def verify_keyed_proof(_proof, _envelope, key) when is_binary(key) and key != "", do: false

  defp create(envelope, type, key, opts) do
    now = System.system_time(:second)

    proof = %Proof{
      proof_id: "proof-#{now}-#{:rand.uniform(1_000_000)}",
      proof_type: type,
      created_at: now,
      verified: false,
      actor_id: Keyword.get(opts, :actor_id) || Map.get(envelope, :producer_id) || "unknown",
      action: Keyword.get(opts, :action, "")
    }

    %{proof | proof_data: proof_data(envelope, proof, key)}
  end

  defp proof_data(envelope, proof, key) do
    message =
      frame([
        "sw4rm-audit-proof-v1",
        envelope_digest(envelope),
        proof.proof_id,
        proof.actor_id,
        proof.action,
        proof.created_at
      ])

    hex(if key, do: :crypto.mac(:hmac, :sha256, key, message), else: sha256(message))
  end

  defp envelope_digest(envelope) do
    fields = Map.drop(envelope, [:__struct__, :__protobuf__, :__unknown_fields__])

    case Map.keys(fields) -- @known do
      [] -> :ok
      unknown -> raise ArgumentError, "an audit proof cannot cover #{inspect(unknown)}"
    end

    covered =
      for {name, kind} <- @covered do
        case {kind, Map.get(fields, name)} do
          {:text, value} -> value
          {:integer, nil} -> 0
          {:integer, value} when name == :message_type -> message_type(value)
          {:integer, value} when is_integer(value) -> value
        end
      end

    time =
      case Map.get(fields, :timestamp) do
        nil -> ["", ""]
        %{seconds: seconds, nanos: nanos} -> [seconds, nanos]
      end

    sha256(frame(["sw4rm-envelope-v1"] ++ covered ++ time ++ [Map.get(fields, :payload)]))
  end

  defp message_type(value) when is_integer(value), do: value

  defp message_type(value) when is_atom(value),
    do: value |> to_string() |> String.upcase() |> Sw4rm.Proto.Common.MessageType.value()

  # Each part carries its length, so that no two part lists look the same.
  defp frame(parts) do
    for part <- parts, into: <<>> do
      data = to_string(part)
      <<byte_size(data)::64, data::binary>>
    end
  end

  # Compares every byte, so that timing says nothing about where a guess failed.
  # Erlang/OTP 24, which this SDK allows, has no :crypto.hash_equals/2.
  defp same_bytes?(a, b) when byte_size(a) == byte_size(b),
    do: :binary.decode_unsigned(:crypto.exor(a, b)) == 0

  defp same_bytes?(_, _), do: false

  defp sha256(data), do: :crypto.hash(:sha256, data)
  defp hex(data), do: Base.encode16(data, case: :lower)
end

defmodule Sw4rm.Audit.NoOp do
  @moduledoc "Auditor that does nothing. Useful for testing."
  @behaviour Sw4rm.Audit

  @impl true
  def create_proof(_auditor, _envelope, _policy) do
    %Sw4rm.Audit.Proof{
      proof_id: "noop-#{System.system_time(:second)}",
      proof_type: :no_op,
      proof_data: nil,
      created_at: System.system_time(:second),
      verified: true
    }
  end

  @impl true
  def verify_proof(_auditor, _proof, _envelope), do: true

  @impl true
  def record_audit(_auditor, _record), do: nil

  @impl true
  def query_records(_auditor, _opts), do: []
end

defmodule Sw4rm.Audit.InMemory do
  @moduledoc """
  In-memory auditor (GenServer). Its records are lost when the process ends.

  Options for `start_link/1`:

    * `:actor_id` - the agent using this auditor. The default is the producer of
      each envelope, which is wrong for an agent that received it.
    * `:key` - make and accept keyed proofs only. Without it anyone can make a
      valid proof.
    * `:max_records`, `:name`
  """
  @behaviour Sw4rm.Audit
  use GenServer

  alias Sw4rm.Audit

  def start_link(opts \\ []) do
    name = Keyword.get(opts, :name)
    key = Keyword.get(opts, :key)

    if key != nil and (not is_binary(key) or key == "") do
      raise ArgumentError, "an audit proof key must be a non-empty binary"
    end

    state = %{
      records: [],
      max_records: Keyword.get(opts, :max_records, 10_000),
      actor_id: Keyword.get(opts, :actor_id),
      # A function hides the key from crash reports, which print the state.
      key: key && fn -> key end
    }

    GenServer.start_link(__MODULE__, state, name: name)
  end

  @impl Sw4rm.Audit
  def create_proof(server, envelope, policy), do: create_proof(server, envelope, policy, [])

  @doc "Create a proof that also covers `opts[:action]`, such as `:send`."
  def create_proof(server, envelope, _policy, opts) do
    {actor_id, key} = GenServer.call(server, :identity)
    opts = Keyword.put_new(opts, :actor_id, actor_id)

    if key,
      do: Audit.create_keyed_proof(envelope, key.(), opts),
      else: Audit.create_simple_proof(envelope, opts)
  end

  @impl Sw4rm.Audit
  def verify_proof(server, proof, envelope) do
    case GenServer.call(server, :identity) do
      {_, nil} -> Audit.verify_simple_proof(proof, envelope)
      {_, key} -> Audit.verify_keyed_proof(proof, envelope, key.())
    end
  end

  @impl Sw4rm.Audit
  def record_audit(server, record), do: GenServer.call(server, {:record, record})

  @impl Sw4rm.Audit
  def query_records(server, opts \\ []), do: GenServer.call(server, {:query, opts})

  def clear(server), do: GenServer.call(server, :clear)

  @impl true
  def init(state), do: {:ok, state}

  @impl true
  def handle_call(:identity, _from, s), do: {:reply, {s.actor_id, s.key}, s}

  def handle_call({:record, record}, _from, s) do
    records = Enum.take([record | s.records], s.max_records)
    {:reply, record.record_id, %{s | records: records}}
  end

  def handle_call({:query, opts}, _from, s) do
    result = s.records
    envelope_id = Keyword.get(opts, :envelope_id)
    action = Keyword.get(opts, :action)
    actor_id = Keyword.get(opts, :actor_id)
    from_time = Keyword.get(opts, :from_time)
    to_time = Keyword.get(opts, :to_time)
    limit = Keyword.get(opts, :limit)

    result =
      if envelope_id, do: Enum.filter(result, &(&1.envelope_id == envelope_id)), else: result

    result = if action, do: Enum.filter(result, &(&1.action == action)), else: result
    result = if actor_id, do: Enum.filter(result, &(&1.actor_id == actor_id)), else: result
    result = if from_time, do: Enum.filter(result, &(&1.timestamp >= from_time)), else: result
    result = if to_time, do: Enum.filter(result, &(&1.timestamp <= to_time)), else: result
    result = if limit, do: Enum.take(result, limit), else: result

    {:reply, result, s}
  end

  def handle_call(:clear, _from, s), do: {:reply, :ok, %{s | records: []}}
end
