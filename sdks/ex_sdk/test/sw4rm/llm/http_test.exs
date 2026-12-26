defmodule Sw4rm.LLM.HttpTest do
  # Changes API key variables.
  use ExUnit.Case, async: false

  import ExUnit.CaptureLog

  alias Sw4rm.LLM.{Anthropic, Factory, Groq, Mock, RateLimiter}

  @key "sk-test-marker"

  # Answers each request with the same status and body, and sends the request to
  # the test.
  defp serve(status, body, headers \\ "") do
    test = self()

    {:ok, listener} =
      :gen_tcp.listen(0, mode: :binary, active: false, reuseaddr: true, ip: {127, 0, 0, 1})

    {:ok, port} = :inet.port(listener)

    pid =
      spawn_link(fn ->
        Stream.repeatedly(fn ->
          {:ok, socket} = :gen_tcp.accept(listener)
          send(test, {:request, port, read(socket, "")})

          :gen_tcp.send(
            socket,
            "HTTP/1.1 #{status} X\r\ncontent-length: #{byte_size(body)}\r\n" <>
              "connection: close\r\n#{headers}\r\n#{body}"
          )

          :gen_tcp.close(socket)
        end)
        |> Stream.run()
      end)

    :ok = :gen_tcp.controlling_process(listener, pid)
    port
  end

  defp read(socket, data) do
    with [head, body] <- String.split(data, "\r\n\r\n", parts: 2),
         [_, length] = Regex.run(~r/content-length: (\d+)/i, head),
         true <- byte_size(body) >= String.to_integer(length) do
      {String.downcase(head), body}
    else
      _incomplete ->
        {:ok, more} = :gen_tcp.recv(socket, 0, 30_000)
        read(socket, data <> more)
    end
  end

  defp client(module, port) do
    {:ok, client} = module.new(api_key: " #{@key}\n", timeout_ms: 30_000, rate_limiter: nil)
    %{client | api_url: "http://127.0.0.1:#{port}/v1"}
  end

  defp anthropic(blocks, stop \\ "end_turn") do
    Jason.encode!(%{
      id: "m1",
      model: "real",
      content: blocks,
      stop_reason: stop,
      usage: %{input_tokens: 3, output_tokens: 4}
    })
  end

  defp groq(text, finish \\ "stop") do
    Jason.encode!(%{
      choices: [%{message: %{content: text}, finish_reason: finish}],
      usage: %{prompt_tokens: 3, completion_tokens: 4}
    })
  end

  test "a redirect is an error and nothing reaches its target" do
    target = serve(200, "{}")

    for module <- [Anthropic, Groq], status <- [301, 302, 303, 307, 308] do
      port = serve(status, "", "location: http://127.0.0.1:#{target}/v1\r\n")
      assert {:error, {:api_error, ^status, _}} = module.query("hi", client: client(module, port))
      assert_received {:request, ^port, _}
    end

    refute_received {:request, ^target, _}
  end

  test "Anthropic gets the text unchanged, and no temperature unless it is set" do
    text = "hé 😀 e\u0301\n"

    port =
      serve(200, anthropic([%{type: "thinking", thinking: "x"}, %{type: "text", text: text}]))

    client = client(Anthropic, port)

    assert {:ok, response} = Anthropic.query(text, client: client, system_prompt: text)
    assert response.content == String.trim(text)
    assert response.model == "real"
    assert response.usage == %{input_tokens: 3, output_tokens: 4}

    assert_received {:request, ^port, {head, body}}
    assert head =~ "x-api-key: #{@key}\r\n"

    assert Jason.decode!(body) == %{
             "model" => "claude-sonnet-5-6",
             "max_tokens" => 16_000,
             "system" => text,
             "messages" => [%{"role" => "user", "content" => text}]
           }

    assert {:ok, _} = Anthropic.query("x", client: client, temperature: 0, max_tokens: 5)
    assert_received {:request, ^port, {_head, body}}
    assert %{"temperature" => 0, "max_tokens" => 5} = Jason.decode!(body)
  end

  test "Groq gets the text unchanged" do
    text = "hé 😀 e\u0301\n"
    port = serve(200, groq(text))

    assert {:ok, %{content: ^text, model: "openai/gpt-oss-120b"}} =
             Groq.query(text, client: client(Groq, port), system_prompt: "s")

    assert_received {:request, ^port, {head, body}}
    assert head =~ "authorization: bearer #{@key}\r\n"

    assert Jason.decode!(body) == %{
             "model" => "openai/gpt-oss-120b",
             "max_tokens" => 16_000,
             "messages" => [
               %{"role" => "system", "content" => "s"},
               %{"role" => "user", "content" => text}
             ]
           }
  end

  test "an answer that was cut before any text is an error" do
    port = serve(200, anthropic([%{type: "thinking", thinking: "x"}], "max_tokens"))

    assert {:error, {:api_error, 200, text}} =
             Anthropic.query("x", client: client(Anthropic, port))

    assert text =~ "max_tokens"

    for text <- [nil, " \n"] do
      port = serve(200, groq(text, "length"))
      assert {:error, {:api_error, 200, _}} = Groq.query("x", client: client(Groq, port))
    end

    # Text that was cut is still text.
    port = serve(200, anthropic([%{type: "text", text: "a"}], "max_tokens"))

    assert {:ok, %{content: "a", metadata: %{stop_reason: "max_tokens"}}} =
             Anthropic.query("x", client: client(Anthropic, port))
  end

  test "an Anthropic answer without content blocks is an error" do
    for body <- [~s({"content":"hello"}), ~s({"content":5}), ~s({"content":null}), "{}"] do
      port = serve(200, body)

      assert {:error, {:api_error, 200, _}} =
               Anthropic.query("x", client: client(Anthropic, port))
    end
  end

  test "a rate limiter with any kind of name is used" do
    name = {:global, {__MODULE__, make_ref()}}
    start_supervised!({RateLimiter, name: name, tokens_per_minute: 1})
    port = serve(200, groq("text"))
    client = %{client(Groq, port) | rate_limiter: name}
    log = capture_log(fn -> assert {:error, {:timeout, _}} = Groq.query("x", client: client) end)
    assert log =~ "larger than the budget"
    refute_received {:request, ^port, _}

    # One that is not running is not waited for.
    client = %{client | rate_limiter: {:global, make_ref()}}
    assert {:ok, %{content: "text"}} = Groq.query("x", client: client)
  end

  test "every other answer is a typed error without the key" do
    for {status, kind} <- [
          {400, :api_error},
          {401, :authentication},
          {403, :authentication},
          {429, :rate_limit},
          {529, :api_error}
        ],
        module <- [Anthropic, Groq] do
      port = serve(status, "bad #{@key} " <> String.duplicate("é", 400))
      assert {:error, error} = module.query("x", client: client(module, port))
      assert elem(error, 0) == kind
      refute inspect(error) =~ @key
      assert String.valid?(elem(error, tuple_size(error) - 1))
    end

    for body <- ["<html>", "[]", ""] do
      port = serve(200, body)
      assert {:error, {:api_error, 200, _}} = Groq.query("x", client: client(Groq, port))
    end
  end

  test "inspect does not show the key" do
    for module <- [Anthropic, Groq], do: refute(inspect(client(module, 1)) =~ @key)
  end

  describe "the key" do
    setup do
      names = ["ANTHROPIC_API_KEY", "ANTHROPIC_DEFAULT_MODEL", "LLM_CLIENT_TYPE"]
      old = System.get_env()

      home =
        Path.join(
          System.tmp_dir!(),
          "sw4rm_home_#{System.pid()}_#{System.unique_integer([:positive])}"
        )

      File.mkdir!(home)
      Enum.each(names, &System.delete_env/1)

      on_exit(fn ->
        for name <- names, do: System.put_env([{name, old[name]}])
        File.rm_rf!(home)
      end)

      %{home: home}
    end

    test "comes from the first source that is not blank", %{home: home} do
      key = &Sw4rm.LLM.Http.api_key(&1, "ANTHROPIC_API_KEY", ".anthropic", home)
      assert key.([]) == nil
      File.write!(Path.join(home, ".anthropic"), " from-file \r\nsecond line\n")
      System.put_env("ANTHROPIC_API_KEY", " ")
      assert key.([]) == "from-file"
      System.put_env("ANTHROPIC_API_KEY", "from-env\n")
      assert key.(api_key: "") == "from-env"
      assert key.(api_key: "option ") == "option"

      System.put_env("ANTHROPIC_DEFAULT_MODEL", "")
      assert {:ok, %{default_model: "claude-sonnet-5-6"}} = Anthropic.new()
    end

    test "the factory warns once that the default is a mock" do
      :persistent_term.erase({Factory, :warned_about_mock})

      make = fn opts ->
        capture_log(fn ->
          assert {:ok, {Mock, pid}} = Factory.create_llm_client(opts)
          Mock.stop(pid)
        end)
      end

      refute make.(client_type: "mock") =~ "made-up"
      assert make.([]) =~ "made-up"
      refute make.([]) =~ "made-up"
    end
  end

  describe "the rate limiter" do
    test "ends a wait with the documented error" do
      {:ok, limiter} = RateLimiter.start_link(name: nil, tokens_per_minute: 1000, max_wait_ms: 1)
      :ok = RateLimiter.acquire(limiter, 1000)
      client = %{client(Groq, 1) | rate_limiter: limiter}
      assert {:error, {:timeout, _}} = Groq.query("x", client: client)
    end

    test "refuses at once what can never fit" do
      {:ok, limiter} = RateLimiter.start_link(name: nil, tokens_per_minute: 1000)

      assert capture_log(fn ->
               assert {:error, :timeout} = RateLimiter.acquire(limiter, 1001)
             end) =~ "LLM_RATE_LIMIT_TOKENS_PER_MIN"

      assert :ok = RateLimiter.acquire(limiter, 1000)
    end

    test "starts with a bad setting" do
      old = System.get_env("LLM_RATE_LIMIT_TOKENS_PER_MIN")
      System.put_env("LLM_RATE_LIMIT_TOKENS_PER_MIN", "many")
      on_exit(fn -> System.put_env([{"LLM_RATE_LIMIT_TOKENS_PER_MIN", old}]) end)

      assert capture_log(fn ->
               {:ok, limiter} = RateLimiter.start_link(name: nil)
               assert RateLimiter.status(limiter).base_tpm == 250_000
             end) =~ "not a positive number"
    end
  end
end
