defmodule Sw4rm.ReadmeTest do
  # Runs the samples of the README. Sets the variables that they read.
  use ExUnit.Case, async: false

  import ExUnit.CaptureIO

  alias Sw4rm.Proto.Registry, as: RegistryProto
  alias Sw4rm.Proto.Router, as: RouterProto
  alias Sw4rm.Test.GrpcPeer

  @readme Path.expand("../../README.md", __DIR__)
  @external_resource @readme

  @samples Regex.scan(~r/^```elixir\n(.*?)^```$/ms, File.read!(@readme), capture: :all_but_first)
           |> List.flatten()
           |> Enum.reject(&(&1 =~ "def deps do"))

  @agents Enum.find(@samples, &(&1 =~ "defmodule Worker"))

  # Offers each message to every connected agent but its producer, as the
  # reference router does.
  defp router do
    {:ok, agents} = Agent.start_link(fn -> %{} end)

    GrpcPeer.start(RouterProto.RouterService.Service, %{
      stream_incoming: fn %{agent_id: id}, call ->
        :ok = GrpcPeer.confirm(call)
        stream = self()
        Agent.update(agents, &Map.put(&1, id, stream))
        forward(call, 1)
      end,
      send_message: fn %{msg: msg}, _call ->
        targets = agents |> Agent.get(& &1) |> Map.delete(msg.producer_id) |> Map.values()
        Enum.each(targets, &send(&1, {:deliver, msg}))
        reason = if targets == [], do: "NO_ROUTE", else: ""
        %RouterProto.SendMessageResponse{accepted: targets != [], reason: reason}
      end,
      ack_delivery: fn _request, _call -> %RouterProto.DeliveryAckResponse{recorded: true} end
    })
  end

  defp forward(call, seq) do
    receive do
      {:deliver, msg} -> GrpcPeer.push(call, %RouterProto.StreamItem{msg: msg, seq: seq})
    end

    forward(call, seq + 1)
  end

  test "the two agents talk to each other" do
    test = self()

    registry =
      GrpcPeer.start(RegistryProto.RegistryService.Service, %{
        heartbeat: fn _request, _call -> %RegistryProto.HeartbeatResponse{ok: false} end,
        register_agent: fn request, _call ->
          send(test, {:registered, request.agent.agent_id})
          %RegistryProto.RegisterAgentResponse{accepted: true}
        end
      })

    old = Map.take(System.get_env(), ["SW4RM_ROUTER_ADDR", "SW4RM_REGISTRY_ADDR"])
    System.put_env("SW4RM_ROUTER_ADDR", router().address)
    System.put_env("SW4RM_REGISTRY_ADDR", registry.address)

    on_exit(fn ->
      System.delete_env("SW4RM_ROUTER_ADDR")
      System.delete_env("SW4RM_REGISTRY_ADDR")
      System.put_env(old)
    end)

    assert capture_io(fn -> Code.eval_string(@agents) end) =~ "The review: I read: Hello, 世界 👋"
    assert_receive {:registered, "writer"}, 5_000
    assert_receive {:registered, "reviewer"}, 5_000
  end

  for {sample, n} <- Enum.with_index(@samples -- [@agents], 1) do
    test "sample #{n} runs" do
      capture_io(fn -> Code.eval_string(unquote(sample)) end)
    end
  end
end
