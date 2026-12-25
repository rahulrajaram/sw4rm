defmodule Sw4rm.Transport.AddressTest do
  use ExUnit.Case, async: true

  alias Sw4rm.Transport.Address

  test "host:port and http:// name the same address" do
    for {address, target} <- [
          {"localhost:50051", "localhost:50051"},
          {"http://localhost:50051", "localhost:50051"},
          {"http://127.0.0.1:50051/", "127.0.0.1:50051"},
          {"router.example:443", "router.example:443"},
          {"[::1]:50051", "[::1]:50051"},
          {"http://[::1]:50051", "[::1]:50051"}
        ] do
      assert Address.parse(address) == {:ok, target}
    end
  end

  test "every other form is refused with the accepted ones" do
    for address <-
          ["", " localhost:1", "localhost", "http://localhost", "unix:/tmp/s", "a:0", "a:65536"] ++
            ["dns:///localhost:1", "a:1\n", "a:1/path", "user@a:1", "ftp://a:1", nil, :a, 50_051] do
      assert {:error, %Sw4rm.Error.Validation{message: message}} = Address.parse(address)
      assert message =~ "host:port"
    end
  end

  test "https is refused because there is no TLS" do
    assert {:error, %Sw4rm.Error.Validation{message: message}} =
             Address.parse("https://localhost:50051")

    assert message =~ "TLS is not supported"
  end
end
