defmodule Sw4rm.Clients.Tool do
  @moduledoc "Client for ToolService."
  use Sw4rm.Transport.Client, service: Sw4rm.Proto.Tool.ToolService, timeout_service: :tool

  @doc """
  Call a tool and wait for its result.

  The SDK does not repeat a call that may have reached the tool. If the tool is
  idempotent, `retry: [max_attempts: 3]` allows that. The execution policy in the
  request is only passed on: the tool service enforces it.
  """
  def call(request, opts \\ []) do
    endpoint = Keyword.get(opts, :endpoint, Sw4rm.Config.default_endpoints().tool)
    unary_call(endpoint, :call, request, opts)
  end

  @doc """
  Call a tool and stream its result.

  The stream yields `{:ok, frame}`. If it is cut, or ends without a frame that is
  marked `final`, or a frame is missing or repeated, its last element is
  `{:error, exception}`: what came before is incomplete. Leaving the stream early
  cancels the call.
  """
  def call_stream(request, opts \\ []) do
    endpoint = Keyword.get(opts, :endpoint, Sw4rm.Config.default_endpoints().tool)

    with {:ok, frames} <- server_stream(endpoint, :call_stream, request, opts) do
      {:ok, complete(frames)}
    end
  end

  @doc "Cancel a running call."
  def cancel(request, opts \\ []) do
    endpoint = Keyword.get(opts, :endpoint, Sw4rm.Config.default_endpoints().tool)
    unary_call(endpoint, :cancel, request, opts)
  end

  defp complete(frames) do
    Stream.transform(
      frames,
      fn -> {:open, nil} end,
      fn
        _item, {:ended, _number} = state ->
          {:halt, state}

        {:ok, frame}, {:open, last} when last == nil or frame.frame_no == last + 1 ->
          {[{:ok, frame}], {if(frame.final, do: :final, else: :open), frame.frame_no}}

        {:ok, frame}, {_state, last} ->
          {[incomplete("frame #{frame.frame_no} came after frame #{last}")], {:ended, last}}

        {:error, _reason} = error, {_state, last} ->
          {[error], {:ended, last}}
      end,
      fn
        {:open, _last} = state -> {[incomplete("there was no final frame")], state}
        state -> {[], state}
      end,
      fn _state -> :ok end
    )
  end

  defp incomplete(reason) do
    {:error, Sw4rm.Error.RPC.exception(message: "the tool result is incomplete: #{reason}")}
  end
end
