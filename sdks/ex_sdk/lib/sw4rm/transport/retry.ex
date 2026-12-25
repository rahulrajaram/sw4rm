defmodule Sw4rm.Transport.Retry do
  @moduledoc """
  Exponential backoff retry for gRPC calls.

  Retries on `RPCTimeout` and `RPCUnavailable` errors. The clients decide which
  calls may be repeated, see `Sw4rm.Transport.Client`.
  """

  @default_opts [
    max_attempts: 3,
    backoff_ms: 100,
    backoff_multiplier: 2.0
  ]

  @doc """
  Execute `fun` with exponential backoff retry.

  Options:
  - `:max_attempts` - maximum attempts (default 3)
  - `:backoff_ms` - initial backoff in ms (default 100)
  - `:backoff_multiplier` - multiplier per retry (default 2.0)
  """
  @spec with_retry(keyword(), (-> {:ok, term()} | {:error, term()})) ::
          {:ok, term()} | {:error, term()}
  def with_retry(opts \\ [], fun),
    do: with_deadline(opts, :infinity, fn _sent? -> true end, fn -> {fun.(), true} end)

  # `fun` returns its result and whether the request may have been sent.
  # `may_repeat?` is given the latter. No attempt starts after the deadline.
  @doc false
  def with_deadline(opts, deadline, may_repeat?, fun) do
    opts = @default_opts |> Keyword.merge(opts) |> Map.new()
    attempt(fun, 1, opts.backoff_ms, deadline, may_repeat?, opts)
  end

  defp attempt(fun, number, backoff, deadline, may_repeat?, opts) do
    {result, sent?} = fun.()

    if number < opts.max_attempts and passing?(result) and may_repeat?.(sent?) and
         System.monotonic_time(:millisecond) + trunc(backoff) < deadline do
      Process.sleep(trunc(backoff))
      attempt(fun, number + 1, backoff * opts.backoff_multiplier, deadline, may_repeat?, opts)
    else
      result
    end
  end

  defp passing?({:error, %Sw4rm.Error.RPCTimeout{}}), do: true
  defp passing?({:error, %Sw4rm.Error.RPCUnavailable{}}), do: true
  defp passing?(_result), do: false
end
