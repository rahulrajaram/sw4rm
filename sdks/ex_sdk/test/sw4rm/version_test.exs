defmodule Sw4rm.VersionTest do
  use ExUnit.Case, async: true

  test "the reported version is the project version" do
    assert Sw4rm.version() == Mix.Project.config()[:version]
  end
end
