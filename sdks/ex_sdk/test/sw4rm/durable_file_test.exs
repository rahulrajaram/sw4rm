defmodule Sw4rm.DurableFileTest do
  use ExUnit.Case, async: true

  alias Sw4rm.DurableFile

  setup :make_dir

  defp make_dir(_context) do
    dir =
      Path.join(
        System.tmp_dir!(),
        "sw4rm_durable_#{System.pid()}_#{System.unique_integer([:positive])}"
      )

    File.mkdir!(dir)
    on_exit(fn -> File.rm_rf!(dir) end)
    %{dir: dir}
  end

  test "a target named .tmp is replaced, not written in place", %{dir: dir} do
    path = Path.join(dir, "state.tmp")
    File.write!(path, "old")
    # A second name for the old contents, which writing in place would change.
    File.ln!(path, Path.join(dir, "old"))

    assert :ok = DurableFile.write(path, "new")
    assert File.read!(path) == "new"
    assert File.read!(Path.join(dir, "old")) == "old"
  end

  test "a failed replacement leaves nothing behind", %{dir: dir} do
    path = Path.join(dir, "state.json")
    File.mkdir!(path)

    for opts <- [[], [mode: 0o600], [mode: 0o644]] do
      assert {:error, _} = DurableFile.write(path, "new", opts)
      assert_raise ArgumentError, fn -> DurableFile.write(path, ["x", :bad], opts) end
      assert File.ls!(dir) == ["state.json"]
    end
  end

  test "private contents are only ever written where nobody else can go", %{dir: dir} do
    path = Path.join(dir, "state.json")
    content = String.duplicate("x", 1_000_000)
    File.write!(path, "old")
    File.chmod!(path, 0o600)

    # Without a mode, the one of the existing file is kept.
    for opts <- [[mode: 0o600], []] do
      writer =
        Task.async(fn ->
          Stream.repeatedly(fn -> :ok = DurableFile.write(path, content, opts) end)
          |> Enum.find(fn _ ->
            receive do
              :stop -> true
            after
              0 -> false
            end
          end)
        end)

      {dir_mode, file_mode} = watch(dir, System.monotonic_time(:millisecond) + 20_000)
      send(writer.pid, :stop)
      Task.await(writer, 30_000)

      assert {dir_mode, file_mode} == {0o700, 0o600}
      assert mode(path) == 0o600
      assert File.ls!(dir) == ["state.json"]
    end
  end

  # /dev/full takes no data, so this is what a full disk gives.
  @tag skip: not File.exists?("/dev/full")
  test "a full disk is an error" do
    {:ok, io} = File.open("/dev/full", [:write, :binary])
    assert DurableFile.write_content(io, "new") == {:error, :enospc}
  end

  test "concurrent writers never mix their contents", %{dir: dir} do
    path = Path.join(dir, "state.json")
    contents = for n <- 1..20, do: String.duplicate(<<?a + n>>, 100_000 + n)

    results =
      contents
      |> Task.async_stream(&DurableFile.write(path, &1), max_concurrency: 20, timeout: 60_000)
      |> Enum.to_list()

    assert Enum.all?(results, &(&1 == {:ok, :ok}))
    assert File.read!(path) in contents
    assert File.ls!(dir) == ["state.json"]
  end

  test "a new file gets the requested mode", %{dir: dir} do
    path = Path.join(dir, "state.json")
    assert :ok = DurableFile.write(path, "x", mode: 0o600)
    assert Bitwise.band(File.stat!(path).mode, 0o777) == 0o600
  end

  # The modes of a temporary directory and of the file in it, once the file has
  # contents. Any temporary file outside such a directory fails the test.
  defp watch(dir, deadline) do
    if System.monotonic_time(:millisecond) > deadline, do: flunk("never saw a write")

    seen =
      for name <- File.ls!(dir), name != "state.json" do
        temp = Path.join(dir, name)
        refute File.regular?(temp)

        with {:ok, [file]} <- File.ls(temp),
             {:ok, %{size: size} = file_stat} when size > 0 <- File.stat(Path.join(temp, file)),
             {:ok, dir_stat} <- File.stat(temp) do
          {Bitwise.band(dir_stat.mode, 0o777), Bitwise.band(file_stat.mode, 0o777)}
        else
          _ -> nil
        end
      end

    Enum.find(seen, & &1) || watch(dir, deadline)
  end

  defp mode(path), do: Bitwise.band(File.stat!(path).mode, 0o777)
end
