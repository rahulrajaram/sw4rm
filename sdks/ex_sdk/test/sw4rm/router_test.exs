defmodule Sw4rm.RouterTest do
  use ExUnit.Case, async: true

  alias Sw4rm.Clients.Router, as: Client
  alias Sw4rm.Proto.Common.Envelope
  alias Sw4rm.Proto.Router.{DeliveryAckRequest, DeliveryAckResponse, StreamItem, StreamRequest}
  alias Sw4rm.Test.GrpcPeer

  setup do
    test = self()

    peer =
      GrpcPeer.start(Sw4rm.Proto.Router.RouterService.Service, %{
        stream_incoming: fn request, call ->
          for seq <- [41, 42] do
            message = %Envelope{message_id: "#{request.agent_id}-#{seq}"}
            GrpcPeer.push(call, %StreamItem{seq: seq, msg: message})
          end

          if request.agent_id == "broken", do: {:error, 14, "gone"}, else: :done
        end,
        ack_delivery: fn request, _call ->
          send(test, {:ack, request})
          %DeliveryAckResponse{recorded: true}
        end
      })

    %{opts: [endpoint: peer.address]}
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

  test "a stream that fails part way ends with an error", %{opts: opts} do
    {:ok, stream} = Client.stream_incoming(%StreamRequest{agent_id: "broken"}, opts)
    assert [{:ok, _}, {:ok, _}, {:error, %GRPC.RPCError{message: "gone"}}] = Enum.to_list(stream)
  end
end
