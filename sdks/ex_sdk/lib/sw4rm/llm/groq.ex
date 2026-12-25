defmodule Sw4rm.LLM.Groq do
  @moduledoc """
  LLM client for the Groq API.

  Implements `Sw4rm.LLM.Client` with the HTTP client of Erlang/OTP.

  ## Credentials (resolved in order)

    1. `:api_key` option passed to `new/1`
    2. `GROQ_API_KEY` environment variable
    3. `~/.groq` file (plain text, first line)

  A blank value counts as missing. `inspect/1` does not show the key.

  ## Default model

  `openai/gpt-oss-120b`, overridable via `:default_model` option or
  `GROQ_DEFAULT_MODEL` environment variable.

  ## Requests

  Nothing is repeated and no redirect is followed. `:temperature` is sent only if
  you set it.

  ## Rate limiting

  If a `Sw4rm.LLM.RateLimiter` is running under the default name,
  requests automatically acquire tokens and report 429s. Pass
  `:rate_limiter` option to specify a different server name, or `nil`
  to disable.

  ## Usage

      {:ok, client} = Sw4rm.LLM.Groq.new(api_key: "gsk_...")

      {:ok, response} =
        Sw4rm.LLM.Groq.query("Hello!", client: client, system_prompt: "Be brief.")

      IO.puts(response.content)
  """

  @behaviour Sw4rm.LLM.Client

  alias Sw4rm.LLM.{Client, Http}

  @default_model "openai/gpt-oss-120b"
  @api_url "https://api.groq.com/openai/v1/chat/completions"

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
  Create a new Groq client struct.

  ## Options

    * `:api_key`       -- API key (falls back to env / dotfile)
    * `:default_model` -- model name (default `"openai/gpt-oss-120b"`)
    * `:timeout_ms`    -- HTTP timeout in milliseconds (default `120_000`)
    * `:rate_limiter`  -- rate limiter server name (default `Sw4rm.LLM.RateLimiter`, `nil` to disable)

  Returns `{:ok, client}` or `{:error, {:authentication, message}}`.
  """
  @spec new(keyword()) :: {:ok, t()} | {:error, Client.error_reason()}
  def new(opts \\ []) do
    case Http.api_key(opts, "GROQ_API_KEY", ".groq") do
      nil ->
        {:error,
         {:authentication, "No Groq API key. Set GROQ_API_KEY, pass :api_key, or create ~/.groq"}}

      key ->
        {:ok,
         %__MODULE__{
           api_key: key,
           default_model:
             Keyword.get(opts, :default_model) || Http.env("GROQ_DEFAULT_MODEL") || @default_model,
           timeout_ms: Keyword.get(opts, :timeout_ms, 120_000),
           rate_limiter: Keyword.get(opts, :rate_limiter, Sw4rm.LLM.RateLimiter)
         }}
    end
  end

  # -- Behaviour callbacks ---------------------------------------------------

  @doc """
  Send a prompt to Groq and receive a complete response.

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
    system = if parsed.system_prompt, do: [%{role: "system", content: parsed.system_prompt}]

    body =
      %{
        "model" => model,
        "messages" => (system || []) ++ [%{role: "user", content: prompt}],
        "max_tokens" => parsed.max_tokens
      }
      |> Client.put_present("temperature", parsed.temperature)

    headers = [{"authorization", "Bearer " <> client.api_key}]
    tokens = Client.estimate_tokens(prompt, parsed.system_prompt)

    with {:ok, answer} <- Http.query(client, "Groq", headers, body, tokens) do
      choice =
        case answer["choices"] do
          [%{} = choice | _] -> choice
          _ -> %{}
        end

      text = with %{"content" => text} when is_binary(text) <- choice["message"], do: text
      text = if is_binary(text), do: text, else: ""

      Http.response(text, choice["finish_reason"] == "length", %{
        model: answer["model"] || model,
        usage: Client.usage(answer["usage"], "prompt_tokens", "completion_tokens"),
        metadata: %{provider: "groq", id: answer["id"]}
      })
    end
  end

  # -- Private ---------------------------------------------------------------

  defp client_from_opts(opts) do
    case Keyword.get(opts, :client) do
      %__MODULE__{} = client -> {:ok, client}
      nil -> new(opts)
    end
  end
end
