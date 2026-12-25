defmodule Sw4rm.DurableFile do
  @moduledoc false

  # Replaces a file so that a crash leaves either the old or the new contents.

  @doc """
  Write `content` to a temporary sibling, sync it, rename it over `path` and
  sync the directory.

  A `:mode` option sets the permissions. Without it the file keeps the ones it
  had, and a new file is private to its owner. They are set before any content is
  written, and failing to is an error.
  """
  def write(path, content, opts \\ []) do
    content = IO.iodata_to_binary(content)
    dir = Path.dirname(path)
    # Longer than the target's name, so never equal to it.
    suffix = Base.encode16(:crypto.strong_rand_bytes(8), case: :lower)
    temp_path = Path.join(dir, ".#{Path.basename(path)}.#{suffix}.tmp")

    with :ok <- File.mkdir_p(dir),
         {:ok, mode} <- target_mode(path, opts[:mode]),
         :ok <- replace(temp_path, path, content, mode) do
      sync_directory(dir)
    end
  end

  def sync_directory(dir) do
    # :directory is required by the Erlang file driver; ordinary :read
    # rejects directory descriptors with :eisdir.
    case :file.open(String.to_charlist(dir), [:read, :directory]) do
      {:ok, fd} ->
        result = :file.sync(fd)
        _ = :file.close(fd)
        result

      {:error, reason} ->
        {:error, reason}
    end
  end

  defp target_mode(path, nil) do
    case File.stat(path) do
      {:ok, stat} -> {:ok, Bitwise.band(stat.mode, 0o7777)}
      {:error, :enoent} -> {:ok, 0o600}
      {:error, _reason} = error -> error
    end
  end

  defp target_mode(_path, mode), do: {:ok, mode}

  # A new file has the default permissions until they are changed, and whoever
  # opens it before then can read what is written later. A private file is
  # therefore created in a directory that nobody else can enter.
  defp replace(temp_path, path, content, mode)
       when Bitwise.band(mode, 0o077) == 0 do
    with :ok <- File.mkdir(temp_path) do
      try do
        with :ok <- set_mode(temp_path, 0o700) do
          write_and_rename(Path.join(temp_path, "content"), path, content, mode)
        end
      after
        File.rm_rf(temp_path)
      end
    end
  end

  defp replace(temp_path, path, content, mode),
    do: write_and_rename(temp_path, path, content, mode)

  defp write_and_rename(temp_path, path, content, mode) do
    with {:ok, io} <- File.open(temp_path, [:write, :exclusive, :binary]) do
      try do
        with :ok <- write_and_close(io, temp_path, content, mode),
             do: File.rename(temp_path, path)
      after
        # Already gone if it was renamed.
        File.rm(temp_path)
      end
    end
  end

  defp write_and_close(io, temp_path, content, mode) do
    result =
      with :ok <- set_mode(temp_path, mode),
           :ok <- write_content(io, content) do
        :file.sync(io)
      end

    closed = File.close(io)
    if result == :ok, do: closed, else: result
  end

  # Unlike IO.binwrite/2, which raises when the disk is full.
  @doc false
  def write_content(io, content), do: :file.write(io, content)

  # Some filesystems accept a mode and ignore it.
  defp set_mode(path, mode) do
    with :ok <- File.chmod(path, mode),
         {:ok, stat} <- File.stat(path) do
      if Bitwise.band(Bitwise.bxor(stat.mode, mode), 0o777) == 0,
        do: :ok,
        else: {:error, :mode_not_applied}
    end
  end
end
