defmodule Sw4rm.SecretsTest do
  use ExUnit.Case, async: true

  alias Sw4rm.Secrets.{EnvBackend, FileBackend, Resolver}

  describe "EnvBackend" do
    test "reads from environment with prefix" do
      System.put_env("SW4RM_SECRET_API_KEY", "secret123")
      backend = %EnvBackend{}
      assert EnvBackend.get_secret(backend, "api_key") == "secret123"
      System.delete_env("SW4RM_SECRET_API_KEY")
    end

    test "returns nil for missing" do
      backend = %EnvBackend{}
      assert EnvBackend.get_secret(backend, "nonexistent_key_xyz") == nil
    end

    test "set_secret returns read_only error" do
      backend = %EnvBackend{}
      assert EnvBackend.set_secret(backend, "k", "v") == {:error, :read_only}
    end

    test "delete_secret returns false" do
      assert EnvBackend.delete_secret(%EnvBackend{}, "k") == false
    end

    test "list_secrets returns empty" do
      assert EnvBackend.list_secrets(%EnvBackend{}) == []
    end
  end

  describe "FileBackend" do
    setup do
      tmp = Path.join(System.tmp_dir!(), "sw4rm_test_secrets_#{:rand.uniform(1_000_000)}.json")
      on_exit(fn -> File.rm(tmp) end)
      {:ok, fb} = FileBackend.start_link(file_path: tmp)
      dir = tmp <> ".d"
      File.mkdir!(dir)
      on_exit(fn -> File.rm_rf!(dir) end)
      %{fb: fb, path: tmp, dir: dir}
    end

    test "set and get", %{fb: fb} do
      assert :ok = FileBackend.set_secret(fb, "key1", "val1")
      assert FileBackend.get_secret(fb, "key1") == "val1"
    end

    test "get returns nil for missing", %{fb: fb} do
      assert FileBackend.get_secret(fb, "nope") == nil
    end

    test "delete existing key", %{fb: fb} do
      FileBackend.set_secret(fb, "key1", "val1")
      assert FileBackend.delete_secret(fb, "key1") == true
      assert FileBackend.get_secret(fb, "key1") == nil
    end

    test "delete missing key returns false", %{fb: fb} do
      assert FileBackend.delete_secret(fb, "nope") == false
    end

    test "list_secrets returns keys", %{fb: fb} do
      FileBackend.set_secret(fb, "a", "1")
      FileBackend.set_secret(fb, "b", "2")
      keys = FileBackend.list_secrets(fb)
      assert Enum.sort(keys) == ["a", "b"]
    end

    test "persists to file", %{fb: fb, path: path} do
      FileBackend.set_secret(fb, "persist", "yes")
      assert File.exists?(path)
    end

    test "secret files are written 0600", %{fb: fb, path: path} do
      FileBackend.set_secret(fb, "k", "v")
      assert File.exists?(path)
      assert Bitwise.band(File.stat!(path).mode, 0o777) == 0o600
    end

    test "a damaged secret file is refused and left alone", %{path: path} do
      Process.flag(:trap_exit, true)
      File.write!(path, ~s([{"key":"k","val))

      assert {:error, {:unusable_secrets_file, ^path, :corrupted}} =
               FileBackend.start_link(file_path: path)

      assert File.read!(path) == ~s([{"key":"k","val)
    end

    test "entries of another form are refused without showing them", %{path: path} do
      Process.flag(:trap_exit, true)

      for content <- [
            ~s(["hunter2"]),
            ~s({"version": 2}),
            ~s([{"key":"k","value":1}]),
            ~s([{"key":"k","value":"hunter2","scope":"x"}])
          ] do
        File.write!(path, content)

        assert {:error, {:unusable_secrets_file, ^path, :corrupted}} =
                 FileBackend.start_link(file_path: path)

        assert File.read!(path) == content
      end
    end

    test "a crash report and a failed call show no secret", %{fb: fb, path: path} do
      Process.flag(:trap_exit, true)
      :ok = FileBackend.set_secret(fb, "k", "hunter2")
      refute inspect(:sys.get_status(fb), limit: :infinity) =~ "hunter2"

      log =
        ExUnit.CaptureLog.capture_log(fn ->
          :sys.replace_state(fb, &Map.put(&1, :file_path, :not_a_path))

          # The call that stops the server, and one after it.
          for _ <- 1..2 do
            reason = catch_exit(FileBackend.set_secret(fb, "k", "hunter3"))
            refute inspect(reason, limit: :infinity) =~ "hunter"
          end

          # The stack trace of this crash has the whole state.
          {:ok, fb} = FileBackend.start_link(file_path: path)
          refute inspect(catch_exit(GenServer.call(fb, :unknown)), limit: :infinity) =~ "hunter"
          Process.sleep(100)
        end)

      assert log =~ "terminating"
      refute log =~ "hunter"
    end

    test "a second backend does not undo the changes of the first", %{fb: fb, path: path} do
      {:ok, other} = FileBackend.start_link(file_path: path)
      :ok = FileBackend.set_secret(fb, "one", "1")
      :ok = FileBackend.set_secret(other, "two", "2")
      {:ok, third} = FileBackend.start_link(file_path: path)
      assert Enum.sort(FileBackend.list_secrets(third)) == ["one", "two"]

      # The first backend loaded the file before "two" was in it.
      assert FileBackend.delete_secret(fb, "two") == true
      assert FileBackend.delete_secret(other, "two") == false
      assert FileBackend.get_secret(other, "two") == nil
      {:ok, fourth} = FileBackend.start_link(file_path: path)
      assert FileBackend.list_secrets(fourth) == ["one"]
    end

    test "text comes back as it was", %{fb: fb, path: path} do
      text = "😀 e\u0301 é line\nnext"
      :ok = FileBackend.set_secret(fb, text, text)
      {:ok, other} = FileBackend.start_link(file_path: path)
      assert FileBackend.get_secret(other, text) == text
    end

    test "replacing the file leaves no temporary copy", %{dir: dir} do
      {:ok, fb} = FileBackend.start_link(file_path: Path.join(dir, "secrets.json"))
      FileBackend.set_secret(fb, "k", "v")
      assert File.ls!(dir) == ["secrets.json"]
    end

    # Nobody, not even root, can change the mode of this file.
    @tag skip: not File.exists?("/proc/self/status")
    test "a file that cannot be made private is refused" do
      Process.flag(:trap_exit, true)

      assert {:error, {:unusable_secrets_file, _, :eperm}} =
               FileBackend.start_link(file_path: "/proc/self/status")
    end

    test "an owner-only file keeps its mode on load", %{path: path} do
      File.write!(path, ~s([{"key":"k","value":"v"}]))
      File.chmod!(path, 0o400)
      {:ok, fb} = FileBackend.start_link(file_path: path)
      assert FileBackend.get_secret(fb, "k") == "v"
      assert Bitwise.band(File.stat!(path).mode, 0o777) == 0o400
    end

    test "a change that cannot be saved is an error and is not kept", %{dir: parent} do
      dir = Path.join(parent, "secrets")
      {:ok, fb} = FileBackend.start_link(file_path: Path.join(dir, "s.json"))
      :ok = FileBackend.set_secret(fb, "kept", "v")

      # A file where the directory was makes every write fail.
      File.rm_rf!(dir)
      File.write!(dir, "")

      assert {:error, _} = FileBackend.set_secret(fb, "new", "v")
      assert {:error, _} = FileBackend.delete_secret(fb, "kept")
      assert FileBackend.list_secrets(fb) == ["kept"]
    end

    test "a value that JSON cannot hold is an error that does not quote it", %{fb: fb} do
      assert FileBackend.set_secret(fb, "k", <<255>>) == {:error, :not_encodable}
      assert FileBackend.list_secrets(fb) == []
    end

    test "existing permissive secret files are tightened on load", %{path: path} do
      File.write!(path, ~s([{"key":"k","value":"v"}]))
      File.chmod!(path, 0o644)
      {:ok, fb} = FileBackend.start_link(file_path: path)
      assert FileBackend.get_secret(fb, "k") == "v"
      assert Bitwise.band(File.stat!(path).mode, 0o777) == 0o600
    end
  end

  describe "Resolver" do
    test "resolves from env backend" do
      System.put_env("SW4RM_SECRET_RESOLVER_TEST", "from_env")
      env = %EnvBackend{}
      resolver = Resolver.new([env])
      assert Resolver.resolve(resolver, "resolver_test") == "from_env"
      System.delete_env("SW4RM_SECRET_RESOLVER_TEST")
    end

    test "falls back to later backends" do
      env = %EnvBackend{prefix: "NONEXISTENT_PREFIX_"}

      tmp = Path.join(System.tmp_dir!(), "sw4rm_resolver_#{:rand.uniform(1_000_000)}.json")
      on_exit(fn -> File.rm(tmp) end)
      {:ok, fb} = FileBackend.start_link(file_path: tmp)
      FileBackend.set_secret(fb, "mykey", "from_file")

      resolver = Resolver.new([env, fb])
      assert Resolver.resolve(resolver, "mykey") == "from_file"
    end

    test "returns fallback when no backend has key" do
      resolver = Resolver.new([], fallback: "default_val")
      assert Resolver.resolve(resolver, "missing") == "default_val"
    end
  end
end
