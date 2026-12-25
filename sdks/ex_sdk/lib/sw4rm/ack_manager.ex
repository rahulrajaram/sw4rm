defmodule Sw4rm.AckManager do
  @moduledoc """
  ACK lifecycle manager for message tracking per spec S11.

  GenServer tracking outgoing and incoming message acknowledgements.

  Stages only move forward: `:received`, `:read`, then `:fulfilled`, `:rejected`,
  `:failed` or `:timed_out`, which are final. An ACK that comes after a final
  stage is logged and changes nothing.

  Records are kept in memory only. With 10,000 records, a new one replaces the
  oldest finished one. If none is finished, it is refused with
  `Sw4rm.Error.BufferFull`.

  This is about what a receiving agent reports to the sender. It does not tell the
  router that a message arrived; for that, call `Sw4rm.Clients.Router.ack_delivery/3`,
  or the router sends the message again.

  Nothing times out by itself: call `reconcile_stale/1` from a timer.
  """
  use GenServer

  require Logger

  defmodule Record do
    @moduledoc "ACK tracking record for a single message."
    @type t :: %__MODULE__{}
    defstruct [:message_id, :stage, :error_code, :direction, :timestamp_ms, :note]
  end

  @terminal_stages [:fulfilled, :rejected, :failed, :timed_out]
  @ranks %{unspecified: 0, received: 1, read: 2}
  @max_records 10_000

  # -- Client API --

  @doc "Start the ACK manager. Required: `:agent_id`. Options: `:ack_timeout_seconds` (default 10)."
  def start_link(opts) do
    name = Keyword.get(opts, :name)
    GenServer.start_link(__MODULE__, opts, name: name)
  end

  @doc "Begin tracking an outgoing message by ID. Returns `{:error, {:already_tracked, id}}` if duplicate."
  @spec track_outgoing(GenServer.server(), String.t()) :: {:ok, Record.t()} | {:error, term()}
  def track_outgoing(server, message_id),
    do: GenServer.call(server, {:track_outgoing, message_id})

  @doc "Begin tracking an incoming message by ID. Returns `{:error, {:already_tracked, id}}` if duplicate."
  @spec track_incoming(GenServer.server(), String.t()) :: {:ok, Record.t()} | {:error, term()}
  def track_incoming(server, message_id),
    do: GenServer.call(server, {:track_incoming, message_id})

  @doc """
  Update the ACK stage for a tracked message. Accepts optional `:error_code` and `:note`.

  `stage` can also be the `ack_stage` of a decoded `Ack`, such as `:FULFILLED`. An
  unknown stage, an earlier one and one after a final stage are logged, and the
  record is returned as it was.
  """
  @spec update(GenServer.server(), String.t(), atom(), keyword()) ::
          {:ok, Record.t()} | {:error, term()}
  def update(server, message_id, stage, opts \\ []) do
    GenServer.call(server, {:update, message_id, stage, opts})
  end

  @doc "Return all non-terminal records, optionally filtered by `:in` or `:out` direction."
  @spec get_unacked(GenServer.server(), atom() | nil) :: [Record.t()]
  def get_unacked(server, direction \\ nil), do: GenServer.call(server, {:get_unacked, direction})

  @doc """
  Return unfinished records whose age exceeds the configured `:ack_timeout_seconds`.

  An outgoing message that was not even received by then becomes `:timed_out` with
  the error code `:ack_timeout`, so it is returned once.
  """
  @spec reconcile_stale(GenServer.server()) :: [Record.t()]
  def reconcile_stale(server), do: GenServer.call(server, :reconcile_stale)

  @doc "Remove a tracked message by ID. Returns the record or `nil`."
  @spec remove(GenServer.server(), String.t()) :: Record.t() | nil
  def remove(server, message_id), do: GenServer.call(server, {:remove, message_id})

  @doc "Return the total number of tracked messages."
  @spec count(GenServer.server()) :: non_neg_integer()
  def count(server), do: GenServer.call(server, :count)

  # -- Callbacks --

  @impl true
  def init(opts) do
    agent_id = Keyword.fetch!(opts, :agent_id)
    timeout_s = Keyword.get(opts, :ack_timeout_seconds, 10)
    {:ok, %{agent_id: agent_id, pending: %{}, timeout_s: timeout_s}}
  end

  @impl true
  def handle_call({:track_outgoing, mid}, _from, s), do: track(s, mid, :out, :unspecified)
  def handle_call({:track_incoming, mid}, _from, s), do: track(s, mid, :in, :received)

  def handle_call({:update, mid, stage, opts}, _from, s) do
    case Map.get(s.pending, mid) do
      nil ->
        {:reply, {:error, {:not_tracked, mid}}, s}

      record ->
        case check(record, local_stage(stage)) do
          {:ok, stage} ->
            updated = %{
              record
              | stage: stage,
                error_code: opts[:error_code] || record.error_code,
                note: opts[:note] || record.note
            }

            {:reply, {:ok, updated}, put(s, updated)}

          {:ignore, why} ->
            Logger.warning(
              "ACK #{inspect(stage)} for message #{mid} ignored: #{why} " <>
                "(tracked since #{time(record.timestamp_ms)}, ACK at #{time(now())})"
            )

            {:reply, {:ok, record}, s}
        end
    end
  end

  def handle_call({:get_unacked, direction}, _from, s) do
    result =
      s.pending
      |> Map.values()
      |> Enum.filter(fn r ->
        r.stage not in @terminal_stages and
          (direction == nil or r.direction == direction)
      end)

    {:reply, result, s}
  end

  def handle_call(:reconcile_stale, _from, s) do
    now = now()

    stale =
      for {_id, record} <- s.pending,
          record.stage not in @terminal_stages,
          now - record.timestamp_ms > s.timeout_s * 1000 do
        if record.direction == :out and record.stage == :unspecified,
          do: %{record | stage: :timed_out, error_code: :ack_timeout},
          else: record
      end

    {:reply, stale, Enum.reduce(stale, s, &put(&2, &1))}
  end

  def handle_call({:remove, mid}, _from, s) do
    {val, pending} = Map.pop(s.pending, mid)
    {:reply, val, %{s | pending: pending}}
  end

  def handle_call(:count, _from, s), do: {:reply, map_size(s.pending), s}

  # -- Helpers --

  defp track(s, mid, direction, stage) do
    s = if map_size(s.pending) >= @max_records, do: drop_oldest_finished(s), else: s

    cond do
      Map.has_key?(s.pending, mid) ->
        {:reply, {:error, {:already_tracked, mid}}, s}

      map_size(s.pending) >= @max_records ->
        error =
          Sw4rm.Error.BufferFull.exception(
            message: "#{@max_records} messages are tracked and none is finished",
            current_size: map_size(s.pending),
            max_size: @max_records
          )

        {:reply, {:error, error}, s}

      true ->
        record = %Record{
          message_id: mid,
          stage: stage,
          error_code: :unspecified,
          direction: direction,
          timestamp_ms: now(),
          note: ""
        }

        {:reply, {:ok, record}, put(s, record)}
    end
  end

  defp put(s, record), do: %{s | pending: Map.put(s.pending, record.message_id, record)}

  defp drop_oldest_finished(s) do
    s.pending
    |> Map.values()
    |> Enum.filter(&(&1.stage in @terminal_stages))
    |> Enum.min_by(& &1.timestamp_ms, fn -> nil end)
    |> case do
      nil -> s
      oldest -> %{s | pending: Map.delete(s.pending, oldest.message_id)}
    end
  end

  defp check(_record, nil), do: {:ignore, "the stage is unknown"}

  defp check(%{stage: stage}, _new) when stage in @terminal_stages,
    do: {:ignore, "it is already #{stage}"}

  defp check(%{stage: stage}, new) do
    if new in @terminal_stages or @ranks[new] >= @ranks[stage],
      do: {:ok, new},
      else: {:ignore, "it is already #{stage}"}
  end

  # The stage as this module names it, or nil if there is no such stage.
  defp local_stage(stage) do
    Enum.find([:received, :read | @terminal_stages], fn known ->
      stage == known or to_string(stage) == String.upcase(to_string(known))
    end)
  end

  defp now, do: System.system_time(:millisecond)
  defp time(ms), do: ms |> DateTime.from_unix!(:millisecond) |> DateTime.to_iso8601()
end
