defmodule Sw4rm.Transport.Address do
  @moduledoc false

  # Service addresses.
  #
  # An address is `host:port` or `http://host:port`. An IPv6 host needs brackets,
  # as in `[::1]:50051`. Every other form is refused: the SDK never connects to a
  # default address instead of the one it was given.
  #
  # The connection is not encrypted. The SDK has no TLS support, so it refuses
  # `https://` rather than send clear text. To cross an untrusted network, connect
  # to a local proxy that adds TLS.

  @forms ~s(use "host:port" or "http://host:port")

  @doc "Return the `host:port` that an address names, or a validation error."
  @spec parse(term()) :: {:ok, String.t()} | {:error, Sw4rm.Error.Validation.t()}
  def parse("https://" <> _ = address) do
    invalid(address, "TLS is not supported; connect to a local TLS proxy with http://")
  end

  def parse("http://" <> rest), do: parse_authority(String.trim_trailing(rest, "/"), rest)
  def parse(address) when is_binary(address), do: parse_authority(address, address)
  def parse(address), do: invalid(address, @forms)

  defp parse_authority(authority, address) do
    with [_, host, port] <-
           Regex.run(~r/\A(\[[0-9A-Fa-f:.]+\]|[^\s:\/\[\]@?#]+):(\d{1,5})\z/, authority),
         true <- String.to_integer(port) in 1..65_535 do
      {:ok, "#{host}:#{String.to_integer(port)}"}
    else
      _ -> invalid(address, @forms)
    end
  end

  defp invalid(address, reason) do
    {:error,
     Sw4rm.Error.Validation.exception(
       message: "invalid service address #{inspect(address)}: #{reason}",
       field: "endpoint",
       constraint: reason
     )}
  end
end
