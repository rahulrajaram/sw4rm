use crate::proto::sw4rm::router::{
    router_service_server::{RouterService, RouterServiceServer},
    SendMessageRequest, SendMessageResponse,
    StreamRequest, StreamItem,
};
use crate::proto::sw4rm::common::MessageType;
use dashmap::DashMap;
use std::sync::Arc;
use std::sync::atomic::{AtomicI64, Ordering};
use std::time::{SystemTime, UNIX_EPOCH};
use tokio::sync::mpsc;
use tokio_stream::wrappers::UnboundedReceiverStream;
use tonic::{Request, Response, Status};
use tracing::{info, warn, debug};
use uuid::Uuid;

#[derive(Debug, Clone)]
pub struct MessageInfo {
    pub message_id: String,
    pub producer_id: String,
    pub message_type: i32,
    pub content_type: String,
    pub payload_size: usize,
    pub timestamp: u64,
    pub correlation_id: String,
    pub sequence_number: u64,
}

type AgentSender = mpsc::UnboundedSender<Result<StreamItem, Status>>;

#[derive(Debug)]
pub struct RouterServiceImpl {
    agent_senders: Arc<DashMap<String, AgentSender>>,
    message_log: Arc<DashMap<String, MessageInfo>>,
    next_seq: Arc<AtomicI64>,
}

impl RouterServiceImpl {
    pub fn new() -> Self {
        Self {
            agent_senders: Arc::new(DashMap::new()),
            message_log: Arc::new(DashMap::new()),
            next_seq: Arc::new(AtomicI64::new(1)),
        }
    }

    pub fn get_status(&self) -> serde_json::Value {
        let active_agents: Vec<String> = self.agent_senders.iter()
            .map(|entry| entry.key().clone())
            .collect();

        serde_json::json!({
            "active_agents": active_agents,
            "total_messages": self.message_log.len(),
            "active_streams": self.agent_senders.len(),
        })
    }

    /// Drop a closed subscription, unless the agent has subscribed again.
    fn forget(&self, agent_id: &str, closed: &AgentSender) {
        self.agent_senders
            .remove_if(agent_id, |_, current| current.same_channel(closed));
    }

    pub fn get_recent_messages(&self, limit: usize) -> Vec<MessageInfo> {
        let mut messages: Vec<MessageInfo> = self.message_log.iter()
            .map(|entry| entry.value().clone())
            .collect();
        
        messages.sort_by_key(|m| m.timestamp);
        messages.into_iter().rev().take(limit).collect()
    }
}

#[tonic::async_trait]
impl RouterService for RouterServiceImpl {
    async fn send_message(
        &self,
        request: Request<SendMessageRequest>,
    ) -> Result<Response<SendMessageResponse>, Status> {
        let req = request.into_inner();
        let envelope = req.msg.ok_or_else(|| Status::invalid_argument("Message envelope required"))?;
        
        let message_id = if envelope.message_id.is_empty() {
            Uuid::new_v4().to_string()
        } else {
            envelope.message_id.clone()
        };
        
        let producer_id = envelope.producer_id.clone();
        
        let current_time = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .unwrap()
            .as_secs();

        // Log the message
        let message_info = MessageInfo {
            message_id: message_id.clone(),
            producer_id: producer_id.clone(),
            message_type: envelope.message_type,
            content_type: envelope.content_type.clone(),
            payload_size: envelope.payload.len(),
            timestamp: current_time,
            correlation_id: envelope.correlation_id.clone(),
            sequence_number: envelope.sequence_number,
        };
        
        self.message_log.insert(message_id.clone(), message_info);

        // Handle ACK messages separately
        if envelope.message_type == MessageType::Acknowledgement as i32 {
            info!("Received ACK message {} from {}", message_id, producer_id);
            return Ok(Response::new(SendMessageResponse {
                accepted: true,
                reason: "ACK message accepted".to_string(),
            }));
        }

        // Route to all agents except sender
        let target_agents: Vec<String> = self.agent_senders.iter()
            .filter_map(|entry| {
                let agent_id = entry.key();
                if agent_id != &producer_id {
                    Some(agent_id.clone())
                } else {
                    None
                }
            })
            .collect();

        let mut delivered_count = 0;
        
        for agent_id in &target_agents {
            // Copied out of the map: the entry must not stay locked, or removing
            // it below would wait for itself.
            let Some(sender) = self.agent_senders.get(agent_id).map(|entry| entry.clone()) else {
                continue;
            };
            let stream_item = StreamItem {
                msg: Some(envelope.clone()),
                seq: self.next_seq.fetch_add(1, Ordering::Relaxed),
            };

            if sender.send(Ok(stream_item)).is_ok() {
                delivered_count += 1;
                debug!("Routed message {} to {}", message_id, agent_id);
            } else {
                warn!("Failed to route message {} to {}", message_id, agent_id);
                self.forget(agent_id, &sender);
            }
        }

        if delivered_count > 0 {
            info!("Message {} delivered to {} agents", message_id, delivered_count);
            Ok(Response::new(SendMessageResponse {
                accepted: true,
                reason: format!("Message delivered to {} recipients", delivered_count),
            }))
        } else {
            warn!("No recipients found for message {}", message_id);
            Ok(Response::new(SendMessageResponse {
                accepted: false,
                reason: "No recipients available".to_string(),
            }))
        }
    }

