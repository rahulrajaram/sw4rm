defmodule Sw4rm.Secrets do
  @moduledoc """
  Secret management with pluggable backends.
  """

  @callback get_secret(backend :: term(), key :: String.t()) :: String.t() | nil
  @callback set_secret(backend :: term(), key :: String.t(), value :: String.t()) ::
              :ok | {:error, term()}
  @doc "Return whether the key was there, or an error if it could not be removed."
  @callback delete_secret(backend :: term(), key :: String.t()) :: boolean() | {:error, term()}
  @callback list_secrets(backend :: term()) :: [String.t()]
end

defmodule Sw4rm.Secrets.EnvBackend do
  @moduledoc "Read-only secret backend reading from environment variables with a configurable prefix."
  @behaviour Sw4rm.Secrets

  defstruct prefix: "SW4RM_SECRET_"

  @impl true
  def get_secret(%__MODULE__{prefix: prefix}, key) do
    System.get_env("#{prefix}#{String.upcase(key)}")
  end

  @impl true
  def set_secret(_, _, _), do: {:error, :read_only}

  @impl true
  def delete_secret(_, _), do: false

  @impl true
  def list_secrets(_), do: []
end

defmodule Sw4rm.Secrets.FileBackend do
  @moduledoc """
  File-based secret backend storing secrets in a JSON file. GenServer for thread safety.

  The file is plaintext, so only its owner may have access. The backend does not
  start if it cannot remove access for others, or if the file is damaged or
  another version wrote it. A change that cannot be saved returns
  `{:error, reason}` and is not kept in memory either.

  Use a file from one process at a time. A change starts from what is in the file
  now, but two changes in the same moment can lose one of them.
  """
  @behaviour Sw4rm.Secrets
  use GenServer

  defstruct [:file_path, :cache]

  # -- Client API --

  def start_link(opts \\ []) do
    name = Keyword.get(opts, :name)
    file_path = Keyword.get(opts, :file_path, Path.expand("~/.secrets.json"))
    GenServer.start_link(__MODULE__, file_path, name: name)
  end

  @impl Sw4rm.Secrets
  def get_secret(server, key), do: GenServer.call(server, {:get, key})

  # A change waits as long as the disk takes. The value travels in a function,
  # because the exit of a failed call shows the message.
  @impl Sw4rm.Secrets
  def set_secret(server, key, value) do
    if is_binary(key) and is_binary(value),
      do: GenServer.call(server, {:set, key, fn -> value end}, :infinity),
      else: {:error, :not_encodable}
  end

  @impl Sw4rm.Secrets
  def delete_secret(server, key), do: GenServer.call(server, {:delete, key}, :infinity)

  @impl Sw4rm.Secrets
  def list_secrets(server), do: GenServer.call(server, :list)

  # -- Callbacks --

  @impl true
  def init(file_path) do
    case load_from_file(file_path, %{}) do
      # In a function, because crash reports and stack traces show the state.
      {:ok, cache} -> {:ok, %{file_path: file_path, cache: fn -> cache end}}
      {:error, reason} -> {:stop, {:unusable_secrets_file, file_path, reason}}
    end
  end

  @impl true
  def handle_call({:get, key}, _from, s), do: {:reply, Map.get(s.cache.(), key), s}

  def handle_call({:set, key, value}, _from, s) do
    change(s, &Map.put(&1, key, value.()), :ok)
  end

  def handle_call({:delete, key}, _from, s) do
    with {:ok, current} <- load_from_file(s.file_path, s.cache.()) do
      if Map.has_key?(current, key),
        do: change(s, &Map.delete(&1, key), true),
        else: {:reply, false, %{s | cache: fn -> current end}}
    else
      {:error, _reason} = error -> {:reply, error, s}
    end
  end

  def handle_call(:list, _from, s), do: {:reply, Map.keys(s.cache.()), s}

  # -- Helpers --

  defp change(s, fun, reply) do
    with {:ok, current} <- load_from_file(s.file_path, s.cache.()),
         cache = fun.(current),
         :ok <- save_to_file(s.file_path, cache) do
      {:reply, reply, %{s | cache: fn -> cache end}}
    else
      {:error, _reason} = error -> {:reply, error, s}
    end
  end

  # A damaged file is an error: treating it as empty would erase it on the next
  # write.
  defp load_from_file(path, if_missing) do
    with :ok <- make_private(path),
         {:ok, content} <- File.read(path) do
      with {:ok, entries} when is_list(entries) <- Jason.decode(content),
           true <- Enum.all?(entries, &entry?/1) do
        {:ok, Map.new(entries, &{&1["key"], &1["value"]})}
      else
        _ -> {:error, :corrupted}
      end
    else
      {:error, :enoent} -> {:ok, if_missing}
      {:error, reason} -> {:error, reason}
    end
  end

  # Anything else in an entry would be lost with the next change.
  defp entry?(%{"key" => key, "value" => value} = entry),
    do: is_binary(key) and is_binary(value) and map_size(entry) == 2

  defp entry?(_other), do: false

  # A file that is already private is left alone, so it may be read-only.
  defp make_private(path) do
    with {:ok, stat} <- File.stat(path) do
      if Bitwise.band(stat.mode, 0o077) == 0, do: :ok, else: File.chmod(path, 0o600)
    end
  end

  defp save_to_file(path, cache) do
    entries = Enum.map(cache, fn {k, v} -> %{"key" => k, "value" => v} end)

    case Jason.encode(entries, pretty: true) do
      {:ok, json} -> Sw4rm.DurableFile.write(path, json, mode: 0o600)
      # The encoder's own error quotes the secret.
      {:error, _reason} -> {:error, :not_encodable}
    end
  end
end

defmodule Sw4rm.Secrets.Resolver do
  @moduledoc """
  Ordered backend chain that queries multiple secret backends.
  First backend to return a value wins.
  """

  defstruct backends: [], fallback: nil

  @doc "Create a resolver with the given backends."
  def new(backends, opts \\ []) do
    %__MODULE__{
      backends: backends,
      fallback: Keyword.get(opts, :fallback)
    }
  end

  @doc "Resolve a secret by querying backends in order."
  def resolve(%__MODULE__{backends: backends, fallback: fallback}, key) do
    Enum.find_value(backends, fallback, fn
      %Sw4rm.Secrets.EnvBackend{} = b ->
        Sw4rm.Secrets.EnvBackend.get_secret(b, key)

      pid when is_pid(pid) ->
        Sw4rm.Secrets.FileBackend.get_secret(pid, key)

      {mod, server} ->
        mod.get_secret(server, key)
    end)
  end
end
