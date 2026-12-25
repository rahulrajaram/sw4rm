defmodule Sw4rm.DurableFile do
  @moduledoc false

  # Replaces a file so that a crash leaves either the old or the new contents.

  @doc """
  Write `content` to a temporary sibling, sync it, rename it over `path` and
  sync the directory. A `:mode` option sets the permissions before any content
  is written.
  """
  def write(path, content, opts \\ []) do
    dir = Path.dirname(path)
    temp_path = Path.rootname(path) <> ".tmp"

    with :ok <- File.mkdir_p(dir),
         {:ok, io} <- File.open(temp_path, [:write, :binary]),
         :ok <- write_and_close(io, temp_path, content, opts[:mode]),
         :ok <- File.rename(temp_path, path),
         :ok <- sync_directory(dir) do
      :ok
    else
      {:error, _reason} = error ->
        _ = File.rm(temp_path)
        error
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

  defp write_and_close(io, temp_path, content, mode) do
    result =
      with :ok <- if(mode, do: File.chmod(temp_path, mode), else: :ok),
           :ok <- IO.binwrite(io, content) do
        :file.sync(io)
      end

    closed = File.close(io)
    if result == :ok, do: closed, else: result
  end
end
