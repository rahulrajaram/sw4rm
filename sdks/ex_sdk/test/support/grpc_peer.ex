defmodule Sw4rm.Test.GrpcPeer do
  @moduledoc false

  # A gRPC server for tests, on a port that the system picks. It speaks enough of
  # HTTP/2 for the client under test. The server package of the gRPC library would
  # be one more dependency.
  #
  # `start/2` takes a generated service module and a map from RPC name, such as
  # `:send_message`, to a function of the request and the call. The function runs
  # in a process of its own, which is killed when the client cancels, and returns
  # a response struct, `{:error, status, message}`, or `:done` after `push/2`.

  import Bitwise
  import Mint.HTTP2.Frame, except: [inspect: 1, encode: 1]

  alias Mint.HTTP2.Frame

  defstruct [:connection, :id, :headers]

  @preface "PRI * HTTP/2.0\r\n\r\nSM\r\n\r\n"

  @doc "Start a peer that is linked to the caller. Options: `:port`."
  def start(service, handlers, opts \\ []) do
    parent = self()

    pid =
      spawn_link(fn ->
        Process.flag(:trap_exit, true)

        {:ok, listener} =
          :gen_tcp.listen(opts[:port] || 0,
            mode: :binary,
            active: false,
            reuseaddr: true,
            ip: {127, 0, 0, 1}
          )

        {:ok, port} = :inet.port(listener)
        send(parent, {self(), port})
        config = %{service: service, handlers: handlers}
        acceptor = spawn_link(fn -> accept(listener, config) end)
        supervise(listener, acceptor, parent)
      end)

    receive do
      {^pid, port} -> %{pid: pid, port: port, address: "127.0.0.1:#{port}"}
    end
  end

  @doc "Stop a peer and cut its connections."
  def stop(%{pid: pid}) do
    Process.unlink(pid)
    ref = Process.monitor(pid)
    send(pid, :stop)

    receive do
      {:DOWN, ^ref, :process, _pid, _reason} -> :ok
    end
  end

  @doc "Send one message of a stream, waiting while the client's window is full."
  def push(%__MODULE__{} = call, message), do: request(call, {:push, encode(message)})

  @doc "Confirm a stream before any message exists."
  def confirm(%__MODULE__{} = call), do: request(call, :confirm)

  defp request(%{connection: connection, id: id}, what) do
    ref = Process.monitor(connection)
    send(connection, {what, id, self(), ref})

    receive do
      {^ref, :ok} -> Process.demonitor(ref, [:flush])
      {:DOWN, ^ref, :process, _pid, _reason} -> exit(:normal)
    end

    :ok
  end

  defp supervise(listener, acceptor, parent) do
    receive do
      :stop ->
        :gen_tcp.close(listener)
        Process.exit(acceptor, :kill)
        exit(:shutdown)

      {:EXIT, ^parent, reason} ->
        exit(reason)

      _other ->
        supervise(listener, acceptor, parent)
    end
  end

  defp accept(listener, config) do
    config = Map.put(config, :acceptor, self())

    with {:ok, socket} <- :gen_tcp.accept(listener) do
      pid =
        spawn_link(fn ->
          receive do: (:go -> serve(socket, config))
        end)

      :ok = :gen_tcp.controlling_process(socket, pid)
      send(pid, :go)
      accept(listener, config)
    end
  end

  defp serve(socket, config) do
    Process.flag(:trap_exit, true)
    {:ok, @preface} = :gen_tcp.recv(socket, byte_size(@preface))
    :ok = :gen_tcp.send(socket, Frame.encode(settings(params: [])))
    :ok = :inet.setopts(socket, active: true)

    loop(
      Map.merge(config, %{
        socket: socket,
        buffer: "",
        decoder: HPAX.new(4096),
        window: 65_535,
        initial_window: 65_535,
        streams: %{}
      })
    )
  end

  defp loop(s) do
    receive do
      {:tcp, _socket, data} ->
        loop(parse(%{s | buffer: s.buffer <> data}))

      {:tcp_closed, _socket} ->
        Enum.each(s.streams, fn {_id, stream} -> kill(stream) end)

      {:confirm, id, from, ref} ->
        s = start_response(s, id)
        send(from, {ref, :ok})
        loop(s)

      {{:push, data}, id, from, ref} ->
        s = start_response(s, id)
        loop(flush(update(s, id, &%{&1 | queue: &1.queue ++ [{data, {from, ref}}]})))

      {:result, id, result} ->
        loop(finish(s, id, result))

      {:EXIT, pid, reason} ->
        if pid == s.acceptor, do: exit(reason), else: loop(s)
    end
  end

  defp parse(s) do
    case Frame.decode_next(s.buffer) do
      {:ok, frame, rest} -> parse(frame(frame, %{s | buffer: rest}))
      :more -> s
    end
  end

  defp frame(settings(flags: flags, params: params), s) do
    if flag_set?(flags, :settings, :ack) do
      s
    else
      send_frame(s, settings(flags: set_flags(:settings, [:ack]), params: []))
      %{s | initial_window: Keyword.get(params, :initial_window_size, s.initial_window)}
    end
  end

  defp frame(ping(flags: 0, opaque_data: data), s),
    do: send_frame(s, ping(flags: set_flags(:ping, [:ack]), opaque_data: data))

  defp frame(window_update(stream_id: 0, window_size_increment: n), s),
    do: flush(%{s | window: s.window + n})

  defp frame(window_update(stream_id: id, window_size_increment: n), s),
    do: flush(update(s, id, &%{&1 | window: &1.window + n}))

  defp frame(headers(stream_id: id, hbf: block), s) do
    {:ok, headers, decoder} = HPAX.decode(block, s.decoder)
    headers = Map.new(headers)

    stream = %{
      path: headers[":path"],
      headers: headers,
      body: "",
      pid: nil,
      started?: false,
      window: s.initial_window,
      queue: []
    }

    %{s | decoder: decoder, streams: Map.put(s.streams, id, stream)}
  end

  defp frame(data(stream_id: id, flags: flags, data: data), s) do
    if data != "" do
      send_frame(s, window_update(stream_id: 0, window_size_increment: byte_size(data)))
    end

    s = update(s, id, &%{&1 | body: &1.body <> data})
    if flag_set?(flags, :data, :end_stream), do: run(s, id), else: s
  end

  defp frame(rst_stream(stream_id: id), s) do
    {stream, streams} = Map.pop(s.streams, id)
    if stream, do: kill(stream)
    %{s | streams: streams}
  end

  defp frame(_other, s), do: s

  defp run(s, id) do
    connection = self()
    stream = Map.fetch!(s.streams, id)
    name = stream.path |> Path.basename() |> Macro.underscore() |> String.to_atom()
    <<_compressed, size::32, message::binary-size(size)>> = stream.body

    rpc =
      Enum.find(s.service.__rpc_calls__(), fn rpc ->
        stream.path == "/#{s.service.__meta__(:name)}/#{elem(rpc, 0)}"
      end)

    handler = rpc && s.handlers[name]

    pid =
      spawn_link(fn ->
        result =
          if handler do
            {module, _stream?} = elem(rpc, 1)
            call = %__MODULE__{connection: connection, id: id, headers: stream.headers}
            handler.(module.decode(message), call)
          else
            {:error, 12, "Method not found!"}
          end

        send(connection, {:result, id, result})
      end)

    update(s, id, &%{&1 | pid: pid})
  end

  defp finish(s, id, {:error, status, message}) do
    s = start_response(s, id)
    trailers(s, id, status, message)
  end

  defp finish(s, id, :done), do: finish(s, id, {:error, 0, ""})

  defp finish(s, id, response) do
    s = start_response(s, id)
    s = flush(update(s, id, &%{&1 | queue: [{encode(response), nil}]}))
    trailers(s, id, 0, "")
  end

  defp trailers(s, id, status, message) do
    if Map.has_key?(s.streams, id) do
      block = literals([{"grpc-status", "#{status}"}, {"grpc-message", message}])
      flags = set_flags(:headers, [:end_headers, :end_stream])
      send_frame(s, headers(stream_id: id, flags: flags, hbf: block))
    end

    %{s | streams: Map.delete(s.streams, id)}
  end

  defp start_response(s, id) do
    case s.streams do
      %{^id => %{started?: false}} ->
        block = literals([{":status", "200"}, {"content-type", "application/grpc"}])
        flags = set_flags(:headers, [:end_headers])
        send_frame(s, headers(stream_id: id, flags: flags, hbf: block))
        update(s, id, &%{&1 | started?: true})

      _ ->
        s
    end
  end

  # Sends whole messages in frames of 16 KiB while both windows allow it.
  defp flush(s) do
    Enum.reduce(Map.keys(s.streams), s, fn id, s -> flush(s, id) end)
  end

  defp flush(s, id) do
    case s.streams[id] do
      %{queue: [{data, reply} | rest], window: window} ->
        n = Enum.min([byte_size(data), window, s.window, 16_384])

        cond do
          data == "" ->
            with {from, ref} <- reply, do: send(from, {ref, :ok})
            flush(update(s, id, &%{&1 | queue: rest}), id)

          n <= 0 ->
            s

          true ->
            <<chunk::binary-size(n), left::binary>> = data
            send_frame(s, data(stream_id: id, flags: 0, data: chunk))

            %{s | window: s.window - n}
            |> update(id, &%{&1 | window: window - n, queue: [{left, reply} | rest]})
            |> flush(id)
        end

      _ ->
        s
    end
  end

  # Literal header fields, which leave the peer's table alone.
  defp literals(list) do
    for {name, value} <- list, do: [0, string(name), string(value)]
  end

  defp string(value) when byte_size(value) < 127, do: [byte_size(value), value]

  defp string(value) do
    rest = byte_size(value) - 127
    [127, varint(rest), value]
  end

  defp varint(n) when n < 128, do: [n]
  defp varint(n), do: [(n &&& 127) ||| 128 | varint(n >>> 7)]

  defp encode(%module{} = message) do
    data = module.encode(message)
    <<0, byte_size(data)::32, data::binary>>
  end

  defp update(s, id, fun) do
    if Map.has_key?(s.streams, id),
      do: %{s | streams: Map.update!(s.streams, id, fun)},
      else: s
  end

  defp send_frame(s, frame) do
    _ = :gen_tcp.send(s.socket, Frame.encode(frame))
    s
  end

  defp kill(%{pid: pid}) when is_pid(pid), do: Process.exit(pid, :kill)
  defp kill(_stream), do: :ok
end
