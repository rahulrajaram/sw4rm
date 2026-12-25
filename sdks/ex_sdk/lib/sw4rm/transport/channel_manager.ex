defmodule Sw4rm.Transport.ChannelManager do
  @moduledoc """
  Keeps one gRPC connection for each service address. Each stream has its own.

  The SDK application starts one manager under this module's name, and all
  clients use it. An address is connected on first use. A connection that was
  lost is made again by the next call.

  Pass `channel_manager: other` to a unary call to use a manager of your own.
  """
  use GenServer

  alias GRPC.Client.Adapters.Mint.ConnectionProcess
  alias Sw4rm.Transport.Address

  @connect_timeout 10_000
  @probe_timeout 100

  # -- Client API --

  @doc """
  Start a manager.

  The default name is taken by the manager that the SDK started. Starting it
  again returns that one.
  """
  def start_link(opts \\ []) do
    name = Keyword.get(opts, :name, __MODULE__)

    case GenServer.start_link(__MODULE__, opts, name: name) do
      {:error, {:already_started, pid}} when name == __MODULE__ -> {:ok, pid}
      other -> other
    end
  end

  @doc """
  Return a live channel for an address, connecting if there is none.

  Waits at most `timeout` milliseconds. The error is a `Sw4rm.Error.Validation`
  for an address that cannot be used, and otherwise a
  `Sw4rm.Error.RPCUnavailable` that names the address.
  """
  @spec get_channel(GenServer.server(), String.t(), timeout()) ::
          {:ok, GRPC.Channel.t()} | {:error, Exception.t()}
  def get_channel(server, endpoint, timeout \\ @connect_timeout) do
    with {:ok, target} <- Address.parse(endpoint) do
      call(server, {:get_channel, target}, timeout, endpoint)
    end
  end

  @doc "Drop the connection to an address and make a new one."
  @spec reconnect(GenServer.server(), String.t(), timeout()) ::
          {:ok, GRPC.Channel.t()} | {:error, Exception.t()}
  def reconnect(server, endpoint, timeout \\ @connect_timeout) do
    with {:ok, target} <- Address.parse(endpoint) do
      call(server, {:reconnect, target}, timeout, endpoint)
    end
  end

  # The library ends the process of a connection that the service closed, but
  # not always if the connection broke while it sent a request. Such a process
  # refuses every call, so a failed call asks for it to be replaced.
  @doc false
  def drop_closed(server, endpoint, channel) do
    with {:ok, target} <- Address.parse(endpoint),
         {:ok, %{adapter_payload: %{conn_pid: pid}}} when is_pid(pid) <-
           GRPC.Client.Connection.pick_channel(channel),
         true <- closed?(pid) do
      GenServer.cast(server, {:drop, target, channel.ref})
    end

    :ok
  end

  # Cancelling a request that does not exist does nothing on an open connection,
  # and is an error on a closed one.
  defp closed?(pid) do
    match?({:error, _closed}, ConnectionProcess.cancel(pid, make_ref(), @probe_timeout))
  catch
    :exit, _reason -> false
  end

  @doc "Disconnect all channels."
  @spec disconnect_all(GenServer.server()) :: :ok
  def disconnect_all(server), do: GenServer.call(server, :disconnect_all)

  @doc "List the connected addresses, each as `host:port`."
  @spec connected_endpoints(GenServer.server()) :: [String.t()]
  def connected_endpoints(server), do: GenServer.call(server, :connected_endpoints)

  defp call(server, request, timeout, endpoint) do
    case GenServer.call(server, request, timeout) do
      {:ok, channel} -> {:ok, channel}
      {:error, reason} -> {:error, unavailable(endpoint, reason)}
    end
  catch
    :exit, {:timeout, _} -> {:error, unavailable(endpoint, "no connection within #{timeout} ms")}
    :exit, {reason, _} -> {:error, unavailable(endpoint, reason)}
  end

  @doc false
  def unavailable(endpoint, reason) do
    Sw4rm.Error.RPCUnavailable.exception(
      message:
        "cannot connect to #{endpoint}: #{describe(reason)}. Is the service running there?",
      endpoint: endpoint
    )
  end

  defp describe(reason) when is_binary(reason), do: reason
  defp describe(:noproc), do: "the channel manager is not running"
  defp describe({:shutdown, reason}), do: describe(reason)
  defp describe({:down, reason}), do: describe(reason)
  defp describe({:error, reason}), do: describe(reason)
  defp describe(%{__exception__: true} = error), do: Exception.message(error)
  defp describe(reason), do: inspect(reason)

  # -- Callbacks --

  @impl true
  def init(_opts) do
    # So that terminate/2 closes the connections.
    Process.flag(:trap_exit, true)
    {:ok, %{channels: %{}, connecting: %{}}}
  end

  @impl true
  def handle_call({:get_channel, target}, from, s) do
    case Map.fetch(s.channels, target) do
      {:ok, channel} ->
        if live?(channel),
          do: {:reply, {:ok, channel}, s},
          else: {:noreply, s |> drop(target) |> connect(target, from)}

      :error ->
        {:noreply, connect(s, target, from)}
    end
  end

  def handle_call({:reconnect, target}, from, s) do
    {:noreply, s |> drop(target) |> connect(target, from)}
  end

  def handle_call(:disconnect_all, _from, s) do
    Enum.each(s.channels, fn {_target, channel} -> disconnect(channel) end)
    {:reply, :ok, %{s | channels: %{}}}
  end

  def handle_call(:connected_endpoints, _from, s) do
    {:reply, for({target, channel} <- s.channels, live?(channel), do: target), s}
  end

  # Another call may have replaced the channel already.
  @impl true
  def handle_cast({:drop, target, ref}, s) do
    case s.channels do
      %{^target => %{ref: ^ref}} -> {:noreply, drop(s, target)}
      _ -> {:noreply, s}
    end
  end

  @impl true
  def handle_info({ref, {target, result}}, s) when is_reference(ref) do
    Process.demonitor(ref, [:flush])
    {:noreply, connected(s, target, result)}
  end

  def handle_info({:DOWN, ref, :process, _pid, reason}, s) do
    case Enum.find(s.connecting, fn {_target, {task_ref, _waiting}} -> task_ref == ref end) do
      {target, _} -> {:noreply, connected(s, target, {:error, reason})}
      nil -> {:noreply, s}
    end
  end

  # From a connecting task, which is linked, or from a supervisor that shares
  # this process and is stopping it.
  def handle_info({:EXIT, _pid, reason}, s) when reason in [:shutdown, :kill],
    do: {:stop, reason, s}

  def handle_info(_message, s), do: {:noreply, s}

  @impl true
  def terminate(_reason, s) do
    Enum.each(s.channels, fn {_target, channel} -> disconnect(channel) end)
  end

  # -- Helpers --

  # Connects in another process, so that one address that does not answer does
  # not delay the calls to the others.
  defp connect(s, target, from) do
    {ref, waiting} =
      Map.get_lazy(s.connecting, target, fn ->
        task =
          Task.async(fn ->
            {target,
             GRPC.Stub.connect(target,
               adapter: GRPC.Client.Adapters.Mint,
               adapter_opts: [transport_opts: [timeout: @connect_timeout]],
               connect_timeout: @connect_timeout
             )}
          end)

        {task.ref, []}
      end)

    put_in(s.connecting[target], {ref, [from | waiting]})
  end

  defp connected(s, target, result) do
    {{_ref, waiting}, connecting} = Map.pop(s.connecting, target)
    Enum.each(waiting, &GenServer.reply(&1, result))

    channels =
      case result do
        {:ok, channel} -> Map.put(s.channels, target, channel)
        {:error, _reason} -> s.channels
      end

    %{s | connecting: connecting, channels: channels}
  end

  defp drop(s, target) do
    {channel, channels} = Map.pop(s.channels, target)
    if channel, do: disconnect(channel)
    %{s | channels: channels}
  end

  # The library makes a lost connection again by itself, but waits up to two
  # minutes between attempts. A call should not have to wait for that.
  defp live?(channel) do
    case GRPC.Client.Connection.pick_channel(channel) do
      {:ok, %{adapter_payload: %{conn_pid: pid}}} when is_pid(pid) -> Process.alive?(pid)
      _ -> false
    end
  end

  defp disconnect(channel) do
    GRPC.Stub.disconnect(channel)
  catch
    _kind, _reason -> :ok
  end
end
