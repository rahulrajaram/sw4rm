defmodule Sw4rm.Transport.Client do
  @moduledoc """
  What all service clients have in common.

  Each client function takes a request and these options:

  - `:endpoint` - the service address, `host:port` or `http://host:port`. The
    default comes from the environment, see `Sw4rm.Config.default_endpoints/0`.
  - `:timeout` - milliseconds for the whole call, with connecting and retries.
    For a unary call, the profile of the RPC in `Sw4rm.TimeoutProfiles` gives the
    default and the limits. A stream has no limit by default, or with 0.
  - `:retry` - options for `Sw4rm.Transport.Retry`, such as `[max_attempts: 3]`.
  - `:channel_manager` - a `Sw4rm.Transport.ChannelManager` of your own, for
    unary calls. A stream makes a connection of its own and does not use one.

  ## Errors

  A call returns `{:ok, response}` or `{:error, exception}`. It does not raise
  or exit when a service is down:

  - `Sw4rm.Error.RPCUnavailable` - no answer from the address in `endpoint`
  - `Sw4rm.Error.RPCTimeout` - the time was over
  - `Sw4rm.Error.RPC` - the service refused; `status_code` is the gRPC status
  - `Sw4rm.Error.Validation` - the address or an option cannot be used

  A response can also say no: look at fields such as `accepted` and `ok`.

  ## Retries

  A call that failed before it was sent is tried again, three times in all. A
  call that may have reached the service is only repeated if it reads or sets
  the same thing again, as `heartbeat` does. Sending a message or calling a tool
  could take effect twice, so those are repeated only if you pass `:retry`.
  """

  alias Sw4rm.Error
  alias Sw4rm.Transport.{ChannelManager, Retry, ServerStream}

  # Safe to repeat: they read, or have the same effect once or many times.
  @idempotent MapSet.new(
                registry: :heartbeat,
                router: :ack_delivery,
                scheduler: :poll_activity_buffer,
                negotiation_room: :get_votes,
                negotiation_room: :get_decision,
                handoff: :get_pending_handoffs,
                workflow: :get_workflow_state,
                worktree: :status,
                connector: :describe_tools,
                activity: :list_artifacts,
                scheduler_policy: :get_negotiation_policy,
                scheduler_policy: :list_policy_profiles,
                scheduler_policy: :get_effective_policy
              )

  # How long to wait for a server to confirm a stream before returning it. Older
  # routers confirm it only with the first message.
  @stream_confirmation_ms 5_000

  defmacro __using__(opts) do
    service_module = Keyword.fetch!(opts, :service)
    timeout_service = Keyword.get(opts, :timeout_service)

    quote do
      @doc false
      def unary_call(endpoint, rpc_name, request, opts \\ []) do
        call = {unquote(service_module).Stub, unquote(timeout_service), rpc_name}
        Sw4rm.Transport.Client.unary_call(call, endpoint, request, opts)
      end

      @doc false
      def server_stream(endpoint, rpc_name, request, opts \\ []) do
        call = {unquote(service_module).Stub, unquote(timeout_service), rpc_name}
        Sw4rm.Transport.Client.server_stream(call, endpoint, request, opts)
      end
    end
  end

  @doc false
  def unary_call({_stub, service, rpc_name} = call, endpoint, request, opts) do
    timeout = unary_timeout(service, rpc_name, opts[:timeout])
    deadline = deadline(timeout)
    opted_in? = Keyword.has_key?(opts, :retry)
    repeatable? = opted_in? or MapSet.member?(@idempotent, {service, rpc_name})
    may_repeat? = fn sent? -> repeatable? or not sent? end

    opts
    |> Keyword.get(:retry, [])
    |> Retry.with_deadline(deadline, may_repeat?, fn ->
      attempt(call, endpoint, request, opts, deadline, timeout)
    end)
  end

  @doc false
  def server_stream({stub, _service, rpc_name} = call, endpoint, request, opts) do
    timeout = if opts[:timeout] in [nil, 0], do: :infinity, else: opts[:timeout]
    service = stub |> Module.split() |> List.replace_at(-1, "Service") |> Module.concat()

    {name, _request, {response_module, _stream?}, _options} =
      Enum.find(service.__rpc_calls__(), fn rpc ->
        Macro.underscore(Atom.to_string(elem(rpc, 0))) == Atom.to_string(rpc_name)
      end)

    path = "/#{service.__meta__(:name)}/#{name}"
    opts = [timeout: timeout, confirm: min(timeout, @stream_confirmation_ms)]

    with {:error, %GRPC.RPCError{} = reason} <-
           ServerStream.open(endpoint, path, request, response_module, opts) do
      {:error, error(reason, call, endpoint, timeout)}
    end
  end

  # Returns the result, and whether the service may have seen the request.
  defp attempt(call, endpoint, request, opts, deadline, timeout) do
    with {:ok, channel} <- channel(endpoint, opts, deadline),
         true <- time_left(deadline) != 0 do
      {result, _sent?} = outcome = invoke(call, endpoint, channel, request, deadline, timeout)

      if match?({:error, _}, result),
        do: ChannelManager.drop_closed(manager(opts), endpoint, channel)

      outcome
    else
      false -> {{:error, timeout_error(call, endpoint, timeout)}, false}
      {:error, _reason} = error -> {error, false}
    end
  end

  defp channel(endpoint, opts, deadline) do
    ChannelManager.get_channel(manager(opts), endpoint, min(time_left(deadline), 10_000))
  end

  defp manager(opts), do: Keyword.get(opts, :channel_manager, ChannelManager)

  defp invoke({stub, _service, rpc_name} = call, endpoint, channel, request, deadline, timeout) do
    case apply(stub, rpc_name, [channel, request, [timeout: time_left(deadline)]]) do
      {:ok, response} ->
        {{:ok, response}, true}

      {:error, reason} ->
        {{:error, error({:rpc, reason, time_left(deadline)}, call, endpoint, timeout)}, true}
    end
  rescue
    e -> {{:error, error(e, call, endpoint, timeout)}, true}
  catch
    :exit, reason ->
      sent? = not match?({:noproc, _call}, reason)
      {{:error, error({:exit, reason}, call, endpoint, timeout)}, sent?}
  end

  # The service can also end a call because of a time of its own. It counts our
  # time too, and can be a little early.
  defp error({:rpc, %GRPC.RPCError{status: 4} = e, left}, call, endpoint, _timeout)
       when left > 100 do
    Error.RPCTimeout.exception(
      message: "#{describe(call, endpoint)}: the service gave up: #{e.message}"
    )
  end

  defp error({:rpc, e, _left}, call, endpoint, timeout), do: error(e, call, endpoint, timeout)

  defp error(%GRPC.RPCError{status: 4}, call, endpoint, timeout),
    do: timeout_error(call, endpoint, timeout)

  defp error(%GRPC.RPCError{status: 14} = e, call, endpoint, _timeout) do
    Error.RPCUnavailable.exception(
      message: "#{describe(call, endpoint)}: no answer: #{e.message}",
      endpoint: endpoint
    )
  end

  defp error(%GRPC.RPCError{} = e, call, endpoint, _timeout) do
    Error.RPC.exception(
      message: "#{describe(call, endpoint)}: #{e.message}",
      status_code: e.status,
      details: e.message
    )
  end

  # The connection was lost between looking it up and using it, or during the call.
  defp error({:exit, {reason, _call}}, call, endpoint, _timeout) when reason != :timeout do
    Error.RPCUnavailable.exception(
      message: "#{describe(call, endpoint)}: the connection was lost",
      endpoint: endpoint
    )
  end

  defp error(reason, call, endpoint, _timeout) do
    # The request, which can hold private data, may be part of the reason.
    kind =
      case reason do
        %{__exception__: true, __struct__: module} -> inspect(module)
        {:exit, {:timeout, _}} -> "the connection did not respond"
        _ -> "the connection process stopped"
      end

    Error.RPC.exception(message: "#{describe(call, endpoint)}: #{kind}", details: kind)
  end

  defp timeout_error(call, endpoint, timeout) do
    Error.RPCTimeout.exception(
      message: "#{describe(call, endpoint)}: no answer within #{timeout} ms",
      timeout_ms: timeout
    )
  end

  defp describe({_stub, _service, rpc_name}, endpoint), do: "#{rpc_name} at #{endpoint}"

  defp unary_timeout(service, rpc_name, override) do
    profile = Sw4rm.TimeoutProfiles.profile_for_rpc(service, rpc_name)

    case Sw4rm.TimeoutProfiles.effective_timeout(profile, override) do
      0 -> :infinity
      ms -> ms
    end
  end

  defp deadline(:infinity), do: :infinity
  defp deadline(timeout), do: System.monotonic_time(:millisecond) + timeout

  # An atom sorts after every number, so min/2 works with :infinity.
  defp time_left(:infinity), do: :infinity
  defp time_left(deadline), do: max(deadline - System.monotonic_time(:millisecond), 0)
end
