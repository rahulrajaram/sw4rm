[
  inputs: ["{mix,.formatter}.exs", "{config,lib,test}/**/*.{ex,exs}", "examples/**/*.{ex,exs}"],
  import_deps: [:protobuf],
  # Used by the generated services. The grpc package does not export it.
  locals_without_parens: [rpc: 3]
]
