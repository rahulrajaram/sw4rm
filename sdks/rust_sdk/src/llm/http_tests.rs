//! The HTTP LLM clients against local servers. No request leaves the machine.

use std::sync::{Arc, Mutex};
use super::{AnthropicClient, GroqClient, LlmClient, LlmError};
use tokio::io::{AsyncReadExt, AsyncWriteExt};
use tokio::net::TcpListener;
use tokio_stream::StreamExt;

const KEY: &str = "test-key-marker";

/// Gives every request the same answer, then closes the connection.
struct Stub {
    url: String,
    requests: Arc<Mutex<Vec<String>>>,
}

impl Stub {
    async fn start(answer: impl Into<Vec<u8>>) -> Self {
        let answer = answer.into();
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let url = format!("http://{}/v1", listener.local_addr().unwrap());
        let requests = Arc::new(Mutex::new(Vec::new()));
        let seen = Arc::clone(&requests);
        tokio::spawn(async move {
            loop {
                let (mut socket, _) = listener.accept().await.unwrap();
                let mut request = Vec::new();
                while !is_complete(&request) {
                    if socket.read_buf(&mut request).await.unwrap() == 0 {
                        break;
                    }
                }
                seen.lock()
                    .unwrap()
                    .push(String::from_utf8_lossy(&request).into_owned());
                // One byte per write, so that characters arrive in pieces.
                socket.set_nodelay(true).unwrap();
                for byte in &answer {
                    socket.write_all(&[*byte]).await.unwrap();
                }
                socket.shutdown().await.unwrap();
            }
        });
        Self { url, requests }
    }

    fn requests(&self) -> Vec<String> {
        self.requests.lock().unwrap().clone()
    }

    fn body(&self) -> serde_json::Value {
        let request = self.requests().remove(0);
        serde_json::from_str(request.split_once("\r\n\r\n").unwrap().1).unwrap()
    }
}

fn is_complete(request: &[u8]) -> bool {
    let text = String::from_utf8_lossy(request).to_lowercase();
    let Some((head, body)) = text.split_once("\r\n\r\n") else {
        return false;
    };
    let length = head.split("content-length: ").nth(1).unwrap_or("0");
    body.len() >= length.lines().next().unwrap().parse().unwrap()
}

fn answer(status: &str, body: &str) -> String {
    format!("HTTP/1.1 {status}\r\nconnection: close\r\n\r\n{body}")
}

fn events(events: &[&str]) -> String {
    let body: String = events.iter().map(|e| format!("data: {e}\n\n")).collect();
    answer("200 OK\r\ncontent-type: text/event-stream", &body)
}

fn anthropic(stub: &Stub) -> Box<dyn LlmClient> {
    let mut client = AnthropicClient::new(Some(KEY), Some("model"), None).unwrap();
    client.url = stub.url.clone();
    Box::new(client)
}

fn groq(stub: &Stub) -> Box<dyn LlmClient> {
    let mut client = GroqClient::new(Some(KEY), Some("model"), None).unwrap();
    client.url = stub.url.clone();
    Box::new(client)
}

const PROVIDERS: [fn(&Stub) -> Box<dyn LlmClient>; 2] = [anthropic, groq];

async fn ask(client: &dyn LlmClient) -> Result<String, LlmError> {
    let answer = client
        .query("prompt", None, 100, f64::NAN, None)
        .await?;
    Ok(answer.content)
}

/// The text of a streamed answer, and the error that ended it.
async fn stream(client: &dyn LlmClient) -> (String, Option<LlmError>) {
    let mut stream = client
        .stream_query("prompt", None, 100, f64::NAN, None)
        .await
        .unwrap();
    let (mut text, mut error) = (String::new(), None);
    while let Some(chunk) = stream.next().await {
        assert!(error.is_none(), "nothing may follow an error");
        match chunk {
            Ok(chunk) => text += &chunk,
            Err(e) => error = Some(e),
        }
    }
    (text, error)
}

#[tokio::test]
async fn a_redirect_is_an_error_and_is_not_followed() {
    for provider in PROVIDERS {
        let other = Stub::start(answer("200 OK", "{}")).await;
        let redirect = format!("307 Temporary Redirect\r\nlocation: {}", other.url);
        let stub = Stub::start(answer(&redirect, "")).await;
        let client = provider(&stub);

        let error = ask(&*client).await.unwrap_err().to_string();
        assert!(error.contains("redirect (307)"), "{error}");
        let streamed = client
            .stream_query("prompt", None, 100, f64::NAN, None)
            .await;
        assert!(matches!(streamed, Err(LlmError::Api(_))));
        assert_eq!(stub.requests().len(), 2);
        assert!(other.requests().is_empty());
    }
}

#[test]
fn debug_output_does_not_show_a_key() {
    let shown = [
        format!("{:?}", AnthropicClient::new(Some(KEY), None, None).unwrap()),
        format!("{:?}", GroqClient::new(Some(KEY), None, None).unwrap()),
        format!("{:?}", crate::SecretValue::new(KEY).unwrap()),
    ];
    for text in shown {
        assert!(!text.contains(KEY), "{text}");
    }
}