    type StreamIncomingStream = UnboundedReceiverStream<Result<StreamItem, Status>>;

    async fn stream_incoming(
        &self,
        request: Request<StreamRequest>,
    ) -> Result<Response<Self::StreamIncomingStream>, Status> {
        let req = request.into_inner();
        let agent_id = req.agent_id;

        info!("Starting message stream for agent: {}", agent_id);

        let (tx, rx) = mpsc::unbounded_channel();
        
        // Store the sender for this agent
        self.agent_senders.insert(agent_id.clone(), tx);

        // Create the stream
        let stream = UnboundedReceiverStream::new(rx);
        
        // Cleanup will happen automatically when the stream is dropped
        // The agent_senders entry is cleaned up in the stream event handlers above

        Ok(Response::new(stream))
    }

    /// The lightweight reference router does not retain pending rows. It
    /// exposes the ACK endpoint for wire compatibility, but reports that no
    /// delivery was recorded; use the Python router for lease/redelivery
    /// semantics.
    async fn ack_delivery(
        &self,
        _request: Request<crate::proto::sw4rm::router::DeliveryAckRequest>,
    ) -> Result<Response<crate::proto::sw4rm::router::DeliveryAckResponse>, Status> {
        Ok(Response::new(crate::proto::sw4rm::router::DeliveryAckResponse {
            recorded: false,
        }))
    }
}

pub fn create_service() -> RouterServiceServer<RouterServiceImpl> {
    RouterServiceServer::new(RouterServiceImpl::new())
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::proto::sw4rm::common::Envelope;
    use std::time::Duration;

    fn subscribe(agent_id: &str) -> Request<StreamRequest> {
        Request::new(StreamRequest {
            agent_id: agent_id.to_string(),
        })
    }

    fn message() -> Request<SendMessageRequest> {
        Request::new(SendMessageRequest {
            msg: Some(Envelope {
                producer_id: "sender".to_string(),
                message_type: MessageType::Data as i32,
                ..Default::default()
            }),
        })
    }

    #[test]
    fn sending_after_a_subscriber_disconnects_does_not_hang() {
        // A deadlock blocks its thread, so the send gets a thread of its own.
        let (done, finished) = std::sync::mpsc::channel();
        std::thread::spawn(move || {
            let runtime = tokio::runtime::Builder::new_current_thread().build().unwrap();
            runtime.block_on(async {
                let router = RouterServiceImpl::new();
                drop(router.stream_incoming(subscribe("gone")).await.unwrap());
                let _kept = router.stream_incoming(subscribe("kept")).await.unwrap();
                let sent = router.send_message(message()).await.unwrap().into_inner();
                let left = router.get_status()["active_agents"].clone();
                done.send((sent.accepted, left)).unwrap();
            });
        });
        let (accepted, left) = finished
            .recv_timeout(Duration::from_secs(5))
            .expect("the send must finish");
        assert!(accepted);
        assert_eq!(left, serde_json::json!(["kept"]));
    }

    #[tokio::test]
    async fn forgetting_a_closed_subscription_keeps_its_replacement() {
        let router = RouterServiceImpl::new();
        drop(router.stream_incoming(subscribe("agent")).await.unwrap());
        let closed = router.agent_senders.get("agent").unwrap().clone();
        let _new = router.stream_incoming(subscribe("agent")).await.unwrap();

        router.forget("agent", &closed);
        assert!(router.send_message(message()).await.unwrap().into_inner().accepted);
    }
}
