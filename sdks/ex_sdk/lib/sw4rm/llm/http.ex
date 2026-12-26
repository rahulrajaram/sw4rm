defmodule Sw4rm.LLM.Http do
  @moduledoc false

  # What the clients of the HTTP providers share: finding the key, the rate
  # limiter, one POST and the mapping of its result to `Sw4rm.LLM.Client` errors.

  alias Sw4rm.LLM.{Client, RateLimiter}

  @doc "The first of the option, the environment variable and the first line of the file."
  def api_key(opts, variable, file_name, home \\ System.user_home()) do
    present(opts[:api_key]) || env(variable) || key_file(home, file_name)
  end

  @doc "An environment variable without surrounding space, or nil if it is blank."
  def env(variable), do: present(System.get_env(variable))

  @doc "Send a prompt's request. Returns the decoded body of a successful answer."
  def query(client, provider, headers, body, estimated_tokens) do
    with :ok <- acquire(client.rate_limiter, estimated_tokens, provider) do
      result = client |> post(headers, Jason.encode!(body)) |> result(client, provider)

      case result do
        {:ok, _decoded} ->
          report(client.rate_limiter, &RateLimiter.record_success/1)

        {:error, {:rate_limit, _}} ->
          report(client.rate_limiter, &RateLimiter.record_rate_limit/1)

        _other ->
          :ok
      end

      result
    end
  end

  # -- Credentials --

  defp present(nil), do: nil

  defp present(value) do
    case String.trim(value) do
      "" -> nil
      trimmed -> trimmed
    end
  end

  defp key_file(nil, _name), do: nil

  defp key_file(home, name) do
    with {:ok, content} <- File.read(Path.join(home, name)) do
      content |> String.split(["\r\n", "\n"], parts: 2) |> hd() |> present()
    else
      _ -> nil
    end
  end

  # -- Request --

  defp post(client, headers, body) do
    url = client.api_url
    {:ok, _} = Application.ensure_all_started([:inets, :ssl])

    http_opts = [
      timeout: client.timeout_ms,
      connect_timeout: min(client.timeout_ms, 10_000),
      # A redirect would send the key and the prompt to an address that nobody chose.
      autoredirect: false,
      ssl: if(String.starts_with?(url, "https:"), do: ssl_opts(), else: [])
    ]

    headers =
      for {name, value} <- headers, do: {String.to_charlist(name), String.to_charlist(value)}

    request = {String.to_charlist(url), headers, ~c"application/json", body}

    case :httpc.request(:post, request, http_opts, body_format: :binary) do
      {:ok, {{_version, status, _reason}, _headers, answer}} -> {:ok, status, answer}
      {:error, reason} -> {:error, reason}
    end
  end

  defp ssl_opts do
    [
      verify: :verify_peer,
      cacerts: :public_key.cacerts_get(),
      depth: 3,
      customize_hostname_check: [
        match_fun: :public_key.pkix_verify_hostname_match_fun(:https)
      ]
    ]
  end

  # -- Result --

  defp result({:ok, status, body}, _client, provider) when status in 200..299 do
    case Jason.decode(body) do
      {:ok, decoded} when is_map(decoded) ->
        {:ok, decoded}

      _ ->
        {:error, {:api_error, status, "#{provider} sent an answer that is not a JSON object"}}
    end
  end

  defp result({:ok, status, _body}, _client, provider) when status in 300..399 do
    {:error, {:api_error, status, "#{provider} API sent a redirect (#{status}); not followed"}}
  end

  defp result({:ok, 401, body}, client, provider),
    do:
      {:error,
       {:authentication, "#{provider} authentication failed: #{quote_body(body, client)}"}}

  defp result({:ok, 403, body}, client, provider),
    do: {:error, {:authentication, "#{provider} permission denied: #{quote_body(body, client)}"}}

  defp result({:ok, 429, body}, client, provider),
    do: {:error, {:rate_limit, "#{provider} rate limit exceeded: #{quote_body(body, client)}"}}

  defp result({:ok, status, body}, client, provider) do
    lower = String.downcase(body)
    text = quote_body(body, client)

    if String.contains?(lower, ["credit balance", "billing"]),
      do: {:error, {:authentication, "#{provider} billing error: #{text}"}},
      else: {:error, {:api_error, status, "#{provider} API error (#{status}): #{text}"}}
  end

  defp result({:error, reason}, _client, provider) do
    text = inspect(reason)

    if String.contains?(text, "timeout"),
      do: {:error, {:timeout, "#{provider} request timed out"}},
      else: {:error, {:network, "#{provider} network error: #{text}"}}
  end

  # The start of the body, in which a provider may repeat the key.
  defp quote_body(body, client) do
    body = String.replace(body, client.api_key, "[key]")

    if byte_size(body) > 500,
      do: String.replace_invalid(binary_part(body, 0, 500), "") <> "...",
      else: String.replace_invalid(body)
  end

  # -- Rate limiter --

  defp acquire(limiter, tokens, provider) do
    with true <- running?(limiter),
         {:error, :timeout} <- RateLimiter.acquire(limiter, tokens) do
      {:error, {:timeout, "the rate limiter had no room for a #{provider} request in time"}}
    else
      _not_running_or_ok -> :ok
    end
  end

  defp report(limiter, fun), do: if(running?(limiter), do: fun.(limiter))

  defp running?(nil), do: false

  defp running?(server) do
    case GenServer.whereis(server) do
      pid when is_pid(pid) and node(pid) == node() -> Process.alive?(pid)
      # nil, or a process of another node, which only a call can reach.
      other -> other != nil
    end
  end

  @doc "Turn text and metadata into a response. An answer that was cut before any text is an error."
  @spec response(String.t(), boolean(), map()) :: {:ok, Client.response()} | {:error, term()}
  def response(text, cut?, response) do
    if cut? and String.trim(text) == "" do
      {:error,
       {:api_error, 200,
        "the answer reached max_tokens before any text; allow more with :max_tokens"}}
    else
      {:ok, Map.put(response, :content, text)}
    end
  end
end