#[tokio::test]
async fn a_request_names_the_temperature_only_when_it_is_set() {
    let reply = r#"{"content":[{"type":"text","text":"a"}],"choices":[{"message":{"content":"a"}}]}"#;
    for provider in PROVIDERS {
        let stub = Stub::start(answer("200 OK", reply)).await;
        ask(&*provider(&stub)).await.unwrap();
        let body = stub.body();
        assert!(body.get("temperature").is_none(), "{body}");
        assert_eq!(body["max_tokens"], 100);

        let stub = Stub::start(answer("200 OK", reply)).await;
        let client = provider(&stub);
        client.query("p", None, 10, 0.5, None).await.unwrap();
        assert_eq!(stub.body()["temperature"], 0.5);
    }
}

#[tokio::test]
async fn an_answer_leaves_out_the_thinking() {
    let reply = r#"{"content":[{"type":"thinking","thinking":"t","text":"t"},{"type":"text","text":"yes"}],"stop_reason":"end_turn"}"#;
    let stub = Stub::start(answer("200 OK", reply)).await;
    assert_eq!(ask(&*anthropic(&stub)).await.unwrap(), "yes");

    let stub = Stub::start(events(&[
        r#"{"type":"content_block_delta","delta":{"type":"thinking_delta","thinking":"t","text":"t"}}"#,
        r#"{"type":"content_block_delta","delta":{"type":"text_delta","text":"yes"}}"#,
        r#"{"type":"message_stop"}"#,
    ]))
    .await;
    let (text, error) = stream(&*anthropic(&stub)).await;
    assert_eq!((text.as_str(), error.is_none()), ("yes", true));
}

#[tokio::test]
async fn an_answer_that_ends_before_any_text_is_an_error() {
    let reply = r#"{"content":[],"stop_reason":"max_tokens","choices":[{"message":{"content":""},"finish_reason":"length"}]}"#;
    let ends = [
        events(&[
            r#"{"type":"content_block_delta","delta":{"type":"text_delta","text":"\n"}}"#,
            r#"{"type":"message_delta","delta":{"stop_reason":"max_tokens"}}"#,
            r#"{"type":"message_stop"}"#,
        ]),
        events(&[
            r#"{"choices":[{"delta":{"content":"\n"}}]}"#,
            r#"{"choices":[{"delta":{},"finish_reason":"length"}]}"#,
            "[DONE]",
        ]),
    ];
    for (provider, end) in PROVIDERS.into_iter().zip(ends) {
        let stub = Stub::start(answer("200 OK", reply)).await;
        let error = ask(&*provider(&stub)).await.unwrap_err().to_string();
        assert!(error.contains("max_tokens"), "{error}");

        let stub = Stub::start(end).await;
        let (_, error) = stream(&*provider(&stub)).await;
        assert!(error.unwrap().to_string().contains("max_tokens"));
    }
}

#[tokio::test]
async fn a_stream_is_complete_or_an_error() {
    const ANTHROPIC: &str =
        r#"{"type":"content_block_delta","delta":{"type":"text_delta","text":"né🙂"}}"#;
    const GROQ: &str = r#"{"choices":[{"delta":{"content":"né🙂"}}]}"#;
    let cases = [
        (PROVIDERS[0], ANTHROPIC, r#"{"type":"message_stop"}"#),
        (PROVIDERS[1], GROQ, "[DONE]"),
    ];
    for (provider, text, end) in cases {
        let stub = Stub::start(events(&[text, end])).await;
        let (got, error) = stream(&*provider(&stub)).await;
        assert_eq!((got.as_str(), error.is_none()), ("né🙂", true));

        let failure = r#"{"type":"error","error":{"message":"overloaded"}}"#;
        for (events_sent, expected) in [
            (events(&[text]), "ended before"),
            (events(&[text, failure]), "overloaded"),
        ] {
            let stub = Stub::start(events_sent).await;
            let (got, error) = stream(&*provider(&stub)).await;
            assert_eq!(got, "né🙂");
            let error = error.expect("a cut stream is an error").to_string();
            assert!(error.contains(expected), "{error}");
        }
    }
}

#[tokio::test]
async fn the_last_text_can_come_with_the_stop_reason() {
    let last = |text, reason| {
        let choice = serde_json::json!({"delta": {"content": text}, "finish_reason": reason});
        events(&[&serde_json::json!({"choices": [choice]}).to_string()])
    };
    let stub = Stub::start(last("yes", "stop")).await;
    let (text, error) = stream(&*groq(&stub)).await;
    assert_eq!((text.as_str(), error.is_none()), ("yes", true));

    let stub = Stub::start(last(" ", "length")).await;
    let (_, error) = stream(&*groq(&stub)).await;
    assert!(error.unwrap().to_string().contains("max_tokens"));
}

#[tokio::test]
async fn a_prompt_that_is_too_long_has_its_own_error() {
    let body = r#"{"error":{"message":"prompt is too long: 210000 tokens > 200000 maximum"}}"#;
    let stub = Stub::start(answer("400 Bad Request", body)).await;
    let error = ask(&*anthropic(&stub)).await.unwrap_err();
    assert!(matches!(error, LlmError::ContextLength(_)), "{error}");
}

#[tokio::test]
async fn a_request_over_the_whole_budget_is_refused_without_waiting() {
    let stub = Stub::start(answer("200 OK", "{}")).await;
    let prompt = "x".repeat(8_000_000);
    let error = anthropic(&stub)
        .query(&prompt, None, 10, f64::NAN, None)
        .await
        .unwrap_err();
    assert!(matches!(error, LlmError::RateLimit(_)), "{error}");
}
