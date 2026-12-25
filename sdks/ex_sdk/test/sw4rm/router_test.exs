defmodule Sw4rm.RouterTest do
  use ExUnit.Case, async: false

  alias Sw4rm.Clients.Router, as: Client
  alias Sw4rm.Proto.Common.Envelope
  alias Sw4rm.Proto.Router.{DeliveryAckRequest, DeliveryAckResponse, StreamItem, StreamRequest}

  defmodule Server do
    use GRPC.Server, service: Sw4rm.Proto.Router.RouterService.Service

    def stream_incoming(%{agent_id: "broken"}, stream) do
      GRPC.Server.send_reply(stream, %StreamItem{seq: 1})
      raise GRPC.RPCError, status: :unavailable, message: "gone"
    end

    def stream_incoming(request, stream) do
      for seq <- [41, 42] do
        message = %Envelope{message_id: "#{request.agent_id}-#{seq}"}
        GRPC.Server.send_reply(stream, %StreamItem{seq: seq, msg: message})
      end
    end

    def ack_delivery(request, _stream) do
      send(:persistent_term.get(__MODULE__), {:ack, request})
      %DeliveryAckResponse{recorded: true}
    end
  end

  setup_all do
    {:ok, _} = Application.ensure_all_started(:gun)
    {:ok, _} = Application.ensure_all_started(:cowboy)
    :ok
  end

  setup do
    :persistent_term.put(Server, self())
    on_exit(fn -> :persistent_term.erase(Server) end)

    {:ok, _pid, port} = GRPC.Server.start(Server, 0, adapter_opts: [ip: {127, 0, 0, 1}])
    on_exit(fn -> GRPC.Server.stop(Server) end)

    manager = start_supervised!({Sw4rm.Transport.ChannelManager, name: nil})
    %{opts: [endpoint: "http://127.0.0.1:#{port}", channel_manager: manager]}
  end

  test "an application may list the gRPC supervisor that the SDK started" do
    pid = Process.whereis(GRPC.Client.Supervisor)
    assert is_pid(pid)
    assert {:ok, ^pid} = GRPC.Client.Supervisor.start_link([])
  end

  test "a stream yields each message with its delivery sequence", %{opts: opts} do
    {:ok, stream} = Client.stream_incoming(%StreamRequest{agent_id: "worker-1"}, opts)

    assert [{:ok, %StreamItem{seq: 41} = first}, {:ok, %StreamItem{seq: 42}}] =
             Enum.to_list(stream)

    assert first.msg.message_id == "worker-1-41"
  end

  test "acknowledging a delivery reports it as delivered", %{opts: opts} do
    assert {:ok, %{recorded: true}} =
             Client.ack_delivery("worker-1", 42, [message_id: "message-1"] ++ opts)

    assert_receive {:ack, request}

    assert %DeliveryAckRequest{
             agent_id: "worker-1",
             seq: 42,
             message_id: "message-1",
             outcome: :DELIVERY_ACK_OUTCOME_DELIVERED
           } = request
  end

  test "a permanent failure is reported as one", %{opts: opts} do
    assert {:ok, _} = Client.ack_delivery("worker-1", 42, [permanent_failure: true] ++ opts)
    assert_receive {:ack, %{seq: 42, outcome: :DELIVERY_ACK_OUTCOME_PERMANENT_FAILURE}}
  end

  @tag :capture_log
  test "a stream that fails part way ends with an error", %{opts: opts} do
    {:ok, stream} = Client.stream_incoming(%StreamRequest{agent_id: "broken"}, opts)
    assert [{:ok, %{seq: 1}}, {:error, %GRPC.RPCError{message: "gone"}}] = Enum.to_list(stream)
  end
end
