defmodule Sw4rm.Transport.ClientTest do
  use ExUnit.Case, async: true

  import ExUnit.CaptureLog

  alias Sw4rm.Clients.{NegotiationRoom, Registry, Router, Tool}
  alias Sw4rm.Error.{RPC, RPCTimeout, RPCUnavailable, Validation}
  alias Sw4rm.Proto.NegotiationRoom.{WaitForDecisionRequest, WaitForDecisionResponse}
  alias Sw4rm.Proto.Registry.{HeartbeatRequest, HeartbeatResponse}
  alias Sw4rm.Proto.Router.{SendMessageRequest, SendMessageResponse, StreamItem, StreamRequest}
  alias Sw4rm.Proto.Tool.{ToolCall, ToolFrame, ToolService}
  alias Sw4rm.Test.GrpcPeer
  alias Sw4rm.Transport.ChannelManager

  @router Sw4rm.Proto.Router.RouterService.Service
  @registry Sw4rm.Proto.Registry.RegistryService.Service
  @tool ToolService.Service

  defp unused_address do
    {:ok, socket} = :gen_tcp.listen(0, ip: {127, 0, 0, 1})
    {:ok, port} = :inet.port(socket)
    :gen_tcp.close(socket)
    "127.0.0.1:#{port}"
  end

  # A listener that accepts connections and says nothing.
  defp silent_address do
    {:ok, socket} = :gen_tcp.listen(0, ip: {127, 0, 0, 1})
    {:ok, port} = :inet.port(socket)
    "127.0.0.1:#{port}"
  end

  defp elapsed(fun) do
    {us, result} = :timer.tc(fun)
    {div(us, 1000), result}
  end

  describe "without any setup" do
    test "a call and a stream work, also in http:// form" do
      peer =
        GrpcPeer.start(@router, %{
          send_message: fn _request, _call -> %SendMessageResponse{accepted: true} end,
          stream_incoming: fn _request, call ->
            GrpcPeer.push(call, %StreamItem{seq: 1}) && :done
          end
        })

      assert {:ok, %{accepted: true}} =
               Router.send_message(%SendMessageRequest{}, endpoint: peer.address)

      assert {:ok, stream} =
               Router.stream_incoming(%StreamRequest{}, endpoint: "http://" <> peer.address)

      assert [{:ok, %{seq: 1}}] = Enum.to_list(stream)
    end

    @tag :capture_log
    test "a server that is down gives an error that names the address" do
      address = unused_address()

      for call <- [&Router.send_message/2, &Router.stream_incoming/2] do
        request =
          if call == (&Router.send_message/2), do: %SendMessageRequest{}, else: %StreamRequest{}

        assert {:error, %RPCUnavailable{endpoint: ^address} = error} =
                 call.(request, endpoint: address)

        assert error.message =~ address
        assert error.message =~ "refused"
      end
    end

    test "an address with https, or none, is refused before anything is sent" do
      assert {:error, %Validation{message: message}} =
               Router.send_message(%SendMessageRequest{}, endpoint: "https://127.0.0.1:1")

      assert message =~ "TLS"
      assert {:error, %Validation{}} = Router.stream_incoming(%StreamRequest{}, endpoint: "")
      assert {:error, %Validation{}} = Router.stream_incoming(%StreamRequest{}, endpoint: nil)
    end
  end

  describe "deadlines" do
    test "the profile of the RPC gives the default and the limits" do
      test = self()

      # The deadline that the server is told, which is the time that is left.
      answer = fn _request, call ->
        send(test, {:timeout, Integer.parse(call.headers["grpc-timeout"])})
        {:error, 3, "no"}
      end

      peer = GrpcPeer.start(@router, %{send_message: answer})

      ExUnit.CaptureLog.capture_log(fn ->
        for {opts, limit} <- [{[], 10_000}, {[timeout: 10], 1_000}, {[timeout: 0], 10_000}] do
          Router.send_message(%SendMessageRequest{}, [endpoint: peer.address] ++ opts)
          assert_received {:timeout, {told, unit}}
          assert told * %{"S" => 1_000, "m" => 1, "u" => 0.001}[unit] >= limit - 900
          assert told * %{"S" => 1_000, "m" => 1, "u" => 0.001}[unit] <= limit
        end
      end)
    end

    test "a caller's own is honoured, retries included" do
      peer =
        GrpcPeer.start(@registry, %{heartbeat: fn _request, _call -> Process.sleep(:infinity) end})

      {ms, result} =
        elapsed(fn ->
          Registry.heartbeat(%HeartbeatRequest{},
            endpoint: peer.address,
            timeout: 1_200,
            retry: [max_attempts: 5]
          )
        end)

      assert {:error, %RPCTimeout{timeout_ms: 1_200, message: message}} = result
      assert message =~ "heartbeat at #{peer.address}"
      assert ms in 1_100..2_500
    end

    @tag :capture_log
    test "one covers a listener that never speaks" do
      {ms, result} =
        elapsed(fn ->
          Router.send_message(%SendMessageRequest{}, endpoint: silent_address(), timeout: 1_000)
        end)

      assert {:error, %module{}} = result
      assert module in [RPCTimeout, RPCUnavailable]
      assert ms < 3_000
    end

    test "waiting for a decision gets longer than the wait, and is not repeated" do
      test = self()

      peer =
        GrpcPeer.start(Sw4rm.Proto.NegotiationRoom.NegotiationRoomService.Service, %{
          wait_for_decision: fn request, _call ->
            send(test, {:waited, request.timeout_seconds})

            if request.timeout_seconds == 1,
              do: {:error, 4, "no decision"},
              else: %WaitForDecisionResponse{}
          end
        })

      opts = [endpoint: peer.address]

      assert {:error, %RPCTimeout{message: gave_up, timeout_ms: nil}} =
               NegotiationRoom.wait_for_decision(
                 %WaitForDecisionRequest{timeout_seconds: 1},
                 opts
               )

      assert gave_up =~ "the service gave up: no decision"
      assert_received {:waited, 1}
      refute_received {:waited, 1}

      assert {:ok, _} =
               NegotiationRoom.wait_for_decision(
                 %WaitForDecisionRequest{timeout_seconds: 60},
                 opts
               )
    end
  end

  describe "retries" do
    setup do
      test = self()

      fail = fn _request, _call ->
        send(test, :called)
        {:error, 14, "gone"}
      end

      %{fail: fail}
    end

    defp calls(n \\ 0) do
      receive do
        :called -> calls(n + 1)
      after
        0 -> n
      end
    end

    test "a tool call and a send run once unless the caller allows more", %{fail: fail} do
      tool = GrpcPeer.start(@tool, %{call: fail})
      router = GrpcPeer.start(@router, %{send_message: fail})

      assert {:error, %RPCUnavailable{}} =
               Tool.call(%ToolCall{}, endpoint: tool.address)

      assert calls() == 1
      assert {:error, _} = Router.send_message(%SendMessageRequest{}, endpoint: router.address)
      assert calls() == 1

      assert {:error, _} =
               Tool.call(%ToolCall{},
                 endpoint: tool.address,
                 retry: [max_attempts: 3, backoff_ms: 1]
               )

      assert calls() == 3
    end

    test "a call that can be repeated safely is", %{fail: fail} do
      peer = GrpcPeer.start(@registry, %{heartbeat: fail})
      assert {:error, _} = Registry.heartbeat(%HeartbeatRequest{}, endpoint: peer.address)
      assert calls() == 3
    end
  end

  describe "errors" do
    test "carry the status and the address" do
      peer = GrpcPeer.start(@router, %{send_message: fn _, _ -> {:error, 8, "too large"} end})

      assert {:error, %RPC{status_code: 8, details: "too large", message: message}} =
               Router.send_message(%SendMessageRequest{}, endpoint: peer.address)

      assert message =~ peer.address
    end

    test "a router without delivery acknowledgements is named once in the log" do
      peer = GrpcPeer.start(@router, %{})

      log =
        capture_log(fn ->
          for seq <- 1..2 do
            assert {:error, %RPC{status_code: 12, message: message}} =
                     Router.ack_delivery("a", seq, endpoint: peer.address)

            assert message =~ "Upgrade the routers"
          end
        end)

      assert [_, _] = String.split(log, "does not support delivery acknowledgements")
    end
  end

  describe "connections" do
    @tag :capture_log
    test "a call works again as soon as the server is back" do
      handlers = %{heartbeat: fn _, _ -> %HeartbeatResponse{ok: true} end}
      peer = GrpcPeer.start(@registry, handlers)
      call = fn -> Registry.heartbeat(%HeartbeatRequest{}, endpoint: peer.address) end
      assert {:ok, %{ok: true}} = call.()

      GrpcPeer.stop(peer)
      assert {:error, %RPCUnavailable{}} = call.()
      GrpcPeer.start(@registry, handlers, port: peer.port)
      assert {:ok, %{ok: true}} = call.()
    end

    # The library can keep the process of a connection that broke while it sent.
    test "a closed connection is replaced even if its process is alive" do
      peer = GrpcPeer.start(@registry, %{heartbeat: fn _, _ -> %HeartbeatResponse{ok: true} end})
      call = fn -> Registry.heartbeat(%HeartbeatRequest{}, endpoint: peer.address) end
      assert {:ok, _} = call.()

      {:ok, channel} = ChannelManager.get_channel(ChannelManager, peer.address)
      {:ok, %{adapter_payload: %{conn_pid: pid}}} = GRPC.Client.Connection.pick_channel(channel)

      :sys.replace_state(pid, fn state ->
        {:ok, conn} = Mint.HTTP.close(state.conn)
        %{state | conn: conn}
      end)

      assert Process.alive?(pid)
      assert {:ok, _} = call.()
    end

    @tag :capture_log
    test "clients recover when the manager is killed" do
      name = Sw4rm.Transport.ChannelManager
      peer = GrpcPeer.start(@registry, %{heartbeat: fn _, _ -> %HeartbeatResponse{ok: true} end})
      manager = start_supervised!({name, name: nil})
      opts = [endpoint: peer.address, channel_manager: manager]
      assert {:ok, _} = Registry.heartbeat(%HeartbeatRequest{}, opts)
      Process.exit(manager, :kill)

      assert {:error, %RPCUnavailable{message: message}} =
               Registry.heartbeat(%HeartbeatRequest{}, opts)

      assert message =~ "channel manager"
      # The one that the application supervises is there without being started.
      assert {:ok, _} = Registry.heartbeat(%HeartbeatRequest{}, endpoint: peer.address)
      assert {:ok, pid} = name.start_link()
      assert pid == Process.whereis(name)
    end

    test "an address that does not answer does not delay the others" do
      silent = silent_address()
      peer = GrpcPeer.start(@registry, %{heartbeat: fn _, _ -> %HeartbeatResponse{ok: true} end})

      capture_log(fn ->
        task =
          Task.async(fn ->
            Registry.heartbeat(%HeartbeatRequest{}, endpoint: silent, timeout: 3_000)
          end)

        {ms, result} =
          elapsed(fn -> Registry.heartbeat(%HeartbeatRequest{}, endpoint: peer.address) end)

        assert {:ok, _} = result
        assert ms < 2_000
        assert {:error, _} = Task.await(task)
      end)
    end
  end

  describe "streams" do
    defp cancelled_stream(test) do
      fn _request, call ->
        send(test, {:handler, self()})
        Enum.each(Stream.iterate(0, &(&1 + 1)), &GrpcPeer.push(call, %ToolFrame{frame_no: &1}))
      end
    end

    test "end on the server when the reader stops early" do
      peer = GrpcPeer.start(@tool, %{call_stream: cancelled_stream(self())})
      assert {:ok, stream} = Tool.call_stream(%ToolCall{}, endpoint: peer.address)
      assert_receive {:handler, handler}, 5_000
      ref = Process.monitor(handler)
      assert [{:ok, %{frame_no: 0}}, {:ok, %{frame_no: 1}}] = Enum.take(stream, 2)
      assert_receive {:DOWN, ^ref, :process, _pid, :killed}, 5_000
    end

    test "end on the server when the process that opened them exits" do
      test = self()

      peer =
        GrpcPeer.start(@router, %{
          stream_incoming: fn _request, call ->
            send(test, {:handler, self()})
            GrpcPeer.confirm(call)
            Process.sleep(:infinity)
          end
        })

      consumer =
        spawn(fn ->
          {:ok, stream} = Router.stream_incoming(%StreamRequest{}, endpoint: peer.address)
          send(test, :open)
          Enum.to_list(stream)
        end)

      assert_receive {:handler, handler}, 5_000
      assert_receive :open, 5_000
      ref = Process.monitor(handler)
      Process.exit(consumer, :kill)
      assert_receive {:DOWN, ^ref, :process, _pid, :killed}, 5_000
    end

    test "have no deadline and open as soon as the server confirms" do
      test = self()

      peer =
        GrpcPeer.start(@router, %{
          stream_incoming: fn _request, call ->
            GrpcPeer.confirm(call)
            send(test, {:handler, self()})
            receive do: (:go -> GrpcPeer.push(call, %StreamItem{seq: 7}))
            :done
          end
        })

      {ms, {:ok, stream}} =
        elapsed(fn -> Router.stream_incoming(%StreamRequest{}, endpoint: peer.address) end)

      assert ms < 3_000
      assert_receive {:handler, handler}, 5_000
      Process.send_after(handler, :go, 700)
      assert [{:ok, %{seq: 7}}] = Enum.to_list(stream)
    end

    @tag :capture_log
    test "that are cut end with an error" do
      peer =
        GrpcPeer.start(@router, %{
          stream_incoming: fn _request, call ->
            GrpcPeer.push(call, %StreamItem{seq: 1})
            Process.sleep(:infinity)
          end
        })

      {:ok, stream} = Router.stream_incoming(%StreamRequest{}, endpoint: peer.address)

      items =
        Enum.map(stream, fn item ->
          if match?({:ok, _}, item), do: GrpcPeer.stop(peer)
          item
        end)

      assert [{:ok, %{seq: 1}}, {:error, %GRPC.RPCError{status: 14}}] = items
    end

    test "a message that is cut is an error even if the server reports success" do
      peer =
        GrpcPeer.start(@router, %{
          stream_incoming: fn _request, call ->
            send(call.connection, {{:push, <<0, 100::32, "abc">>}, call.id, self(), make_ref()})
            :done
          end
        })

      {:ok, stream} = Router.stream_incoming(%StreamRequest{}, endpoint: peer.address)
      assert [{:error, %{message: message}}] = Enum.to_list(stream)
      assert message =~ "cut"
    end

    test "a refused stream is an error at once" do
      peer = GrpcPeer.start(@router, %{stream_incoming: fn _, _ -> {:error, 8, "limit"} end})
      opened = Router.stream_incoming(%StreamRequest{}, endpoint: peer.address)

      case opened do
        {:error, error} -> assert %RPC{status_code: 8} = error
        {:ok, stream} -> assert [{:error, %GRPC.RPCError{status: 8}}] = Enum.to_list(stream)
      end
    end

    test "a slow reader stops the server instead of filling memory" do
      test = self()
      data = :binary.copy("x", 100_000)

      peer =
        GrpcPeer.start(@tool, %{
          call_stream: fn _request, call ->
            for n <- 1..200 do
              GrpcPeer.push(call, %ToolFrame{frame_no: n, data: data, final: n == 200})
              send(test, {:pushed, n})
            end

            :done
          end
        })

      {:ok, stream} = Tool.call_stream(%ToolCall{}, endpoint: peer.address)
      Process.sleep(500)
      refute_received {:pushed, 60}
      assert Enum.count(stream) == 200
    end

    test "a tool result without its last frame, or with a gap, is incomplete" do
      frames = fn numbers, final ->
        peer =
          GrpcPeer.start(@tool, %{
            call_stream: fn _request, call ->
              Enum.each(
                numbers,
                &GrpcPeer.push(call, %ToolFrame{frame_no: &1, final: &1 == final})
              )

              :done
            end
          })

        {:ok, stream} = Tool.call_stream(%ToolCall{}, endpoint: peer.address)
        Enum.to_list(stream)
      end

      assert [ok: _, ok: %{final: true}] = frames.([0, 1], 1)
      assert [ok: _, ok: _, error: %RPC{message: message}] = frames.([1, 2], 9)
      assert message =~ "no final frame"
      assert [ok: _, error: %RPC{message: message}] = frames.([1, 3], 3)
      assert message =~ "frame 3 came after frame 1"
      assert [ok: _, error: _] = frames.([1, 1, 2], 2)
    end
  end
end
