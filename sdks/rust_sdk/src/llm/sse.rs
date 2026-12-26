//! Server-sent event streams, as both HTTP providers use them.

use std::pin::Pin;

use bytes::Bytes;
use futures::StreamExt;
use tokio_stream::Stream;

use super::client::{LlmError, LlmResult};
use super::rate_limiter;

/// What one event means to the caller.
pub(crate) enum Event {
    Text(String),
    /// The last text, and why the model stopped.
    LastText(String, String),
    /// Why the model stopped, for example `max_tokens`.
    Stopped(String),
    /// The provider finished the answer.
    End,
    Failed(LlmError),
    Other,
}

struct State<S> {
    bytes: Pin<Box<S>>,
    buffer: Vec<u8>,
    stopped: Option<String>,
    has_text: bool,
    finished: bool,
}

/// The text of an answer. `read` interprets the data of one event.
///
/// The stream ends without an error only if the provider said that the answer
/// is finished. After an error it yields nothing more.
pub(crate) fn text_stream<S>(
    bytes: S,
    provider: &'static str,
    read: fn(&str) -> Event,
) -> impl Stream<Item = LlmResult<String>> + Send
where
    S: futures::Stream<Item = reqwest::Result<Bytes>> + Send + 'static,
{
    let state = State {
        bytes: Box::pin(bytes),
        buffer: Vec::new(),
        stopped: None,
        has_text: false,
        finished: false,
    };
    futures::stream::unfold(state, move |mut state| async move {
        if state.finished {
            return None;
        }
        loop {
            // Whole lines only: a chunk can end inside a character.
            let line = match state.buffer.iter().position(|byte| *byte == b'\n') {
                Some(end) => state.buffer.drain(..=end).collect::<Vec<u8>>(),
                None => match state.bytes.next().await {
                    Some(Ok(chunk)) => {
                        state.buffer.extend_from_slice(&chunk);
                        continue;
                    }
                    Some(Err(error)) => {
                        state.finished = true;
                        let error = super::groq::map_reqwest_error(error, provider);
                        return Some((Err(error), state));
                    }
                    None if !state.buffer.is_empty() => std::mem::take(&mut state.buffer),
                    None => {
                        state.finished = true;
                        return end(&state, provider).map(|error| (Err(error), state));
                    }
                },
            };
            let line = String::from_utf8_lossy(&line);
            let Some(data) = line.trim_end().strip_prefix("data:") else {
                continue;
            };
            let event = match read(data.trim_start()) {
                Event::LastText(text, reason) => {
                    state.stopped = Some(reason);
                    Event::Text(text)
                }
                event => event,
            };
            match event {
                Event::Text(text) if !text.is_empty() => {
                    state.has_text |= !text.trim().is_empty();
                    return Some((Ok(text), state));
                }
                Event::Stopped(reason) => state.stopped = Some(reason),
                Event::End => {
                    state.finished = true;
                    state.stopped.get_or_insert_with(String::new);
                    return end(&state, provider).map(|error| (Err(error), state));
                }
                Event::Failed(error) => {
                    state.finished = true;
                    return Some((Err(error), state));
                }
                Event::Text(_) | Event::LastText(..) | Event::Other => {}
            }
        }
    })
}

/// The error to report at the end of the stream, if any.
fn end<S>(state: &State<S>, provider: &str) -> Option<LlmError> {
    match state.stopped.as_deref() {
        None => Some(LlmError::Http(format!(
            "{provider} stream ended before the answer was complete"
        ))),
        Some(reason) if !state.has_text && is_token_limit(reason) => Some(no_text(provider)),
        Some(_) => {
            rate_limiter::record_success();
            None
        }
    }
}

/// Whether the model stopped because it used all of `max_tokens`.
pub(crate) fn is_token_limit(reason: &str) -> bool {
    matches!(reason, "max_tokens" | "length")
}

/// The model spent all of its tokens, for example on thinking.
pub(crate) fn no_text(provider: &str) -> LlmError {
    LlmError::Api(format!(
        "{provider} used all of max_tokens without giving any text; raise max_tokens"
    ))
}
