use crate::constants::message_type;
use crate::envelope::{EnvelopeBuilder, EnvelopeData};
use crate::proto::sw4rm::common::Envelope as ProtoEnvelope;
use crate::proto::sw4rm::router::router_service_client::RouterServiceClient;
use crate::proto::sw4rm::router::{
    DeliveryAckOutcome, DeliveryAckRequest, SendMessageRequest, StreamItem, StreamRequest,
};
use std::time::Duration;
use crate::transport::{self, check_size, Connection, DEFAULT_DEADLINE};
use crate::{Error, Result};
use async_trait::async_trait;
use std::pin::Pin;
use tokio_stream::Stream;
use tonic::transport::Channel;
use tracing::{debug, error, info, warn};

/// Response from sending a message
#[derive(Debug, Clone)]
pub struct SendResult {
    pub accepted: bool,
    pub reason: String,
}

/// A streamed message together with the router's pending delivery sequence.
///
/// The sequence is required by [`RouterClient::ack_delivery`] to release the
/// pending row. Use [`RouterClient::stream_incoming`] when ACK tracking is not
/// needed and only the decoded envelope is required.
#[derive(Debug, Clone)]
pub struct IncomingMessage {
    pub envelope: EnvelopeData,
    pub seq: i64,
}

/// Result returned by the router after recording a delivery acknowledgement.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct DeliveryAckResult {
    /// False means that the sequence was already acknowledged or expired.
    pub recorded: bool,
}

/// Minimal trait abstraction to allow testing and decouple ACK logic from the concrete client
#[async_trait]
pub trait RouterLike: Send + Sync {
    async fn route_send(&mut self, envelope: &EnvelopeData) -> Result<SendResult>;
}

/// Client for interacting with the SW4RM Router service
#[derive(Debug, Clone)]
pub struct RouterClient {
    client: RouterServiceClient<Connection>,
    endpoint: String,
}

impl RouterClient {
    /// Connect to the router service.
    ///
    /// Each call has 30 seconds to finish and then returns [`Error::Timeout`].
    pub async fn new(endpoint: &str) -> Result<Self> {
        Self::with_timeout(endpoint, DEFAULT_DEADLINE).await
    }

    /// Connect with another time limit for each call. `Duration::MAX` means none.
    /// Streams have no time limit.
    pub async fn with_timeout(endpoint: &str, timeout: Duration) -> Result<Self> {
        let connection = transport::connect("router", endpoint, timeout).await?;
        Ok(Self {
            client: RouterServiceClient::new(connection),
            endpoint: endpoint.to_string(),
        })
    }

    /// Create a router client with an existing channel (for testing)
    pub fn with_channel(channel: Channel, endpoint: String) -> Self {
        Self {
            client: RouterServiceClient::new(transport::with_default_deadline(channel)),
            endpoint,
        }
    }

    /// Send a message through the router.
    ///
    /// `accepted` means that the router queued it for at least one agent. Only an
    /// ACK from the receiving agent shows that the message was handled. A message
    /// over 4 MiB is [`Error::OversizePayload`] and is not sent.
    pub async fn send_message(&mut self, envelope: &EnvelopeData) -> Result<SendResult> {
        debug!(
            "Sending message {} from {} (type: {})",
            envelope.message_id, envelope.producer_id, envelope.message_type
        );

        let proto_envelope = ProtoEnvelope::from(envelope);

        let message = SendMessageRequest {
            msg: Some(proto_envelope),
        };
        check_size(&message)?;
        let request = tonic::Request::new(message);

        match self.client.send_message(request).await {
            Ok(response) => {
                let inner = response.into_inner();
                let result = SendResult {
                    accepted: inner.accepted,
                    reason: inner.reason.clone(),
                };

                if inner.accepted {
                    debug!("Message {} accepted by router", envelope.message_id);
                } else {
                    warn!(
                        "Message {} rejected by router: {}",
                        envelope.message_id, inner.reason
                    );
                }

                Ok(result)
            }
            Err(status) => {
                error!("Failed to send message {}: {}", envelope.message_id, status);
                Err(Error::from(status))
            }
        }
    }

