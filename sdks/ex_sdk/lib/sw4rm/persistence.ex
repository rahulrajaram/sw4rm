defmodule Sw4rm.Persistence do
  @moduledoc """
  Persistence behaviour with pluggable backends.
  """

  @callback save_records(backend :: term(), records :: list(), opts :: keyword()) ::
              {:ok, non_neg_integer()} | {:error, term()}
  @callback load_records(backend :: term(), opts :: keyword()) :: {:ok, list()} | {:error, term()}
  @callback clear_records(backend :: term(), opts :: keyword()) ::
              {:ok, non_neg_integer()} | {:error, term()}
end

defmodule Sw4rm.Persistence.InMemory do
  @moduledoc "In-memory persistence backend (for testing). Uses Agent for state."
  @behaviour Sw4rm.Persistence
  use Agent

  def start_link(opts \\ []) do
    name = Keyword.get(opts, :name)
    Agent.start_link(fn -> %{} end, name: name)
  end

  @impl true
  def save_records(agent, records, opts \\ []) do
    ns = Keyword.get(opts, :namespace, "default")
    Agent.update(agent, &Map.put(&1, ns, records))
    {:ok, length(records)}
  end

  @impl true
  def load_records(agent, opts \\ []) do
    ns = Keyword.get(opts, :namespace, "default")
    {:ok, Agent.get(agent, &Map.get(&1, ns, []))}
  end

  @impl true
  def clear_records(agent, opts \\ []) do
    ns = Keyword.get(opts, :namespace, "default")

    count =
      Agent.get_and_update(agent, fn storage ->
        records = Map.get(storage, ns, [])
        {length(records), Map.delete(storage, ns)}
      end)

    {:ok, count}
  end

  def list_namespaces(agent) do
    Agent.get(agent, &Map.keys/1)
  end
end

defmodule Sw4rm.Persistence.JsonFile do
  @moduledoc """
  JSON file-based persistence backend. GenServer for thread safety.

  Each namespace is the file `<namespace>.json` in `:base_directory` (default
  `~/.sw4rm/`), which holds one JSON list as plain text. A new file is private to
  its owner; an existing one keeps its permissions.

  A save replaces the whole list. The old file stays if the save fails. Use a
  directory from one process at a time: the last of two writers wins.

  A file that is damaged, or that another version wrote, is an error for
  `load_records/2` and for `save_records/3`, and stays as it is. The log names the
  file. Repair or move it, or call `clear_records/2`, which deletes it.

  Records come back as JSON has them, so atoms and map keys become strings.
  """
  @behaviour Sw4rm.Persistence
  use GenServer

  require Logger

  def start_link(opts \\ []) do
    name = Keyword.get(opts, :name)
    base_dir = Keyword.get(opts, :base_directory, Path.expand("~/.sw4rm/"))
    GenServer.start_link(__MODULE__, base_dir, name: name)
  end

  # The calls wait as long as the disk takes: the outcome of a save that is still
  # running cannot be known.

  @impl Sw4rm.Persistence
  def save_records(server, records, opts \\ []) when is_list(records) do
    with {:ok, file} <- file_name(opts),
         {:ok, json} <- Jason.encode(records, pretty: true),
         :ok <- GenServer.call(server, {:save, file, json}, :infinity) do
      {:ok, length(records)}
    end
  end

  @impl Sw4rm.Persistence
  def load_records(server, opts \\ []) do
    with {:ok, file} <- file_name(opts), do: GenServer.call(server, {:load, file}, :infinity)
  end

  @impl Sw4rm.Persistence
  def clear_records(server, opts \\ []) do
    with {:ok, file} <- file_name(opts), do: GenServer.call(server, {:clear, file}, :infinity)
  end

  def list_namespaces(server), do: GenServer.call(server, :list_namespaces, :infinity)

  # -- Callbacks --

  @impl true
  def init(base_dir) do
    case File.mkdir_p(base_dir) do
      :ok ->
        {:ok, %{base_dir: base_dir}}

      {:error, reason} ->
        {:stop, %File.Error{reason: reason, action: "make directory", path: base_dir}}
    end
  end

  @impl true
  def handle_call({:save, file, json}, _from, s) do
    path = Path.join(s.base_dir, file)

    result =
      with {:ok, _records} <- read(path), do: Sw4rm.DurableFile.write(path, json)

    {:reply, logged(result, "save", path), s}
  end

  def handle_call({:load, file}, _from, s) do
    path = Path.join(s.base_dir, file)
    {:reply, logged(read(path), "load", path), s}
  end

  def handle_call({:clear, file}, _from, s) do
    path = Path.join(s.base_dir, file)

    count =
      case read(path) do
        {:ok, records} -> length(records)
        {:error, _reason} -> 0
      end

    result =
      case File.rm(path) do
        :ok -> Sw4rm.DurableFile.sync_directory(Path.dirname(path))
        {:error, :enoent} -> :ok
        {:error, reason} -> {:error, reason}
      end

    reply = if result == :ok, do: {:ok, count}, else: logged(result, "delete", path)
    {:reply, reply, s}
  end

  def handle_call(:list_namespaces, _from, s) do
    {:reply, namespaces(s.base_dir, ""), s}
  end

  # -- Helpers --

  # A namespace such as "a/b" is a file in a directory.
  defp namespaces(dir, prefix) do
    files =
      case File.ls(dir) do
        {:ok, files} -> files
        {:error, _reason} -> []
      end

    Enum.flat_map(files, fn file ->
      path = Path.join(dir, file)

      cond do
        match?({:ok, %{type: :directory}}, File.lstat(path)) ->
          namespaces(path, prefix <> file <> "/")

        String.ends_with?(file, ".json") ->
          [prefix <> Path.rootname(file, ".json")]

        true ->
          []
      end
    end)
  end

  defp read(path) do
    with {:ok, content} <- File.read(path),
         {:ok, records} when not is_list(records) <- Jason.decode(content) do
      {:error, :corrupted}
    else
      {:error, :enoent} -> {:ok, []}
      result -> result
    end
  end

  defp logged({:error, reason} = error, action, path) do
    text =
      if reason == :corrupted or is_struct(reason, Jason.DecodeError),
        do: "the file is damaged or another version wrote it",
        else: :file.format_error(reason)

    Logger.error("cannot #{action} #{path}: #{text}")
    error
  end

  defp logged(result, _action, _path), do: result

  # Every part has to be a name of its own, so that the file is inside the
  # directory and no two namespaces share it.
  defp file_name(opts) do
    namespace = Keyword.get(opts, :namespace, "default")

    if is_binary(namespace) and not String.contains?(namespace, <<0>>) and
         Enum.all?(String.split(namespace, "/"), &(&1 not in ["", ".", ".."])) do
      {:ok, namespace <> ".json"}
    else
      {:error,
       Sw4rm.Error.Validation.exception(
         message: "a namespace cannot leave the base directory, got: #{inspect(namespace)}",
         field: "namespace"
       )}
    end
  end
end
