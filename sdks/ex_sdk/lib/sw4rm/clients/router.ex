defmodule Sw4rm.Clients.Router do
  @moduledoc "Client for RouterService."
  use Sw4rm.Transport.Client, service: Sw4rm.Proto.Router.RouterService, timeout_service: :router

  require Logger

  @doc """
  Send a message through the router.

  The router queues the message for every agent it knows except the producer; an
  envelope has no recipient field. `accepted: true` means that it is queued for
  at least one agent, not that an agent has handled it. With `accepted: false`
  nothing was queued and `reason` says why.

  The SDK does not repeat a send that may have reached the router. If you send
  again, use a new `message_id` and the same `idempotency_token`.
  """
  def send_message(request, opts \\ []) do
    endpoint = Keyword.get(opts, :endpoint, Sw4rm.Config.default_endpoints().router)
    unary_call(endpoint, :send_message, request, opts)
  end

  @doc """
  Open a stream of the messages for `agent_id`.

  The stream stays open until the router ends it or the process that opened it
  exits. It yields `{:ok, item}`, and `{:error, exception}` as its last element
  if it was cut. It does not connect again by itself: open a new stream after a
  pause.
  """
  def stream_incoming(request, opts \\ []) do
    endpoint = Keyword.get(opts, :endpoint, Sw4rm.Config.default_endpoints().router)
    server_stream(endpoint, :stream_incoming, request, opts)
  end

  @doc """
  Acknowledge delivery of a streamed item by its sequence number.

  Until then, the router delivers the item again when its lease ends or a new
  stream opens. With `permanent_failure: true` the router drops the message.
  `recorded: false` in the response means that the router had no such delivery,
  usually because the lease ended or an earlier call was recorded.

  Routers of version 0.6.0 do not have this call. It then returns a
  `Sw4rm.Error.RPC` with `status_code` 12 and logs one warning; the messages
  still arrive.
  """
  def ack_delivery(agent_id, seq, opts \\ []) when is_binary(agent_id) and is_integer(seq) do
    endpoint = Keyword.get(opts, :endpoint, Sw4rm.Config.default_endpoints().router)
    message_id = Keyword.get(opts, :message_id, "")

    outcome =
      if Keyword.get(opts, :permanent_failure, false),
        do: :DELIVERY_ACK_OUTCOME_PERMANENT_FAILURE,
        else: :DELIVERY_ACK_OUTCOME_DELIVERED

    request = %Sw4rm.Proto.Router.DeliveryAckRequest{
      agent_id: agent_id,
      seq: seq,
      message_id: message_id,
      outcome: outcome
    }

    with {:error, %Sw4rm.Error.RPC{status_code: 12} = error} <-
           unary_call(endpoint, :ack_delivery, request, opts) do
      message =
        "the router at #{endpoint} does not support delivery acknowledgements, " <>
          "as version 0.6.0. Upgrade the routers before the agents"

      warn_once(endpoint, message)
      {:error, %{error | message: message}}
    end
  end

  defp warn_once(endpoint, message) do
    key = {__MODULE__, :no_ack_delivery, endpoint}

    unless :persistent_term.get(key, false) do
      :persistent_term.put(key, true)
      Logger.warning(message)
    end
  end
end
