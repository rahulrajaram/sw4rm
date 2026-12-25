defmodule Sw4rm.MixProject do
  use Mix.Project

  @version "0.7.0"

  def project do
    [
      app: :sw4rm_sdk,
      version: @version,
      elixir: "~> 1.16",
      start_permanent: Mix.env() == :prod,
      deps: deps(),
      aliases: aliases(),
      name: "SW4RM SDK",
      description: "Elixir SDK for the SW4RM multi-agent coordination protocol",
      source_url: "https://github.com/rahulrajaram/sw4rm",
      package: package(),
      docs: [main: "Sw4rm", extras: ["README.md"]]
    ]
  end

  def application do
    [
      # :inets and :ssl carry the LLM requests.
      extra_applications: [:logger, :crypto, :inets, :ssl],
      mod: {Sw4rm.Application, []}
    ]
  end

  defp deps do
    [
      {:grpc, "~> 1.1"},
      # The HTTP/2 connections. The other adapter of grpc needs gun 2.7, which
      # drops the connection when a cancelled call still receives data.
      {:mint, "~> 1.12"},
      # 0.17.0 has CVE-2026-104635.
      {:protobuf, "~> 0.17 and >= 0.17.1"},
      {:jason, "~> 1.4"},
      {:ex_doc, "~> 0.31", only: :dev, runtime: false}
    ]
  end

  defp aliases do
    [
      "proto.gen": &proto_gen/1
    ]
  end

  defp package do
    [
      licenses: ["Apache-2.0"],
      files: ~w(lib mix.exs README.md LICENSE .formatter.exs),
      links: %{
        "GitHub" => "https://github.com/rahulrajaram/sw4rm",
        "Protocol Docs" => "https://github.com/rahulrajaram/sw4rm/tree/master/documentation"
      }
    ]
  end

  defp proto_gen(_args) do
    # The repository-level protos/ directory is canonical.  Other SDK copies
    # may lag behind and must never be used to regenerate these bindings.
    protos_dir = Path.expand("../../protos", __DIR__)
    out_dir = Path.join([__DIR__, "lib", "sw4rm", "proto"])

    proto_files =
      Path.wildcard(Path.join(protos_dir, "*.proto"))
      |> Enum.join(" ")

    Mix.shell().cmd(
      "protoc --elixir_out=plugins=grpc:#{out_dir} " <>
        "-I #{protos_dir} " <>
        "-I /usr/local/include " <>
        proto_files
    )
  end
end