    /// Stream incoming messages for an agent.
    ///
    /// Every agent gets every message: skip those whose JSON payload names another
    /// agent in `to`. The stream ends when the router stops or when another stream
    /// for the same agent ID replaces it. Connect again to go on.
    pub async fn stream_incoming(
        &mut self,
        agent_id: &str,
    ) -> Result<Pin<Box<dyn Stream<Item = Result<EnvelopeData>> + Send>>> {
        let stream = self.stream_incoming_with_seq(agent_id).await?;
        let mapped_stream =
            tokio_stream::StreamExt::map(stream, |result| result.map(|incoming| incoming.envelope));
        Ok(Box::pin(mapped_stream))
    }

    /// Stream incoming messages and preserve each delivery sequence.
    ///
    /// The sequence is stable across redelivery and must be passed to
    /// [`Self::ack_delivery`] after the consumer has processed the envelope.
    pub async fn stream_incoming_with_seq(
        &mut self,
        agent_id: &str,
    ) -> Result<Pin<Box<dyn Stream<Item = Result<IncomingMessage>> + Send>>> {
        info!("Starting message stream for agent: {}", agent_id);

        let request = tonic::Request::new(StreamRequest {
            agent_id: agent_id.to_string(),
        });

        let response = self.client.stream_incoming(request).await.map_err(|e| {
            error!("Failed to start stream for agent {}: {}", agent_id, e);
            Error::from(e)
        })?;

        let stream = response.into_inner();
        debug!("Message stream established for agent: {}", agent_id);

        // A broken stream gives nothing useful after its first error.
        let messages = futures::stream::unfold(Some(stream), |open| async move {
            let mut stream = open?;
            Some(match tokio_stream::StreamExt::next(&mut stream).await? {
                Ok(StreamItem { msg: None, .. }) => {
                    error!("Received stream item without envelope");
                    let error = Error::Protocol("Missing envelope in stream item".to_string());
                    (Err(error), Some(stream))
                }
                // The wire-decoded stream state is kept; forcing RECEIVED here
                // discarded the sender's lifecycle state (R9).
                Ok(StreamItem {
                    msg: Some(envelope),
                    seq,
                }) => {
                    debug!("Received message {} for agent", envelope.message_id);
                    let envelope = EnvelopeData::from(envelope);
                    (Ok(IncomingMessage { envelope, seq }), Some(stream))
                }
                Err(status) => {
                    warn!("Stream error: {}", status);
                    (Err(Error::from(status)), None)
                }
            })
        });

        Ok(Box::pin(messages))
    }

    /// Acknowledge a streamed delivery by its router sequence.
    ///
    /// Set `permanent_failure` when the consumer will never process the
    /// message. The router returns `recorded = false` for an unknown,
    /// already acknowledged, or expired sequence.
    pub async fn ack_delivery(
        &mut self,
        agent_id: &str,
        seq: i64,
        message_id: &str,
        permanent_failure: bool,
    ) -> Result<DeliveryAckResult> {
        let outcome = if permanent_failure {
            DeliveryAckOutcome::PermanentFailure
        } else {
            DeliveryAckOutcome::Delivered
        };
        let request = tonic::Request::new(DeliveryAckRequest {
            agent_id: agent_id.to_string(),
            seq,
            message_id: message_id.to_string(),
            outcome: outcome as i32,
        });

        let response = self.client.ack_delivery(request).await.map_err(|status| {
            error!(
                "Failed to acknowledge delivery seq {} for agent {}: {}",
                seq, agent_id, status
            );
            Error::from(status)
        })?;

        Ok(DeliveryAckResult {
            recorded: response.into_inner().recorded,
        })
    }

