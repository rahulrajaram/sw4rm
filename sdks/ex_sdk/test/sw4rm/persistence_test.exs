defmodule Sw4rm.PersistenceTest do
  use ExUnit.Case, async: true

  alias Sw4rm.Persistence.{InMemory, JsonFile}

  describe "InMemory" do
    setup do
      {:ok, store} = InMemory.start_link()
      %{store: store}
    end

    test "save and load records", %{store: store} do
      records = [%{id: 1, data: "hello"}, %{id: 2, data: "world"}]
      assert {:ok, 2} = InMemory.save_records(store, records)
      assert {:ok, ^records} = InMemory.load_records(store)
    end

    test "load returns empty for missing namespace", %{store: store} do
      assert {:ok, []} = InMemory.load_records(store, namespace: "other")
    end

    test "clear_records removes data", %{store: store} do
      InMemory.save_records(store, [1, 2, 3])
      assert {:ok, 3} = InMemory.clear_records(store)
      assert {:ok, []} = InMemory.load_records(store)
    end

    test "namespaces are independent", %{store: store} do
      InMemory.save_records(store, [:a], namespace: "ns1")
      InMemory.save_records(store, [:b], namespace: "ns2")

      assert {:ok, [:a]} = InMemory.load_records(store, namespace: "ns1")
      assert {:ok, [:b]} = InMemory.load_records(store, namespace: "ns2")
    end

    test "list_namespaces", %{store: store} do
      InMemory.save_records(store, [:a], namespace: "alpha")
      InMemory.save_records(store, [:b], namespace: "beta")
      namespaces = InMemory.list_namespaces(store)
      assert Enum.sort(namespaces) == ["alpha", "beta"]
    end
  end

  describe "JsonFile" do
    setup do
      tmp_dir = Path.join(System.tmp_dir!(), "sw4rm_persist_#{:rand.uniform(1_000_000)}")
      on_exit(fn -> File.rm_rf!(tmp_dir) end)
      {:ok, store} = JsonFile.start_link(base_directory: tmp_dir)
      %{store: store, dir: tmp_dir}
    end

    test "save and load records", %{store: store} do
      records = [%{"id" => 1}, %{"id" => 2}]
      assert {:ok, 2} = JsonFile.save_records(store, records)
      assert {:ok, loaded} = JsonFile.load_records(store)
      assert length(loaded) == 2
    end

    test "save is atomic and leaves no temporary file", %{store: store, dir: dir} do
      assert {:ok, 1} = JsonFile.save_records(store, [%{"id" => 1}])
      assert File.exists?(Path.join(dir, "default.json"))
      assert File.ls!(dir) == ["default.json"]
    end

    test "saving keeps the permissions of an existing file", %{store: store, dir: dir} do
      path = Path.join(dir, "default.json")
      assert {:ok, 1} = JsonFile.save_records(store, [1])

      for mode <- [0o600, 0o664] do
        File.chmod!(path, mode)
        assert {:ok, 2} = JsonFile.save_records(store, [1, 2])
        assert Bitwise.band(File.stat!(path).mode, 0o777) == mode
      end
    end

    test "load reports corrupt JSON instead of silently resetting", %{store: store, dir: dir} do
      File.write!(Path.join(dir, "broken.json"), "{not-json")
      assert {:error, %Jason.DecodeError{}} = JsonFile.load_records(store, namespace: "broken")
    end

    @tag :capture_log
    test "a damaged file is refused by load and save, and stays", %{store: store, dir: dir} do
      path = Path.join(dir, "default.json")

      for content <- ["", "[1, 2", <<0, 255>>, ~s({"version": 99, "records": [1]}), "3"] do
        File.write!(path, content)

        log =
          ExUnit.CaptureLog.capture_log(fn ->
            assert {:error, _} = JsonFile.load_records(store)
            assert {:error, _} = JsonFile.save_records(store, [1])
          end)

        assert log =~ path
        assert File.read!(path) == content
      end

      # Only an explicit call removes it.
      assert {:ok, 0} = JsonFile.clear_records(store)
      assert {:ok, 1} = JsonFile.save_records(store, [1])
    end

    test "a namespace cannot leave the base directory", %{store: store, dir: dir} do
      outside =
        Path.join(Path.dirname(dir), "sw4rm_outside_#{System.unique_integer([:positive])}")

      File.write!(outside <> ".json", "[1]")
      on_exit(fn -> File.rm(outside <> ".json") end)

      for namespace <- [
            "../" <> Path.basename(outside),
            outside,
            "a/../../b",
            "",
            ".",
            "a//b",
            "a\0"
          ] do
        for call <- [
              &JsonFile.load_records/2,
              &JsonFile.clear_records/2,
              &JsonFile.save_records(&1, [], &2)
            ] do
          assert {:error, %Sw4rm.Error.Validation{field: "namespace"}} =
                   call.(store, namespace: namespace)
        end
      end

      assert File.read!(outside <> ".json") == "[1]"
      assert File.ls!(dir) == []
      assert {:ok, 1} = JsonFile.save_records(store, [1], namespace: "a..b é/c")
      assert {:ok, [1]} = JsonFile.load_records(store, namespace: "a..b é/c")
    end

    test "a new file is private to its owner", %{store: store, dir: dir} do
      assert {:ok, 0} = JsonFile.save_records(store, [])
      assert Bitwise.band(File.stat!(Path.join(dir, "default.json")).mode, 0o777) == 0o600
    end

    test "text comes back as it was", %{store: store} do
      text = "😀 e\u0301 é line\nnext\ttab \u2028 \0"
      assert {:ok, 1} = JsonFile.save_records(store, [%{text => text}])
      assert {:ok, [%{^text => ^text}]} = JsonFile.load_records(store)
    end

    @tag :capture_log
    test "a failed save is an error and the store goes on", %{store: store, dir: dir} do
      File.rm_rf!(dir)
      File.write!(dir, "")
      assert {:error, :enotdir} = JsonFile.save_records(store, [1])
      File.rm!(dir)
      assert {:ok, 1} = JsonFile.save_records(store, [1])
    end

    test "a value without a JSON form does not stop the store", %{store: store} do
      assert {:error, _} = JsonFile.save_records(store, [{1, 2}])
      assert {:ok, []} = JsonFile.load_records(store)
    end

    test "a base directory that cannot be made is named", %{dir: dir} do
      Process.flag(:trap_exit, true)
      File.write!(Path.join(dir, "file"), "")
      path = Path.join(dir, "file/sub")
      assert {:error, %File.Error{path: ^path}} = JsonFile.start_link(base_directory: path)
    end

    test "load returns empty for missing file", %{store: store} do
      assert {:ok, []} = JsonFile.load_records(store, namespace: "empty")
    end

    test "clear_records removes file", %{store: store} do
      JsonFile.save_records(store, [1, 2])
      assert {:ok, 2} = JsonFile.clear_records(store)
      assert {:ok, []} = JsonFile.load_records(store)
    end

    test "namespaces use separate files", %{store: store} do
      JsonFile.save_records(store, [1], namespace: "a")
      JsonFile.save_records(store, [2], namespace: "b")

      assert {:ok, [1]} = JsonFile.load_records(store, namespace: "a")
      assert {:ok, [2]} = JsonFile.load_records(store, namespace: "b")
    end

    test "list_namespaces names those in directories", %{store: store} do
      for name <- ["a", "a/b", "a/b/c"],
          do: assert({:ok, 1} = JsonFile.save_records(store, [1], namespace: name))

      assert Enum.sort(JsonFile.list_namespaces(store)) == ["a", "a/b", "a/b/c"]
    end

    test "list_namespaces", %{store: store} do
      JsonFile.save_records(store, [1], namespace: "ns1")
      JsonFile.save_records(store, [2], namespace: "ns2")
      namespaces = JsonFile.list_namespaces(store)
      assert Enum.sort(namespaces) == ["ns1", "ns2"]
    end
  end
end
