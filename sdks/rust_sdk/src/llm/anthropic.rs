// Copyright 2025 Rahul Rajaram
//
// Licensed under the Apache License, Version 2.0 (the "License");
// you may not use this file except in compliance with the License.
// You may obtain a copy of the License at
//
//     http://www.apache.org/licenses/LICENSE-2.0
//
// Unless required by applicable law or agreed to in writing, software
// distributed under the License is distributed on an "AS IS" BASIS,
// WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
// See the License for the specific language governing permissions and
// limitations under the License.

//! Anthropic LLM client for SW4RM agents.
//!
//! Thin wrapper around the Anthropic Messages API. Uses `reqwest` directly
//! instead of a vendor SDK crate. Handles the system-message normalization
//! (Anthropic uses a top-level `system` param, not an in-band system message).
//!
//! # Credential resolution (in order)
//!
//! 1. `api_key` constructor parameter
//! 2. `ANTHROPIC_API_KEY` environment variable
//! 3. `~/.anthropic` file (plain text, one line)
//!
//! # Environment variables
//!
//! | Variable | Default | Description |
//! |----------|---------|-------------|
//! | `ANTHROPIC_API_KEY` | - | API key |
//! | `ANTHROPIC_DEFAULT_MODEL` | `claude-sonnet-5-6` | Default model |

use std::collections::HashMap;
use std::pin::Pin;

use async_trait::async_trait;
use reqwest::Client;
use serde_json::json;
use tokio_stream::Stream;

use super::client::{env_setting, LlmClient, LlmError, LlmResponse, LlmResult};
use super::groq::{estimate_tokens, http_client, map_http_status, map_reqwest_error, resolve_api_key};
use super::rate_limiter;
use super::sse::{self, Event};

/// Base URL for the Anthropic Messages API.
const ANTHROPIC_API_URL: &str = "https://api.anthropic.com/v1/messages";

/// Required API version header value.
const ANTHROPIC_VERSION: &str = "2023-06-01";

/// Default model when no override is provided.
const DEFAULT_MODEL: &str = "claude-sonnet-5-6";

/// LLM client for the Anthropic Claude API.
///
/// Uses the Messages API directly via `reqwest`. Credentials are resolved
/// from the constructor parameter, the `ANTHROPIC_API_KEY` environment
/// variable, or the `~/.anthropic` file (in that order).
///
/// # Examples
///
/// ```rust,no_run
/// use sw4rm_sdk::llm::AnthropicClient;
/// use sw4rm_sdk::llm::{LlmClient};
///
/// # async fn example() -> Result<(), Box<dyn std::error::Error>> {
/// let client = AnthropicClient::new(None, None, None)?;
/// let response = client.query(
///     "What is the meaning of life?",
///     Some("You are a thoughtful philosopher."),
///     16_000,
///     f64::NAN,
///     None,
/// ).await?;
/// println!("{}", response.content);
/// # Ok(())
/// # }
/// ```
#[derive(Clone)]
pub struct AnthropicClient {
    api_key: String,
    default_model: String,
    http_client: Client,
    pub(super) url: String,
}

/// The API key is left out.
impl std::fmt::Debug for AnthropicClient {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("AnthropicClient")
            .field("default_model", &self.default_model)
            .field("url", &self.url)
            .finish_non_exhaustive()
    }
}

impl AnthropicClient {
    /// Create a new Anthropic client.
    ///
    /// # Arguments
    ///
    /// * `api_key` - Explicit API key. Falls back to `ANTHROPIC_API_KEY` env var,
    ///   then `~/.anthropic` file.
    /// * `default_model` - Default model name. Falls back to
    ///   `ANTHROPIC_DEFAULT_MODEL` env var, then `"claude-sonnet-5-6"`.
    /// * `timeout_secs` - HTTP request timeout in seconds. Defaults to 300.
    ///
    /// # Errors
    ///
    /// Returns [`LlmError::Authentication`] if no API key can be resolved.
    pub fn new(
        api_key: Option<&str>,
        default_model: Option<&str>,
        timeout_secs: Option<u64>,
    ) -> LlmResult<Self> {
        let resolved_model = default_model
            .map(String::from)
            .or_else(|| env_setting("ANTHROPIC_DEFAULT_MODEL"))
            .unwrap_or_else(|| DEFAULT_MODEL.to_string());

        let resolved_key = resolve_api_key(api_key, "ANTHROPIC_API_KEY", ".anthropic")?;

        let timeout = timeout_secs.unwrap_or(300);
        let http_client = http_client(timeout)?;

        tracing::info!(model = %resolved_model, "Initialized Anthropic LLM client");

        Ok(Self {
            api_key: resolved_key,
            default_model: resolved_model,
            http_client,
            url: ANTHROPIC_API_URL.to_string(),
        })
    }

    /// Build the request body for the Anthropic Messages API.
    fn build_request_body(
        &self,
        prompt: &str,
        system_prompt: Option<&str>,
        max_tokens: u32,
        temperature: f64,
        model: &str,
        stream: bool,
    ) -> serde_json::Value {
        let mut body = json!({
            "model": model,
            "messages": [{"role": "user", "content": prompt}],
            "max_tokens": max_tokens,
        });
        if !temperature.is_nan() {
            body["temperature"] = json!(temperature);
        }

        if let Some(sys) = system_prompt {
            body["system"] = json!(sys);
        }
        if stream {
            body["stream"] = json!(true);
        }

        body
    }

    /// Add Anthropic-specific headers to a request builder.
    fn add_headers(&self, builder: reqwest::RequestBuilder) -> reqwest::RequestBuilder {
        builder
            .header("x-api-key", &self.api_key)
            .header("anthropic-version", ANTHROPIC_VERSION)
            .header("content-type", "application/json")
    }
}