    /// Acknowledge successful processing with no optional message ID.
    pub async fn ack_delivered(&mut self, agent_id: &str, seq: i64) -> Result<DeliveryAckResult> {
        self.ack_delivery(agent_id, seq, "", false).await
    }

    /// Release a delivery that the consumer cannot process permanently.
    pub async fn ack_permanent_failure(
        &mut self,
        agent_id: &str,
        seq: i64,
        message_id: &str,
    ) -> Result<DeliveryAckResult> {
        self.ack_delivery(agent_id, seq, message_id, true).await
    }

    /// Get the endpoint this client is connected to
    pub fn endpoint(&self) -> &str {
        &self.endpoint
    }

    /// Check whether the router answers.
    ///
    /// Only a router from before 0.7.0 is sent a message for this, a HEARTBEAT.
    pub async fn health_check(&mut self) -> Result<bool> {
        debug!("Performing health check for router client");
        // No delivery has this number, so nothing is released.
        match self.ack_delivery("health-check", -1, "", false).await {
            // An older router does not know the call. Neither does another service.
            Err(Error::Status(status)) if status.code() == tonic::Code::Unimplemented => {
                let ping = EnvelopeBuilder::new("health-check".into(), message_type::HEARTBEAT)
                    .with_json_payload(&serde_json::json!({"ping": "health-check"}))?
                    .build();
                is_answer(self.send_message(&ping).await.map(|_| ()))
            }
            result => is_answer(result.map(|_| ())),
        }
    }
}

/// Whether a router gave this result. It can answer with a refusal.
fn is_answer(result: Result<()>) -> Result<bool> {
    match result {
        Ok(()) => Ok(true),
        Err(Error::Status(status)) => Ok(matches!(
            status.code(),
            tonic::Code::NotFound | tonic::Code::InvalidArgument
        )),
        Err(error) => Err(error),
    }
}

#[async_trait]
impl RouterLike for RouterClient {
    async fn route_send(&mut self, envelope: &EnvelopeData) -> Result<SendResult> {
        Self::send_message(self, envelope).await
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::constants;
    use crate::envelope::EnvelopeBuilder;

    #[tokio::test(flavor = "current_thread")]
    async fn test_router_client_creation() {
        let endpoint = "http://localhost:50052";
        let channel = tonic::transport::Endpoint::from_static("http://localhost:50052").connect_lazy();
        let client = RouterClient::with_channel(channel, endpoint.to_string());

        assert_eq!(client.endpoint(), endpoint);
    }

    #[test]
    fn test_envelope_conversion() {
        let envelope =
            EnvelopeBuilder::new("test-producer".to_string(), constants::message_type::DATA)
                .with_payload(b"test data".to_vec())
                .build();

        // Test conversion to proto format
        let proto_envelope = ProtoEnvelope {
            message_id: envelope.message_id.clone(),
            idempotency_token: envelope.idempotency_token.clone(),
            producer_id: envelope.producer_id.clone(),
            correlation_id: envelope.correlation_id.clone(),
            sequence_number: envelope.sequence_number,
            retry_count: envelope.retry_count,
            message_type: envelope.message_type,
            content_type: envelope.content_type.clone(),
            content_length: envelope.content_length,
            repo_id: envelope.repo_id.clone(),
            worktree_id: envelope.worktree_id.clone(),
            hlc_timestamp: envelope.hlc_timestamp.clone(),
            ttl_ms: envelope.ttl_ms,
            timestamp: None,
            payload: envelope.payload.clone(),
            state: 0,
            parent_correlation_id: String::new(),
        };

        assert_eq!(proto_envelope.producer_id, "test-producer");
        assert_eq!(proto_envelope.message_type, constants::message_type::DATA);
        assert_eq!(proto_envelope.payload, b"test data");
    }

    #[test]
    fn test_send_result() {
        let result = SendResult {
            accepted: true,
            reason: "Message accepted".to_string(),
        };

        assert!(result.accepted);
        assert_eq!(result.reason, "Message accepted");
    }
}
