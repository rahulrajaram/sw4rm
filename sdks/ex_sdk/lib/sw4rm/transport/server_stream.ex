defmodule Sw4rm.Transport.ServerStream do
  @moduledoc false

  # One server-streaming call, on a connection of its own, in a process of its own.
  #
  # The adapters of the gRPC library either read a stream without limit or lose
  # the connection when a stream is cancelled. This process asks the server for
  # more only when the reader has taken what is here, so a slow reader slows the
  # server. Closing the connection cancels the call, which happens when the
  # enumeration ends and when the process that opened the stream exits.

  alias Mint.HTTP2
  alias Sw4rm.Transport.{Address, ChannelManager}

  @connect_timeout 10_000
  # What the server may send before the reader has taken anything.
  @window 1_048_576
  @max_message_bytes 16 * 1_048_576

  # gRPC servers refuse a client that pings more often than every five minutes.
  @ping_interval 360_000
  @ping_timeout 20_000

  @doc """
  Send `request` to the RPC at `path` and return a stream of decoded responses.

  Options:

  - `:timeout` - milliseconds for the whole stream, or `:infinity`
  - `:confirm` - how long to wait for the server to accept. After that the stream
    is returned anyway, and a later error is its only item. Older routers accept
    a stream only with its first message.
  """
  @spec open(String.t(), String.t(), struct(), module(), keyword()) ::
          {:ok, Enumerable.t()} | {:error, Exception.t()}
  def open(endpoint, path, request, response_module, opts) do
    with {:ok, target} <- Address.parse(endpoint) do
      owner = self()
      # Encoded here, so that a wrong request raises in the caller.
      message = request.__struct__.encode(request)
      call = {path, message, response_module, opts[:timeout]}
      pid = spawn(fn -> init(owner, endpoint, target, call) end)

      case ask(pid, :open, opts[:confirm]) do
        {:error, error} ->
          Process.exit(pid, :kill)
          {:error, error}

        _opened_or_late ->
          {:ok, stream(pid)}
      end
    end
  end

  defp stream(pid) do
    Stream.resource(
      fn -> pid end,
      fn
        nil ->
          {:halt, nil}

        pid ->
          case ask(pid, :next, :infinity) do
            {:ok, message} -> {[{:ok, message}], pid}
            {:error, error} -> {[{:error, error}], pid}
            :done -> {:halt, pid}
            # An end that the server did not send is not the end of the data.
            :closed -> {[error(:unknown, "the stream process stopped")], nil}
          end
      end,
      fn pid -> if pid, do: Process.exit(pid, :kill) end
    )
  end

  # The alias keeps a late answer out of the caller's mailbox.
  defp ask(pid, question, wait) do
    ref = Process.monitor(pid, alias: :reply_demonitor)
    send(pid, {question, ref})

    receive do
      {^ref, answer} -> answer
      {:DOWN, ^ref, :process, _pid, _reason} -> :closed
    after
      wait ->
        Process.demonitor(ref, [:flush])
        :late
    end
  end

  # -- The process --

  defp init(owner, endpoint, target, {path, message, response_module, timeout}) do
    state = %{
      owner: Process.monitor(owner),
      response_module: response_module,
      conn: nil,
      call: nil,
      # {question, ref} of a caller that waits.
      asked: [],
      accepted?: false,
      queue: :queue.new(),
      buffer: "",
      # Bytes that were read but not yet given back to the server's window.
      unreleased: 0,
      trailers: nil,
      # :done or {:error, error} once the call has ended.
      result: nil,
      ping: nil
    }

    if timeout != :infinity, do: Process.send_after(self(), :deadline, timeout)

    connect_timeout = min(timeout, @connect_timeout)

    with {:ok, conn} <- connect(target, connect_timeout),
         {:ok, conn, call} <- request(conn, path, message, timeout) do
      Process.send_after(self(), :handshake_timeout, connect_timeout)
      Process.send_after(self(), :ping, @ping_interval)
      loop(%{state | conn: conn, call: call})
    else
      {:error, reason} ->
        loop(finish(state, {:error, ChannelManager.unavailable(endpoint, reason)}))

      {:error, _conn, reason} ->
        loop(finish(state, unavailable(reason)))
    end
  end

  defp connect(target, timeout) do
    [_, host, port] = Regex.run(~r/\A\[?(.+?)\]?:(\d+)\z/, target)

    address =
      case :inet.parse_strict_address(String.to_charlist(host)) do
        {:ok, address} -> address
        {:error, _reason} -> host
      end

    HTTP2.connect(:http, address, String.to_integer(port),
      hostname: host,
      transport_opts: [timeout: timeout, nodelay: true],
      client_settings: [initial_window_size: @window, enable_push: false],
      stream_window_refill: :manual
    )
  end

  defp request(conn, path, message, timeout) do
    headers =
      [
        {"content-type", "application/grpc"},
        {"te", "trailers"},
        {"user-agent", "sw4rm-elixir/#{Sw4rm.version()}"}
      ] ++ if(timeout == :infinity, do: [], else: [{"grpc-timeout", grpc_timeout(timeout)}])

    HTTP2.request(conn, "POST", path, headers, [<<0, byte_size(message)::32>>, message])
  end

  # At most eight digits are allowed.
  defp grpc_timeout(ms) when ms < 100_000_000, do: "#{ms}m"
  defp grpc_timeout(ms), do: "#{div(ms, 1000)}S"

  defp loop(state) do
    state = answer(state)
    owner = state.owner

    receive do
      {:DOWN, ^owner, :process, _pid, _reason} ->
        :ok

      {question, ref} when question in [:open, :next] ->
        loop(%{state | asked: state.asked ++ [{question, ref}]})

      :deadline ->
        loop(finish(state, error(:deadline_exceeded, "the deadline of the stream has passed")))

      :handshake_timeout ->
        if state.result == nil and HTTP2.handshaking?(state.conn),
          do: loop(finish(state, unavailable(:no_answer))),
          else: loop(state)

      :ping ->
        loop(ping(state))

      {:ping_timeout, ping} ->
        if state.ping == ping,
          do: loop(finish(state, unavailable(:no_answer))),
          else: loop(state)

      message ->
        loop(received(state, message))
    end
  end

  defp received(%{result: nil} = state, message) do
    case HTTP2.stream(state.conn, message) do
      :unknown ->
        state

      {:ok, conn, responses} ->
        Enum.reduce(responses, %{state | conn: conn}, &response/2)

      {:error, conn, reason, responses} ->
        state = Enum.reduce(responses, %{state | conn: conn}, &response/2)
        finish(state, unavailable(reason))
    end
  end

  defp received(state, _message), do: state

  defp ping(%{result: nil} = state) do
    case HTTP2.ping(state.conn) do
      {:ok, conn, ping} ->
        Process.send_after(self(), {:ping_timeout, ping}, @ping_timeout)
        Process.send_after(self(), :ping, @ping_interval)
        %{state | conn: conn, ping: ping}

      {:error, conn, reason} ->
        finish(%{state | conn: conn}, unavailable(reason))
    end
  end

  defp ping(state), do: state

  # Nothing after the end of the call matters.
  defp response(_response, %{result: result} = state) when result != nil, do: state
  defp response({:pong, ping}, %{ping: ping} = state), do: %{state | ping: nil}
  defp response({:status, call, 200}, %{call: call} = state), do: state

  defp response({:status, call, status}, %{call: call} = state) do
    finish(state, error(:unavailable, "the server answered with HTTP status #{status}"))
  end

  defp response({:headers, call, headers}, %{call: call} = state) do
    if List.keymember?(headers, "grpc-status", 0),
      do: %{state | trailers: headers},
      else: %{state | accepted?: true}
  end

  defp response({:data, call, data}, %{call: call} = state) do
    %{state | buffer: state.buffer <> data, unreleased: state.unreleased + byte_size(data)}
    |> messages()
    |> release()
  end

  defp response({:done, call}, %{call: call} = state) do
    case state.trailers && List.keyfind(state.trailers, "grpc-status", 0) do
      {_, "0"} when state.buffer == "" -> finish(state, :done)
      {_, "0"} -> finish(state, error(:internal, "the last message was cut"))
      {_, status} -> finish(state, refused(status, state.trailers))
      nil -> finish(state, unavailable(:closed))
    end
  end

  defp response({:error, call, reason}, %{call: call} = state),
    do: finish(state, unavailable(reason))

  defp response(_other, state), do: state

  defp messages(%{buffer: <<1, _::binary>>} = state),
    do: finish(state, error(:internal, "the server sent a compressed message"))

  defp messages(%{buffer: <<_, size::32, _::binary>>} = state) when size > @max_message_bytes,
    do: finish(state, error(:resource_exhausted, "a message of #{size} bytes is too large"))

  defp messages(%{buffer: <<_, size::32, message::binary-size(size), rest::binary>>} = state) do
    # A copy, so that a small message does not keep the whole read alive.
    message = state.response_module.decode(:binary.copy(message))
    messages(%{state | buffer: rest, queue: :queue.in(message, state.queue)})
  rescue
    _ -> finish(state, error(:internal, "the server sent a message that cannot be decoded"))
  end

  defp messages(state), do: state

  # The rest of an incomplete message has to come even if the reader waits for
  # it, so all bytes are released once no complete message is left.
  defp release(%{unreleased: size, result: nil} = state) when size > 0 do
    if :queue.is_empty(state.queue) do
      case HTTP2.refill_window(state.conn, state.call, size) do
        {:ok, conn} -> %{state | conn: conn, unreleased: 0}
        {:error, conn, reason} -> finish(%{state | conn: conn}, unavailable(reason))
      end
    else
      state
    end
  end

  defp release(state), do: state

  defp finish(%{result: nil} = state, result) do
    if state.conn, do: HTTP2.close(state.conn)
    %{state | result: result, buffer: ""}
  end

  defp finish(state, _result), do: state

  defp answer(%{asked: []} = state), do: state

  defp answer(%{asked: [{:open, ref} | asked]} = state) do
    cond do
      match?({:error, _}, state.result) and :queue.is_empty(state.queue) and not state.accepted? ->
        reply(state, ref, state.result, asked)

      state.accepted? or state.result != nil or not :queue.is_empty(state.queue) ->
        reply(state, ref, :opened, asked)

      # A read is asked for only after open/5 has stopped waiting.
      asked != [] ->
        answer(%{state | asked: asked})

      true ->
        state
    end
  end

  defp answer(%{asked: [{:next, ref} | asked]} = state) do
    case :queue.out(state.queue) do
      {{:value, message}, queue} ->
        release(reply(%{state | queue: queue}, ref, {:ok, message}, asked))

      {:empty, _queue} when state.result != nil ->
        # An error is given once, then the stream is over.
        reply(%{state | result: :done}, ref, state.result, asked)

      {:empty, _queue} ->
        state
    end
  end

  defp reply(state, ref, answer, asked) do
    send(ref, {ref, answer})
    answer(%{state | asked: asked})
  end

  defp refused(status, trailers) do
    message =
      case List.keyfind(trailers, "grpc-message", 0) do
        {_, message} -> URI.decode(message)
        nil -> ""
      end

    {:error, %GRPC.RPCError{status: String.to_integer(status), message: message}}
  end

  defp unavailable(%{__exception__: true} = error),
    do: error(:unavailable, Exception.message(error))

  defp unavailable(:closed), do: error(:unavailable, "the connection was closed")
  defp unavailable(:no_answer), do: error(:unavailable, "the server does not answer")

  defp error(status, message),
    do: {:error, GRPC.RPCError.exception(status: status, message: message)}
end
