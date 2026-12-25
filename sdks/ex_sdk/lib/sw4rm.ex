defmodule Sw4rm do
  @moduledoc """
  Elixir SDK for the SW4RM multi-agent coordination protocol.

  SW4RM provides infrastructure for orchestrating autonomous coding agents
  across shared repositories. This SDK has clients for
  all its services, and local helpers for:

  - **Message routing** via gRPC with Three-ID envelope model
  - **Agent lifecycle** state machine (spec S8)
  - **Activity buffer** for tracking in-flight operations (spec S10)
  - **Worktree binding** state (spec S16); it runs no Git commands
  - **Multi-agent negotiation** with pluggable voting strategies (spec S17)
  - **Inter-swarm composition** with delegation and handoff (SW4-004)
  - **Spillover routing** via health-aware gateway selection (SW4-005)

  ## Quick Start

      alias Sw4rm.Clients.{Registry, Router}
      alias Sw4rm.Proto.Registry.{AgentDescriptor, RegisterAgentRequest}
      alias Sw4rm.Proto.Router.SendMessageRequest

      agent = %AgentDescriptor{agent_id: "agent-1", name: "CodeBot", capabilities: ["code_review"]}
      {:ok, %{accepted: true}} = Registry.register_agent(%RegisterAgentRequest{agent: agent})

      envelope =
        Sw4rm.Envelope.new(
          producer_id: "agent-1",
          message_type: :DATA,
          payload: Jason.encode!(%{to: "agent-2", task: "review PR #42"})
        )

      {:ok, response} =
        Router.send_message(%SendMessageRequest{msg: Sw4rm.Envelope.to_proto(envelope)})

      # false, with a reason, if no other agent is there
      response.accepted

  The README has two complete agents with heartbeats and a consumer loop.

  ## Architecture

  The SDK uses OTP patterns for concurrency:

  - `GenServer` for stateful components (StateMachine, ActivityBuffer, AckManager)
  - `Registry` for named client lookup
  - Behaviours for pluggable backends (Voting, Secrets, Persistence, Audit)
  - `{:ok, _} | {:error, _}` tuples for what can go wrong at run time
  """

  @external_resource Path.expand("../mix.exs", __DIR__)
  @version Mix.Project.config()[:version]

  @doc "Returns the SDK version string."
  @spec version() :: String.t()
  def version, do: @version
end
