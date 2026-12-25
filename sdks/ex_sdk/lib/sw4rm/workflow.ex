defmodule Sw4rm.Workflow do
  @moduledoc """
  Local DAG-based workflow orchestration.

  Manages multi-step, multi-agent execution graphs with dependencies,
  parallel execution, and status tracking.

  This engine is local and keeps everything in memory. It does not run anything:
  take the nodes of `ready_nodes/2`, run them, and report each with
  `update_node/5`. A node is ready when all its dependencies are `:completed`.
  Dependents of a failed or skipped node are never ready. `:trigger` is only
  stored; every node waits for its dependencies, whatever its trigger is.
  `Sw4rm.Clients.Workflow` calls the WorkflowService.
  """
  use GenServer

  require Logger

  defmodule Node do
    @moduledoc "A single node in a workflow DAG."
    @type t :: %__MODULE__{}
    defstruct [
      :node_id,
      :agent_id,
      :task_type,
      :params,
      trigger: :automatic,
      status: :pending,
      result: nil
    ]
  end

  defmodule Edge do
    @moduledoc "A dependency edge between two nodes."
    @type t :: %__MODULE__{}
    defstruct [:from_node, :to_node, :condition]
  end

  # -- Client API --

  @doc "Start the workflow engine."
  def start_link(opts \\ []) do
    name = Keyword.get(opts, :name)
    GenServer.start_link(__MODULE__, opts, name: name)
  end

  @doc """
  Submit a workflow DAG.

  Returns `{:error, :cycle_detected}`, `{:error, :no_root_node}` for a graph without
  nodes, `{:error, :node_not_found}` for an edge to a missing node, or
  `{:error, :already_exists}` for two nodes with one ID or a workflow ID that is in
  use. The log names the nodes or the workflow.
  """
  def submit(server, workflow_def), do: GenServer.call(server, {:submit, workflow_def})

  @doc "Get workflow status."
  def status(server, workflow_id), do: GenServer.call(server, {:status, workflow_id})

  @doc """
  Update a node's status.

  A node whose dependencies are not all `:completed` cannot become `:running` or
  `:completed`; that returns `{:error, %Sw4rm.Error.StateTransition{}}`.
  """
  def update_node(server, workflow_id, node_id, status, result \\ nil) do
    GenServer.call(server, {:update_node, workflow_id, node_id, status, result})
  end

  @doc "Get nodes ready for execution (all dependencies met)."
  def ready_nodes(server, workflow_id), do: GenServer.call(server, {:ready_nodes, workflow_id})

  @doc "Cancel a workflow."
  def cancel(server, workflow_id), do: GenServer.call(server, {:cancel, workflow_id})

  @doc "List all workflows."
  def list(server), do: GenServer.call(server, :list)

  # -- Callbacks --

  @impl true
  def init(_opts), do: {:ok, %{workflows: %{}}}

  @impl true
  def handle_call({:submit, def_}, _from, s) do
    wf_id = Map.get(def_, :workflow_id, Sw4rm.Envelope.generate_uuid())

    node_list = def_ |> Map.get(:nodes, []) |> Enum.map(&struct(Node, &1))
    nodes = Map.new(node_list, &{&1.node_id, &1})

    edges =
      def_
      |> Map.get(:edges, [])
      |> Enum.map(&struct(Edge, &1))

    valid =
      if is_map_key(s.workflows, wf_id),
        do: refuse(:already_exists, "workflow ID in use", [wf_id]),
        else: validate(node_list, nodes, edges)

    case valid do
      :ok ->
        workflow = %{
          workflow_id: wf_id,
          name: Map.get(def_, :name),
          nodes: nodes,
          edges: edges,
          status: :running,
          created_at: System.system_time(:second),
          metadata: Map.get(def_, :metadata, %{})
        }

        {:reply, {:ok, wf_id}, %{s | workflows: Map.put(s.workflows, wf_id, workflow)}}

      {:error, _} = err ->
        {:reply, err, s}
    end
  end

  def handle_call({:status, wf_id}, _from, s) do
    case Map.get(s.workflows, wf_id) do
      nil -> {:reply, {:error, :not_found}, s}
      wf -> {:reply, {:ok, workflow_summary(wf)}, s}
    end
  end

  def handle_call({:update_node, wf_id, node_id, status, result}, _from, s) do
    case Map.get(s.workflows, wf_id) do
      nil ->
        {:reply, {:error, :not_found}, s}

      wf ->
        case Map.get(wf.nodes, node_id) do
          nil ->
            {:reply, {:error, :node_not_found}, s}

          node ->
            waiting = if status in [:running, :completed], do: waiting_for(wf, node_id), else: []

            if waiting == [] do
              nodes = Map.put(wf.nodes, node_id, %{node | status: status, result: result})
              # A cancelled workflow stays cancelled.
              wf_status =
                if wf.status == :cancelled, do: :cancelled, else: compute_workflow_status(nodes)

              wf = %{wf | nodes: nodes, status: wf_status}
              {:reply, :ok, %{s | workflows: Map.put(s.workflows, wf_id, wf)}}
            else
              {:reply, {:error, not_ready(node, status, waiting)}, s}
            end
        end
    end
  end

  def handle_call({:ready_nodes, wf_id}, _from, s) do
    case Map.get(s.workflows, wf_id) do
      nil ->
        {:reply, {:error, :not_found}, s}

      wf ->
        blocked =
          for edge <- wf.edges,
              wf.nodes[edge.from_node].status != :completed,
              into: MapSet.new() do
            edge.to_node
          end

        ready =
          for {id, node} <- wf.nodes, node.status == :pending, id not in blocked, do: node

        {:reply, {:ok, ready}, s}
    end
  end

  def handle_call({:cancel, wf_id}, _from, s) do
    case Map.get(s.workflows, wf_id) do
      nil ->
        {:reply, {:error, :not_found}, s}

      wf ->
        {:reply, :ok, %{s | workflows: Map.put(s.workflows, wf_id, %{wf | status: :cancelled})}}
    end
  end

  def handle_call(:list, _from, s) do
    summaries = Enum.map(s.workflows, fn {_id, wf} -> workflow_summary(wf) end)
    {:reply, summaries, s}
  end

  # -- Helpers --

  defp waiting_for(wf, node_id) do
    for edge <- wf.edges,
        edge.to_node == node_id,
        wf.nodes[edge.from_node].status != :completed,
        do: edge.from_node
  end

  defp not_ready(node, status, waiting) do
    Sw4rm.Error.StateTransition.exception(
      message: "node #{inspect(node.node_id)} still waits for #{inspect(waiting)}",
      from_state: node.status,
      to_state: status
    )
  end

  defp compute_workflow_status(nodes) do
    statuses = nodes |> Map.values() |> Enum.map(& &1.status)

    cond do
      Enum.any?(statuses, &(&1 == :failed)) -> :failed
      Enum.all?(statuses, &(&1 == :completed)) -> :completed
      true -> :running
    end
  end

  defp workflow_summary(wf) do
    nodes = Map.values(wf.nodes)

    %{
      workflow_id: wf.workflow_id,
      name: wf.name,
      status: wf.status,
      total_nodes: length(nodes),
      completed: Enum.count(nodes, &(&1.status == :completed)),
      pending: Enum.count(nodes, &(&1.status == :pending)),
      failed: Enum.count(nodes, &(&1.status == :failed)),
      running: Enum.count(nodes, &(&1.status == :running))
    }
  end

  defp validate(node_list, nodes, edges) do
    ids = Enum.map(node_list, & &1.node_id)
    repeated = Enum.uniq(ids -- Map.keys(nodes))

    missing =
      for edge <- edges, id <- [edge.from_node, edge.to_node], not is_map_key(nodes, id), do: id

    cond do
      repeated != [] -> refuse(:already_exists, "node IDs used twice", repeated)
      missing != [] -> refuse(:node_not_found, "edges to missing nodes", Enum.uniq(missing))
      ids == [] -> refuse(:no_root_node, "a workflow needs at least one node", ids)
      true -> validate_dag(ids, edges)
    end
  end

  defp refuse(error, text, ids) do
    Logger.warning("workflow refused: #{text}: #{inspect(ids)}")
    {:error, error}
  end

  # Kahn's algorithm: what is left when no node without incoming edges remains
  # is in a cycle or behind one.
  defp validate_dag(ids, edges) do
    targets = Enum.group_by(edges, & &1.from_node, & &1.to_node)
    incoming = Enum.frequencies_by(edges, & &1.to_node)
    roots = Enum.reject(ids, &is_map_key(incoming, &1))

    case remove_nodes(roots, targets, incoming) do
      left when left == %{} -> :ok
      left -> refuse(:cycle_detected, "nodes in or behind a cycle", Map.keys(left))
    end
  end

  defp remove_nodes([], _targets, incoming), do: incoming

  defp remove_nodes([id | rest], targets, incoming) do
    {free, incoming} =
      Enum.reduce(Map.get(targets, id, []), {rest, incoming}, fn target, {free, incoming} ->
        case incoming[target] do
          1 -> {[target | free], Map.delete(incoming, target)}
          n -> {free, Map.put(incoming, target, n - 1)}
        end
      end)

    remove_nodes(free, targets, incoming)
  end
end
