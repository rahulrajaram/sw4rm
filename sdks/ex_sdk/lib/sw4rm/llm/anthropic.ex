defmodule Sw4rm.LLM.Anthropic do
  @moduledoc """
  LLM client for the Anthropic Messages API.

  Implements `Sw4rm.LLM.Client` with the HTTP client of Erlang/OTP.

  ## Credentials (resolved in order)

    1. `:api_key` option passed to `new/1`
    2. `ANTHROPIC_API_KEY` environment variable
    3. `~/.anthropic` file (plain text, first line)

  A blank value counts as missing. `inspect/1` does not show the key.

  ## Default model

  `claude-sonnet-5-6`, overridable via `:default_model` option or
  `ANTHROPIC_DEFAULT_MODEL` environment variable. This model refuses a
  request that sets `:temperature`.

  ## Requests

  Nothing is repeated and no redirect is followed. `:temperature` is sent only if
  you set it.

  ## Rate limiting

  If a `Sw4rm.LLM.RateLimiter` is running under the default name,
  requests automatically acquire tokens and report 429s. Pass
  `:rate_limiter` option to specify a different server name, or `nil`
  to disable.

  ## Usage

      {:ok, client} = Sw4rm.LLM.Anthropic.new(api_key: "sk-ant-...")

      {:ok, response} =
        Sw4rm.LLM.Anthropic.query("Hello!", client: client, system_prompt: "Be brief.")

      IO.puts(response.content)
  """

  @behaviour Sw4rm.LLM.Client

  alias Sw4rm.LLM.{Client, Http}

  @default_model "claude-sonnet-5-6"
  @api_url "https://api.anthropic.com/v1/messages"

  # -- Types -----------------------------------------------------------------

  @type t :: %__MODULE__{
          api_key: String.t(),
          default_model: String.t(),
          timeout_ms: pos_integer(),
          rate_limiter: GenServer.server() | nil
        }

  @derive {Inspect, except: [:api_key]}
  defstruct [:api_key, :default_model, :timeout_ms, :rate_limiter, api_url: @api_url]

  # -- Construction ----------------------------------------------------------

  @doc """
  Create a new Anthropic client struct.

  ## Options

    * `:api_key`       -- API key (falls back to env / dotfile)
    * `:default_model` -- model name (default `"claude-sonnet-5-6"`)
    * `:timeout_ms`    -- HTTP timeout in milliseconds (default `300_000`)
    * `:rate_limiter`  -- rate limiter server name (default `Sw4rm.LLM.RateLimiter`, `nil` to disable)

  Returns `{:ok, client}` or `{:error, {:authentication, message}}`.
  """
  @spec new(keyword()) :: {:ok, t()} | {:error, Client.error_reason()}
  def new(opts \\ []) do
    case Http.api_key(opts, "ANTHROPIC_API_KEY", ".anthropic") do
      nil ->
        {:error,
         {:authentication,
          "No Anthropic API key. Set ANTHROPIC_API_KEY, pass :api_key, or create ~/.anthropic"}}

      key ->
        {:ok,
         %__MODULE__{
           api_key: key,
           default_model:
             Keyword.get(opts, :default_model) || Http.env("ANTHROPIC_DEFAULT_MODEL") ||
               @default_model,
           timeout_ms: Keyword.get(opts, :timeout_ms, 300_000),
           rate_limiter: Keyword.get(opts, :rate_limiter, Sw4rm.LLM.RateLimiter)
         }}
    end
  end

  # -- Behaviour callbacks ---------------------------------------------------

  @doc """
  Send a prompt to Anthropic and receive a complete response.

  Pass the struct from `new/1` as `:client`. Without it, the credentials are
  resolved from the options and the environment. See `Sw4rm.LLM.Client` for the
  other options.
  """
  @impl true
  @spec query(String.t(), keyword()) :: {:ok, Client.response()} | {:error, Client.error_reason()}
  def query(prompt, opts \\ []) do
    with {:ok, client} <- client_from_opts(opts) do
      do_query(client, prompt, opts)
    end
  end

  @doc """
  Return the response as a list with one chunk.

  The request is not streamed: the call returns when the answer is complete.
  """
  @impl true
  @spec stream_query(String.t(), keyword()) ::
          {:ok, Enumerable.t()} | {:error, Client.error_reason()}
  def stream_query(prompt, opts \\ []) do
    with {:ok, response} <- query(prompt, opts), do: {:ok, [response.content]}
  end

  @doc "Like `query/2`, with the client struct as the first argument."
  @spec do_query(t(), String.t(), keyword()) ::
          {:ok, Client.response()} | {:error, Client.error_reason()}
  def do_query(%__MODULE__{} = client, prompt, opts \\ []) do
    parsed = Client.extract_opts(opts)
    model = parsed.model || client.default_model
    headers = [{"x-api-key", client.api_key}, {"anthropic-version", "2023-06-01"}]

    body =
      %{
        "model" => model,
        "messages" => [%{"role" => "user", "content" => prompt}],
        "max_tokens" => parsed.max_tokens
      }
      |> Client.put_present("system", parsed.system_prompt)
      |> Client.put_present("temperature", parsed.temperature)

    tokens = Client.estimate_tokens(prompt, parsed.system_prompt)

    with {:ok, answer} <- Http.query(client, "Anthropic", headers, body, tokens),
         {:ok, blocks} <- blocks(answer) do
      # Other blocks, such as thinking, can come first.
      text = for %{"type" => "text", "text" => text} when is_binary(text) <- blocks, do: text

      Http.response(String.trim(Enum.join(text)), answer["stop_reason"] == "max_tokens", %{
        model: answer["model"] || model,
        usage: Client.usage(answer["usage"], "input_tokens", "output_tokens"),
        metadata: %{
          provider: "anthropic",
          id: answer["id"],
          stop_reason: answer["stop_reason"]
        }
      })
    end
  end

  # -- Private ---------------------------------------------------------------

  defp blocks(%{"content" => blocks}) when is_list(blocks), do: {:ok, blocks}

  defp blocks(_answer),
    do: {:error, {:api_error, 200, "Anthropic sent an answer without content blocks"}}

  defp client_from_opts(opts) do
    case Keyword.get(opts, :client) do
      %__MODULE__{} = client -> {:ok, client}
      nil -> new(opts)
    end
  end
end
