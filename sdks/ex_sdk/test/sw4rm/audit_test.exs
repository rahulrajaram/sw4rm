defmodule Sw4rm.AuditTest do
  use ExUnit.Case, async: true

  alias Sw4rm.{Audit, Envelope}
  alias Sw4rm.Audit.{AuditRecord, InMemory, NoOp, Proof}
  alias Sw4rm.Proto.Common.Envelope, as: WireEnvelope

  @vectors "../../../../tests/conformance_vectors/audit_proof_vectors.json"
           |> Path.expand(__DIR__)
           |> File.read!()
           |> Jason.decode!()
           |> Map.fetch!("vectors")

  @key "0123456789abcdef0123456789abcdef"
  @integers ~w(sequence_number retry_count message_type content_length ttl_ms)

  # A different value for every envelope field that a proof covers.
  @changes [
    message_id: "other",
    idempotency_token: "other",
    producer_id: "other",
    correlation_id: "other",
    parent_correlation_id: "other",
    sequence_number: 99,
    retry_count: 99,
    message_type: :control,
    content_type: "other",
    content_length: 99,
    repo_id: "other",
    worktree_id: "other",
    hlc_timestamp: "other",
    ttl_ms: 99,
    timestamp: nil,
    timestamp: %Google.Protobuf.Timestamp{seconds: 6, nanos: 6},
    timestamp: %Google.Protobuf.Timestamp{seconds: 5, nanos: 7},
    payload: "other"
  ]
  @uncovered [
    state: :fulfilled,
    audit_proof: "other",
    audit_policy_id: "other",
    effective_policy_id: "other"
  ]

  defp vector_envelope(fields) do
    Map.new(fields, fn
      {"payload_hex", hex} ->
        {:payload, Base.decode16!(hex, case: :lower)}

      {"timestamp", time} ->
        {:timestamp,
         %{
           seconds: String.to_integer(time["seconds"]),
           nanos: String.to_integer(time["nanos"])
         }}

      {name, value} when name in @integers ->
        {String.to_existing_atom(name), String.to_integer(value)}

      {name, value} ->
        {String.to_existing_atom(name), value}
    end)
  end

  defp envelope(opts \\ []) do
    [
      producer_id: "agent-1",
      message_type: :data,
      payload: <<0, 255, "data">>,
      parent_correlation_id: "parent",
      repo_id: "repo",
      worktree_id: "tree",
      timestamp: %Google.Protobuf.Timestamp{seconds: 5, nanos: 6}
    ]
    |> Keyword.merge(opts)
    |> Envelope.new()
  end

  # Each kind of proof with the function that checks it.
  defp both_kinds(envelope) do
    opts = [actor_id: "agent-2", action: :receive]

    [
      {Audit.create_simple_proof(envelope, opts), &Audit.verify_simple_proof/2},
      {Audit.create_keyed_proof(envelope, @key, opts), &Audit.verify_keyed_proof(&1, &2, @key)}
    ]
  end

  defp auditor(opts \\ []), do: start_supervised!({InMemory, opts}, id: make_ref())

  describe "shared vectors" do
    for vector <- @vectors do
      @vector vector
      test vector["id"] do
        envelope = vector_envelope(@vector["envelope"])
        key = Base.decode16!(@vector["key_hex"], case: :lower)

        proof = %Proof{
          proof_id: @vector["proof_id"],
          actor_id: @vector["actor_id"],
          action: @vector["action"],
          created_at: @vector["created_at"]
        }

        simple = %{proof | proof_type: :sha256_hash, proof_data: @vector["simple_hash"]}
        keyed = %{proof | proof_type: :hmac_sha256, proof_data: @vector["hmac_sha256"]}

        assert Audit.compute_envelope_hash(envelope) == @vector["envelope_sha256"]
        assert Audit.verify_simple_proof(simple, envelope)
        assert Audit.verify_keyed_proof(keyed, envelope, key)

        as_integer = String.to_integer(@vector["created_at"])
        assert Audit.verify_simple_proof(%{simple | created_at: as_integer}, envelope)
      end
    end
  end

  describe "what a proof covers" do
    test "every wire field except the state is tested here" do
      wire_fields = Map.keys(WireEnvelope.__message_props__().field_tags)
      assert Enum.sort(Enum.uniq(Keyword.keys(@changes))) == Enum.sort(wire_fields -- [:state])
    end

    test "changing any covered envelope field breaks both kinds" do
      envelope = envelope()

      for {proof, verify} <- both_kinds(envelope) do
        assert verify.(proof, envelope)

        for {field, value} <- @changes do
          refute verify.(proof, Map.replace!(envelope, field, value)),
                 "#{proof.proof_type} missed a change to #{field}"
        end
      end
    end

    test "changing any proof detail breaks both kinds" do
      envelope = envelope()

      for {proof, verify} <- both_kinds(envelope),
          {field, value} <- [
            proof_id: "other",
            actor_id: "other",
            action: "send",
            created_at: proof.created_at + 1,
            proof_data: String.duplicate("0", 64)
          ] do
        refute verify.(Map.replace!(proof, field, value), envelope),
               "#{proof.proof_type} missed a change to #{field}"
      end
    end

    test "the state and local annotations can change" do
      envelope = envelope()

      for {proof, verify} <- both_kinds(envelope), {field, value} <- @uncovered do
        assert verify.(proof, Map.replace!(envelope, field, value))
      end
    end

    test "an unknown envelope field is an error" do
      envelope = Map.put(Map.from_struct(envelope()), :typo, 1)
      assert_raise ArgumentError, ~r/:typo/, fn -> Audit.compute_envelope_hash(envelope) end
      assert_raise ArgumentError, ~r/:typo/, fn -> Audit.create_simple_proof(envelope) end
    end

    test "the wire form of an envelope verifies" do
      envelope = envelope()
      wire = envelope |> Envelope.to_proto() |> WireEnvelope.encode() |> WireEnvelope.decode()

      for {proof, verify} <- both_kinds(envelope) do
        assert verify.(proof, wire)
        assert verify.(proof, Envelope.from_proto(wire))
      end
    end
  end

  describe "rejected proofs" do
    test "a proof for another envelope" do
      for {proof, verify} <- both_kinds(envelope()), do: refute(verify.(proof, envelope()))
    end

    test "arbitrary, truncated and missing data" do
      envelope = envelope()

      for {proof, verify} <- both_kinds(envelope),
          data <- [
            :binary.copy(<<7>>, 32),
            Base.encode16(:binary.copy(<<7>>, 32), case: :lower),
            binary_part(proof.proof_data, 0, 62),
            "",
            nil
          ] do
        refute verify.(%{proof | proof_data: data}, envelope)
      end
    end

    test "no-op and unknown types" do
      envelope = envelope()
      no_op = NoOp.create_proof(nil, envelope, nil)

      for {proof, verify} <- both_kinds(envelope),
          bad <- [no_op, %{proof | proof_type: :other}, %{proof | proof_type: nil}] do
        refute verify.(bad, envelope)
        refute InMemory.verify_proof(auditor(), bad, envelope)
        refute InMemory.verify_proof(auditor(key: @key), bad, envelope)
      end
    end

    test "anything that is not a proof struct" do
      envelope = envelope()

      for {proof, verify} <- both_kinds(envelope), bad <- [nil, "", Map.from_struct(proof)] do
        refute verify.(bad, envelope)
        refute InMemory.verify_proof(auditor(), bad, envelope)
        refute InMemory.verify_proof(auditor(key: @key), bad, envelope)
      end
    end

    test "the other kind, also when relabelled" do
      envelope = envelope()
      [{simple, verify_simple}, {keyed, verify_keyed}] = both_kinds(envelope)

      refute verify_simple.(keyed, envelope)
      refute verify_keyed.(simple, envelope)
      refute verify_simple.(%{keyed | proof_type: :sha256_hash}, envelope)
      refute verify_keyed.(%{simple | proof_type: :hmac_sha256}, envelope)
    end

    test "a wrong or empty key" do
      envelope = envelope()
      proof = Audit.create_keyed_proof(envelope, @key)

      refute Audit.verify_keyed_proof(proof, envelope, "wrong")
      assert_raise FunctionClauseError, fn -> Audit.create_keyed_proof(envelope, "") end
      assert_raise FunctionClauseError, fn -> Audit.verify_keyed_proof(proof, envelope, "") end
      assert_raise ArgumentError, fn -> InMemory.start_link(key: "") end
    end
  end

  describe "NoOp" do
    test "accepts everything and records nothing" do
      proof = NoOp.create_proof(nil, envelope(), nil)
      assert proof.proof_type == :no_op
      assert NoOp.verify_proof(nil, %Proof{}, envelope())
      assert NoOp.record_audit(nil, AuditRecord.new()) == nil
      assert NoOp.query_records(nil, []) == []
    end
  end

  describe "InMemory proofs" do
    test "without a key are simple and name the producer" do
      envelope = envelope()
      auditor = auditor()
      proof = InMemory.create_proof(auditor, envelope, nil)

      assert proof.proof_type == :sha256_hash
      assert proof.actor_id == "agent-1"
      assert InMemory.verify_proof(auditor, proof, envelope)
      refute InMemory.verify_proof(auditor, proof, envelope())

      keyed = Audit.create_keyed_proof(envelope, @key)
      refute InMemory.verify_proof(auditor, keyed, envelope)
    end

    test "with a key are keyed, and simple ones are rejected" do
      envelope = envelope()
      auditor = auditor(key: @key)
      proof = InMemory.create_proof(auditor, envelope, nil)

      assert proof.proof_type == :hmac_sha256
      assert InMemory.verify_proof(auditor, proof, envelope)
      assert Audit.verify_keyed_proof(proof, envelope, @key)
      refute InMemory.verify_proof(auditor, Audit.create_simple_proof(envelope), envelope)
    end

    test "cover the auditor's actor and the action" do
      envelope = envelope()
      auditor = auditor(actor_id: "agent-2")
      proof = InMemory.create_proof(auditor, envelope, nil, action: :receive)

      assert {proof.actor_id, proof.action} == {"agent-2", :receive}
      assert InMemory.verify_proof(auditor, proof, envelope)
      assert InMemory.verify_proof(auditor, %{proof | action: "receive"}, envelope)
      refute InMemory.verify_proof(auditor, %{proof | action: :send}, envelope)
      refute InMemory.verify_proof(auditor, %{proof | actor_id: "agent-1"}, envelope)
    end

    test "do not expose the key in the process state" do
      state = inspect(:sys.get_state(auditor(key: @key)), limit: :infinity)
      refute state =~ @key
    end
  end

  describe "InMemory records" do
    setup do
      %{auditor: auditor()}
    end

    test "are stored and cleared", %{auditor: auditor} do
      record = AuditRecord.new(envelope_id: "e1", action: :send, actor_id: "agent-1")
      assert InMemory.record_audit(auditor, record) == record.record_id
      assert InMemory.query_records(auditor) == [record]

      InMemory.clear(auditor)
      assert InMemory.query_records(auditor) == []
    end

    test "can be filtered and limited", %{auditor: auditor} do
      for {id, action} <- [{"e1", :send}, {"e2", :receive}, {"e3", :send}],
          do: InMemory.record_audit(auditor, AuditRecord.new(envelope_id: id, action: action))

      ids = fn opts -> auditor |> InMemory.query_records(opts) |> Enum.map(& &1.envelope_id) end
      assert ids.(envelope_id: "e2") == ["e2"]
      assert ids.(action: :send) == ["e3", "e1"]
      assert ids.(limit: 2) == ["e3", "e2"]
    end
  end
end