#[async_trait]
impl LlmClient for AnthropicClient {
    async fn query(
        &self,
        prompt: &str,
        system_prompt: Option<&str>,
        max_tokens: u32,
        temperature: f64,
        model_override: Option<&str>,
    ) -> LlmResult<LlmResponse> {
        let use_model = model_override.unwrap_or(&self.default_model);
        let estimated = estimate_tokens(prompt, system_prompt);
        rate_limiter::acquire(estimated).await?;

        let body = self.build_request_body(
            prompt,
            system_prompt,
            max_tokens,
            temperature,
            use_model,
            false,
        );

        let request = self.add_headers(self.http_client.post(&self.url));

        let response = request
            .json(&body)
            .send()
            .await
            .map_err(|e| map_reqwest_error(e, "Anthropic"))?;

        let status = response.status();

        if !status.is_success() {
            let body_text = response.text().await.unwrap_or_default();
            return Err(status_error(status.as_u16(), &body_text));
        }

        rate_limiter::record_success();

        let resp_json: serde_json::Value = response.json().await.map_err(|e| {
            LlmError::Serialization(format!("Failed to parse Anthropic response: {}", e))
        })?;

        parse_anthropic_response(&resp_json, use_model)
    }

    async fn stream_query(
        &self,
        prompt: &str,
        system_prompt: Option<&str>,
        max_tokens: u32,
        temperature: f64,
        model_override: Option<&str>,
    ) -> LlmResult<Pin<Box<dyn Stream<Item = LlmResult<String>> + Send>>> {
        let use_model = model_override.unwrap_or(&self.default_model);
        let estimated = estimate_tokens(prompt, system_prompt);
        rate_limiter::acquire(estimated).await?;

        let body = self.build_request_body(
            prompt,
            system_prompt,
            max_tokens,
            temperature,
            use_model,
            true,
        );

        let request = self.add_headers(self.http_client.post(&self.url));

        let response = request
            .json(&body)
            .send()
            .await
            .map_err(|e| map_reqwest_error(e, "Anthropic"))?;

        let status = response.status();
        if !status.is_success() {
            let body_text = response.text().await.unwrap_or_default();
            return Err(status_error(status.as_u16(), &body_text));
        }

        let byte_stream = response.bytes_stream();
        let stream = sse::text_stream(byte_stream, "Anthropic", read_event);

        Ok(Box::pin(stream))
    }
}

fn status_error(status: u16, body: &str) -> LlmError {
    let lower = body.to_lowercase();
    if lower.contains("credit balance") || lower.contains("billing") {
        return LlmError::Authentication(format!("Anthropic billing error: {body}"));
    }
    map_http_status(status, body, "Anthropic")
}

/// Parse an Anthropic Messages API response JSON.
///
/// Extracts text from content blocks and maps usage fields.
fn parse_anthropic_response(
    resp: &serde_json::Value,
    fallback_model: &str,
) -> LlmResult<LlmResponse> {
    // Extract text from content blocks
    let mut text_parts = Vec::new();
    if let Some(content) = resp.get("content").and_then(|v| v.as_array()) {
        // A thinking model sends its thoughts as blocks of another type.
        for block in content.iter().filter(|block| block["type"] == "text") {
            if let Some(text) = block.get("text").and_then(|v| v.as_str()) {
                text_parts.push(text.to_string());
            }
        }
    }
    let content = text_parts.join("").trim().to_string();

    let stop_reason = resp.get("stop_reason").and_then(|v| v.as_str());
    if content.is_empty() && stop_reason.is_some_and(sse::is_token_limit) {
        return Err(sse::no_text("Anthropic"));
    }

    let model = resp
        .get("model")
        .and_then(|v| v.as_str())
        .unwrap_or(fallback_model)
        .to_string();

    let mut usage = HashMap::new();
    if let Some(u) = resp.get("usage") {
        let input = u
            .get("input_tokens")
            .and_then(|v| v.as_u64())
            .unwrap_or(0);
        let output = u
            .get("output_tokens")
            .and_then(|v| v.as_u64())
            .unwrap_or(0);
        usage.insert("input_tokens".to_string(), input);
        usage.insert("output_tokens".to_string(), output);
        usage.insert("total_tokens".to_string(), input + output);
    }

    Ok(LlmResponse {
        content,
        model,
        usage,
        metadata: stop_reason
            .map(|reason| ("stop_reason".to_string(), json!(reason)))
            .into_iter()
            .collect(),
    })
}

/// Interpret one event of an Anthropic stream.
///
/// Only `text_delta` is part of the answer: a thinking model also sends its
/// thoughts as deltas.
fn read_event(data: &str) -> Event {
    let Ok(json) = serde_json::from_str::<serde_json::Value>(data) else {
        return Event::Failed(LlmError::Serialization(
            "Anthropic sent an event that is not JSON".to_string(),
        ));
    };
    let text = |pointer: &str| json.pointer(pointer).and_then(|v| v.as_str());
    match text("/type") {
        Some("content_block_delta") if text("/delta/type") == Some("text_delta") => {
            Event::Text(text("/delta/text").unwrap_or_default().to_string())
        }
        Some("message_delta") => match text("/delta/stop_reason") {
            Some(reason) => Event::Stopped(reason.to_string()),
            None => Event::Other,
        },
        Some("message_stop") => Event::End,
        Some("error") => Event::Failed(LlmError::Api(format!(
            "Anthropic stream error: {}",
            json["error"]
        ))),
        _ => Event::Other,
    }
}
