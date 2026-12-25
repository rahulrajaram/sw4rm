//! Reference router. It keeps everything in memory.
//!
//! Each agent has a queue from the moment it first opens a stream. A message leaves
//! the queue when the agent acknowledges its delivery. Until then it is delivered
//! again on the agent's next stream, or when the delivery lease ends.

use crate::proto::sw4rm::common::{Ack, AckStage, Envelope, ErrorCode, MessageType};
use crate::proto::sw4rm::router::{
    router_service_server::{RouterService, RouterServiceServer},
    DeliveryAckOutcome, DeliveryAckRequest, DeliveryAckResponse, SendMessageRequest,
    SendMessageResponse, StreamItem, StreamRequest,
};
use prost::Message;
use std::collections::{BTreeMap, HashMap, VecDeque};
use std::pin::Pin;
use std::sync::{Arc, Mutex, MutexGuard};
use std::time::{Duration, SystemTime, UNIX_EPOCH};
use tokio::sync::Notify;
use tokio::time::Instant;
use tokio_stream::Stream;
use tonic::{Request, Response, Status};
use tracing::{debug, info, warn};
use uuid::Uuid;

/// The gRPC default. A larger item would break the receiver's stream.
const MAX_ITEM_BYTES: usize = 4 * 1024 * 1024;

/// Deliveries to one agent that may be unacknowledged. The next ones wait, so an agent
/// that never acknowledges cannot fill the memory.
const MAX_UNACKNOWLEDGED: usize = 1000;

/// How often expired messages are looked for.
const SWEEP: Duration = Duration::from_secs(1);

/// How many messages the router remembers, to find the producer an ACK is for.
const LOG_LIMIT: usize = 100_000;

/// Producer ID of the ACKs that the router sends itself.
const ROUTER_ID: &str = "router";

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

/// Limits of the router, from the environment by default.
#[derive(Debug, Clone, Copy)]
pub(crate) struct RouterSettings {
    /// Messages that may wait for one agent.
    pub queue_limit: usize,
    /// How long an agent may take to acknowledge a delivery before it is repeated.
    pub lease: Duration,
}

impl Default for RouterSettings {
    fn default() -> Self {
        Self {
            queue_limit: 100,
            lease: Duration::from_secs(30),
        }
    }
}

impl RouterSettings {
    /// Read `REFERENCE_ROUTER_MAX_QUEUE_SIZE` and `SW4RM_DELIVERY_LEASE_SECONDS`.
    pub fn from_environment() -> anyhow::Result<Self> {
        let default = Self::default();
        let lease = crate::setting("SW4RM_DELIVERY_LEASE_SECONDS", default.lease.as_secs())?;
        let lease = Duration::from_secs(lease.max(1));
        anyhow::ensure!(
            Instant::now().checked_add(lease).is_some(),
            "SW4RM_DELIVERY_LEASE_SECONDS={} is too large",
            lease.as_secs()
        );
        Ok(Self {
            queue_limit: crate::setting("REFERENCE_ROUTER_MAX_QUEUE_SIZE", default.queue_limit)?
                .max(1),
            lease,
        })
    }
}

/// A copy of a message for one agent.
#[derive(Debug, Clone)]
struct Copy {
    envelope: Arc<Envelope>,
    expires: Option<Instant>,
}

#[derive(Debug, Default)]
struct Mailbox {
    /// By delivery number, so in the order of arrival.
    waiting: BTreeMap<i64, Copy>,
    /// Delivered but not acknowledged, with the end of the lease.
    unacknowledged: BTreeMap<i64, (Copy, Instant)>,
    /// Which stream gets the messages. A newer stream replaces the older one.
    stream: u64,
    changed: Arc<Notify>,
}

#[derive(Debug, Default)]
struct State {
    mailboxes: HashMap<String, Mailbox>,
    last_seq: i64,
    /// When expired messages were last dropped.
    swept: Option<Instant>,
    log: HashMap<String, Logged>,
    log_order: VecDeque<String>,
}

#[derive(Debug)]
struct Logged {
    info: MessageInfo,
    /// Whether any agent got it, or its producer was told that nobody will.
    settled: bool,
}

/// What a stream does next.
enum Next {
    Deliver(StreamItem),
    /// Another stream has taken over.
    Replaced,
    Wait(Instant),
}

impl State {
    fn remember(&mut self, envelope: &Envelope) {
        let info = MessageInfo {
            message_id: envelope.message_id.clone(),
            producer_id: envelope.producer_id.clone(),
            message_type: envelope.message_type,
            content_type: envelope.content_type.clone(),
            payload_size: envelope.payload.len(),
            timestamp: SystemTime::now()
                .duration_since(UNIX_EPOCH)
                .unwrap_or_default()
                .as_secs(),
            correlation_id: envelope.correlation_id.clone(),
            sequence_number: envelope.sequence_number,
        };
        let logged = Logged {
            info,
            settled: false,
        };
        let id = envelope.message_id.clone();
        if self.log.insert(id.clone(), logged).is_none() {
            self.log_order.push_back(id);
        }
        while self.log_order.len() > LOG_LIMIT {
            let oldest = self.log_order.pop_front().unwrap_or_default();
            self.log.remove(&oldest);
        }
    }

    /// Queue the message for each of `agents` that has room. Returns how many had.
    fn queue(&mut self, envelope: Envelope, agents: &[String], limit: usize) -> usize {
        let expires = (envelope.ttl_ms > 0)
            .then(|| Instant::now().checked_add(Duration::from_millis(envelope.ttl_ms)))
            .flatten();
        self.remember(&envelope);
        let copy = Copy {
            envelope: Arc::new(envelope),
            expires,
        };
        let mut queued = 0;
        for agent_id in agents {
            let Some(mailbox) = self.mailboxes.get_mut(agent_id) else {
                continue;
            };
            if mailbox.waiting.len() >= limit {
                warn!(
                    "Queue full for {:?}: message {:?} is not queued for it",
                    agent_id, copy.envelope.message_id
                );
                continue;
            }
            self.last_seq += 1;
            mailbox.waiting.insert(self.last_seq, copy.clone());
            mailbox.changed.notify_waiters();
            queued += 1;
        }
        queued
    }

    /// Drop expired messages. The producer gets a FAILED ACK if nobody got the message.
    fn drop_expired(&mut self, limit: usize) {
        let now = Instant::now();
        self.swept = Some(now);
        let mut expired = Vec::new();
        for (agent_id, mailbox) in &mut self.mailboxes {
            mailbox.waiting.retain(|seq, copy| {
                let keep = copy.expires.is_none_or(|end| end > now);
                if !keep {
                    warn!(
                        "Dropped message {:?} (seq {}) for {:?}: ttl_expired",
                        copy.envelope.message_id, seq, agent_id
                    );
                    expired.push(copy.envelope.clone());
                }
                keep
            });
        }
        for envelope in expired {
            let still_waiting = self
                .mailboxes
                .values()
                .flat_map(|mailbox| mailbox.waiting.values())
                .any(|copy| copy.envelope.message_id == envelope.message_id);
            let Some(logged) = self.log.get_mut(&envelope.message_id) else {
                continue;
            };
            let is_ack = envelope.message_type == MessageType::Acknowledgement as i32;
            if still_waiting || is_ack || std::mem::replace(&mut logged.settled, true) {
                continue;
            }
            let producer = logged.info.producer_id.clone();
            self.queue(expiry_notice(&envelope), &[producer], limit);
        }
    }

    /// The next message for a stream, or how long to wait for one.
    fn next(&mut self, agent_id: &str, stream: u64, settings: RouterSettings) -> Next {
        let now = Instant::now();
        if self.swept.is_none_or(|last| last + SWEEP <= now) {
            self.drop_expired(settings.queue_limit);
        }
        let Some(mailbox) = self.mailboxes.get_mut(agent_id) else {
            return Next::Replaced;
        };
        if mailbox.stream != stream {
            return Next::Replaced;
        }
        let late: Vec<i64> = mailbox
            .unacknowledged
            .iter()
            .filter(|(_, (_, lease_end))| *lease_end <= now)
            .map(|(seq, _)| *seq)
            .collect();
        for seq in late {
            if let Some((copy, _)) = mailbox.unacknowledged.remove(&seq) {
                warn!(
                    "Delivering message {:?} (seq {}) to {:?} again: not acknowledged in time",
                    copy.envelope.message_id, seq, agent_id
                );
                mailbox.waiting.insert(seq, copy);
            }
        }
        // The next sweep drops what has expired.
        let next = mailbox
            .waiting
            .iter()
            .find(|(_, copy)| copy.expires.is_none_or(|end| end > now))
            .map(|(seq, _)| *seq)
            .filter(|_| mailbox.unacknowledged.len() < MAX_UNACKNOWLEDGED);
        if let Some((seq, copy)) = next.and_then(|seq| mailbox.waiting.remove_entry(&seq)) {
            let envelope = (*copy.envelope).clone();
            if let Some(logged) = self.log.get_mut(&envelope.message_id) {
                logged.settled = true;
            }
            mailbox
                .unacknowledged
                .insert(seq, (copy, now + settings.lease));
            return Next::Deliver(StreamItem {
                msg: Some(envelope),
                seq,
            });
        }
        let leases = mailbox.unacknowledged.values().map(|(_, end)| *end);
        Next::Wait(leases.min().unwrap_or(now + SWEEP).min(now + SWEEP))
    }
}

/// The FAILED ACK for a message that nobody received within its `ttl_ms`.
fn expiry_notice(message: &Envelope) -> Envelope {
    let payload = serde_json::json!({
        "ack_for_message_id": message.message_id,
        "ack_stage": AckStage::Failed as i32,
        "error_code": ErrorCode::TtlExpired as i32,
        "note": "ttl_expired",
    })
    .to_string()
    .into_bytes();
    Envelope {
        message_id: Uuid::new_v4().to_string(),
        producer_id: ROUTER_ID.to_string(),
        correlation_id: message.correlation_id.clone(),
        message_type: MessageType::Acknowledgement as i32,
        content_type: "application/json".to_string(),
        content_length: payload.len() as u64,
        payload,
        timestamp: Some(SystemTime::now().into()),
        ..Default::default()
    }
}

/// The ID of the message that an ACK, in JSON or protobuf, is about.
fn acknowledged_message(envelope: &Envelope) -> Option<String> {
    let json = envelope.content_type.to_lowercase().contains("json") || envelope.payload.starts_with(b"{");
    let id = if json {
        let ack: serde_json::Value = serde_json::from_slice(&envelope.payload).ok()?;
        let id = ack.get("ack_for_message_id");
        id.or_else(|| ack.get("ackForMessageId"))?.as_str()?.to_string()
    } else {
        Ack::decode(envelope.payload.as_slice())
            .ok()?
            .ack_for_message_id
    };
    (!id.is_empty()).then_some(id)
}

#[derive(Debug, Clone)]
pub struct RouterServiceImpl {
    state: Arc<Mutex<State>>,
    settings: RouterSettings,
}

impl Default for RouterServiceImpl {
    fn default() -> Self {
        Self::new()
    }
}

impl RouterServiceImpl {
    pub fn new() -> Self {
        Self::with_settings(RouterSettings::default())
    }

    pub(crate) fn with_settings(settings: RouterSettings) -> Self {
        Self {
            state: Arc::default(),
            settings,
        }
    }

    fn state(&self) -> MutexGuard<'_, State> {
        self.state.lock().unwrap_or_else(|e| e.into_inner())
    }

    pub fn get_status(&self) -> serde_json::Value {
        let state = self.state();
        let agents: Vec<&String> = state.mailboxes.keys().collect();
        serde_json::json!({
            "active_agents": agents,
            "total_messages": state.log.len(),
            "active_streams": state.mailboxes.len(),
        })
    }

    pub fn get_recent_messages(&self, limit: usize) -> Vec<MessageInfo> {
        let state = self.state();
        let newest = state.log_order.iter().rev().take(limit);
        newest
            .filter_map(|id| state.log.get(id))
            .map(|logged| logged.info.clone())
            .collect()
    }

    /// Queue a message. The error is the reason for refusing it.
    fn accept(&self, envelope: Envelope) -> Result<String, String> {
        if envelope.producer_id.is_empty() {
            return Err("VALIDATION_ERROR: producer_id is empty".to_string());
        }
        let item = StreamItem {
            msg: Some(envelope),
            seq: i64::MAX,
        };
        if item.encoded_len() > MAX_ITEM_BYTES {
            return Err(format!(
                "OVERSIZE_PAYLOAD: the message is over {MAX_ITEM_BYTES} bytes"
            ));
        }
        let envelope = item.msg.unwrap_or_default();
        let limit = self.settings.queue_limit;
        let mut state = self.state();
        let recipients = if envelope.message_type == MessageType::Acknowledgement as i32 {
            vec![ack_recipient(&state, &envelope)?]
        } else {
            let others = state
                .mailboxes
                .keys()
                .filter(|agent_id| **agent_id != envelope.producer_id);
            others.cloned().collect()
        };
        if recipients.is_empty() {
            return Err("NO_ROUTE: No recipients available".to_string());
        }
        // Without an open stream nobody else drops what has expired.
        let is_full = |id: &String| state.mailboxes.get(id).is_some_and(|m| m.waiting.len() >= limit);
        if recipients.iter().any(is_full) {
            state.drop_expired(limit);
        }
        let total = recipients.len();
        match state.queue(envelope, &recipients, limit) {
            0 => Err(format!(
                "BUFFER_FULL: the queues of all {total} recipients are full"
            )),
            queued if queued < total => Ok(format!(
                "Message queued for {queued} recipients; skipped {} recipients with full queues",
                total - queued
            )),
            queued => Ok(format!("Message queued for {queued} recipients")),
        }
    }
}

/// An ID as the Python router shows it, on one line.
fn quoted(id: &str) -> String {
    format!("'{}'", id.escape_debug())
}

/// An ACK goes to the producer of the message that it is about, and to nobody else.
fn ack_recipient(state: &State, envelope: &Envelope) -> Result<String, String> {
    let Some(message_id) = acknowledged_message(envelope) else {
        return Err("VALIDATION_ERROR: the ACK payload has no ack_for_message_id".to_string());
    };
    let Some(logged) = state.log.get(&message_id) else {
        return Err(format!(
            "NO_ROUTE: the ACK is for an unknown message ID {}",
            quoted(&message_id)
        ));
    };
    if logged.info.message_type == MessageType::Acknowledgement as i32 {
        return Err(format!(
            "VALIDATION_ERROR: message {} is itself an ACK",
            quoted(&message_id)
        ));
    }
    let producer = &logged.info.producer_id;
    if !state.mailboxes.contains_key(producer) {
        return Err(format!(
            "NO_ROUTE: the producer {} of message {} has never opened a stream",
            quoted(producer),
            quoted(&message_id)
        ));
    }
    Ok(producer.clone())
}

#[tonic::async_trait]
impl RouterService for RouterServiceImpl {
    async fn send_message(
        &self,
        request: Request<SendMessageRequest>,
    ) -> Result<Response<SendMessageResponse>, Status> {
        let mut envelope = request
            .into_inner()
            .msg
            .ok_or_else(|| Status::invalid_argument("Message envelope required"))?;
        if envelope.message_id.is_empty() {
            envelope.message_id = Uuid::new_v4().to_string();
        }
        let name = format!("{:?} from {:?}", envelope.message_id, envelope.producer_id);
        let (accepted, reason) = match self.accept(envelope) {
            Ok(reason) => {
                info!("Message {}: {}", name, reason);
                (true, reason)
            }
            Err(reason) => {
                warn!("Refused message {}: {}", name, reason);
                (false, reason)
            }
        };
        Ok(Response::new(SendMessageResponse { accepted, reason }))
    }

    type StreamIncomingStream = Pin<Box<dyn Stream<Item = Result<StreamItem, Status>> + Send>>;

    async fn stream_incoming(
        &self,
        request: Request<StreamRequest>,
    ) -> Result<Response<Self::StreamIncomingStream>, Status> {
        let agent_id = request.into_inner().agent_id;
        if agent_id.is_empty() {
            return Err(Status::invalid_argument("agent_id is required"));
        }
        info!("Starting message stream for agent {:?}", agent_id);

        let (stream, changed) = {
            let mut state = self.state();
            let mailbox = state.mailboxes.entry(agent_id.clone()).or_default();
            if !mailbox.unacknowledged.is_empty() {
                info!(
                    "Delivering {} unacknowledged messages to {:?} again",
                    mailbox.unacknowledged.len(),
                    agent_id
                );
            }
            let again = std::mem::take(&mut mailbox.unacknowledged);
            let again = again.into_iter().map(|(seq, (copy, _))| (seq, copy));
            mailbox.waiting.extend(again);
            mailbox.stream += 1;
            mailbox.changed.notify_waiters();
            (mailbox.stream, mailbox.changed.clone())
        };

        let router = self.clone();
        let items = async_stream::stream! {
            loop {
                let mut change = std::pin::pin!(changed.notified());
                change.as_mut().enable();
                let next = router.state().next(&agent_id, stream, router.settings);
                match next {
                    Next::Deliver(item) => {
                        debug!("Delivering seq {} to {:?}", item.seq, agent_id);
                        yield Ok(item);
                    }
                    Next::Replaced => {
                        info!("A newer stream replaced this one for agent {:?}", agent_id);
                        break;
                    }
                    Next::Wait(end) => {
                        let _ = tokio::time::timeout_at(end, change).await;
                    }
                }
            }
        };
        Ok(Response::new(Box::pin(items)))
    }

    /// Release a delivery. `recorded` is false if the agent has no such delivery.
    async fn ack_delivery(
        &self,
        request: Request<DeliveryAckRequest>,
    ) -> Result<Response<DeliveryAckResponse>, Status> {
        let ack = request.into_inner();
        let mut state = self.state();
        let mailbox = state.mailboxes.get_mut(&ack.agent_id);
        let known_outcome = DeliveryAckOutcome::try_from(ack.outcome).is_ok();
        let released = mailbox
            .filter(|_| known_outcome)
            .and_then(|mailbox| {
                // The stream may be waiting because too many were unacknowledged.
                mailbox.changed.notify_waiters();
                mailbox.unacknowledged.remove(&ack.seq)
            });
        if ack.outcome == DeliveryAckOutcome::PermanentFailure as i32 {
            if let Some((copy, _)) = &released {
                warn!(
                    "{:?} cannot process message {:?} (seq {}): dropped",
                    ack.agent_id, copy.envelope.message_id, ack.seq
                );
            }
        }
        Ok(Response::new(DeliveryAckResponse {
            recorded: released.is_some(),
        }))
    }
}

pub fn create_service() -> RouterServiceServer<RouterServiceImpl> {
    RouterServiceServer::new(RouterServiceImpl::new())
}

/// The service with its limits from the environment.
pub fn configured_service() -> anyhow::Result<RouterServiceServer<RouterServiceImpl>> {
    let settings = RouterSettings::from_environment()?;
    Ok(RouterServiceServer::new(RouterServiceImpl::with_settings(
        settings,
    )))
}

#[cfg(test)]
mod tests {
    use super::*;
    use tokio_stream::StreamExt;

    type Items = Pin<Box<dyn Stream<Item = Result<StreamItem, Status>> + Send>>;

    async fn subscribe(router: &RouterServiceImpl, agent_id: &str) -> Items {
        let request = Request::new(StreamRequest {
            agent_id: agent_id.to_string(),
        });
        router.stream_incoming(request).await.unwrap().into_inner()
    }

    async fn send(router: &RouterServiceImpl, envelope: Envelope) -> SendMessageResponse {
        let request = Request::new(SendMessageRequest {
            msg: Some(envelope),
        });
        router.send_message(request).await.unwrap().into_inner()
    }

    async fn release(router: &RouterServiceImpl, agent_id: &str, seq: i64) -> bool {
        let request = Request::new(DeliveryAckRequest {
            agent_id: agent_id.to_string(),
            seq,
            ..Default::default()
        });
        let answer = router.ack_delivery(request).await.unwrap();
        answer.into_inner().recorded
    }

    fn message(id: &str) -> Envelope {
        Envelope {
            message_id: id.to_string(),
            producer_id: "sender".to_string(),
            message_type: MessageType::Data as i32,
            ..Default::default()
        }
    }

    fn ack(for_id: &str, stage: AckStage) -> Envelope {
        let ack = Ack {
            ack_for_message_id: for_id.to_string(),
            ack_stage: stage as i32,
            ..Default::default()
        };
        Envelope {
            message_id: format!("ack-{for_id}"),
            producer_id: "agent".to_string(),
            message_type: MessageType::Acknowledgement as i32,
            content_type: "application/protobuf".to_string(),
            payload: ack.encode_to_vec(),
            ..Default::default()
        }
    }

    /// The next message, which the test expects soon.
    async fn next(items: &mut Items) -> (String, i64) {
        let item = tokio::time::timeout(Duration::from_secs(60), items.next()).await;
        let item = item.expect("a message").expect("an open stream").unwrap();
        (item.msg.unwrap().message_id, item.seq)
    }

    async fn is_empty(items: &mut Items) -> bool {
        let next = tokio::time::timeout(Duration::from_millis(50), items.next());
        next.await.is_err()
    }

    #[tokio::test]
    async fn only_a_queued_message_is_accepted() {
        let router = RouterServiceImpl::with_settings(RouterSettings {
            queue_limit: 1,
            ..Default::default()
        });
        let refused = send(&router, message("m0")).await;
        assert!(!refused.accepted && refused.reason.starts_with("NO_ROUTE"));

        let _slow = subscribe(&router, "slow").await;
        assert!(send(&router, message("m1")).await.accepted);
        let refused = send(&router, message("m2")).await;
        assert!(!refused.accepted && refused.reason.starts_with("BUFFER_FULL"));

        let _fresh = subscribe(&router, "fresh").await;
        let partial = send(&router, message("m3")).await;
        assert!(partial.accepted);
        assert!(partial.reason.contains("queued for 1") && partial.reason.contains("skipped 1"));

        let mut nameless = message("m4");
        nameless.producer_id.clear();
        assert!(!send(&router, nameless).await.accepted);

        let mut large = message("m5");
        large.payload = vec![0; MAX_ITEM_BYTES];
        let refused = send(&router, large).await;
        assert!(!refused.accepted && refused.reason.starts_with("OVERSIZE_PAYLOAD"));
    }

    #[tokio::test]
    async fn a_delivery_is_kept_until_it_is_acknowledged() {
        let router = RouterServiceImpl::new();
        let mut first = subscribe(&router, "agent").await;
        send(&router, message("m1")).await;
        send(&router, message("m2")).await;
        let (id, seq) = next(&mut first).await;
        assert_eq!(id, "m1");
        assert!(!release(&router, "other", seq).await);
        assert!(release(&router, "agent", seq).await);
        assert!(!release(&router, "agent", seq).await);
        let unacknowledged = next(&mut first).await;
        drop(first);

        // The agent comes back. What arrived meanwhile follows.
        send(&router, message("m3")).await;
        let mut second = subscribe(&router, "agent").await;
        assert_eq!(next(&mut second).await, unacknowledged);
        assert_eq!(next(&mut second).await.0, "m3");
        assert!(is_empty(&mut second).await);
    }

    #[tokio::test]
    async fn an_unacknowledged_delivery_is_repeated_after_the_lease() {
        let router = RouterServiceImpl::with_settings(RouterSettings {
            lease: Duration::from_millis(20),
            ..Default::default()
        });
        let mut items = subscribe(&router, "agent").await;
        send(&router, message("m")).await;
        let delivery = next(&mut items).await;
        assert_eq!(next(&mut items).await, delivery);
    }

    #[tokio::test]
    async fn an_ack_goes_to_the_producer_only() {
        let router = RouterServiceImpl::new();
        let mut sender = subscribe(&router, "sender").await;
        let mut bystander = subscribe(&router, "bystander").await;
        send(&router, message("m")).await;
        next(&mut bystander).await;

        assert!(send(&router, ack("m", AckStage::Fulfilled)).await.accepted);
        assert_eq!(next(&mut sender).await.0, "ack-m");
        assert!(is_empty(&mut bystander).await);

        for unknown in ["nope", "ack-m", ""] {
            let answer = send(&router, ack(unknown, AckStage::Fulfilled)).await;
            assert!(!answer.accepted, "{unknown:?}: {}", answer.reason);
        }
        assert!(is_empty(&mut sender).await);
    }

    #[tokio::test]
    async fn the_producer_learns_that_a_message_expired() {
        let router = RouterServiceImpl::new();
        let mut sender = subscribe(&router, "sender").await;
        drop(subscribe(&router, "away").await);
        let mut short = message("short");
        short.ttl_ms = 1;
        assert!(send(&router, short).await.accepted);

        // Nothing else happens: the router notices by itself.
        let item = tokio::time::timeout(Duration::from_secs(60), sender.next()).await;
        let item = item.unwrap().unwrap().unwrap().msg.unwrap();
        let mut away = subscribe(&router, "away").await;
        assert!(is_empty(&mut away).await);
        let ack: serde_json::Value = serde_json::from_slice(&item.payload).unwrap();
        assert_eq!(ack["ack_for_message_id"], "short");
        assert_eq!(ack["ack_stage"], AckStage::Failed as i32);
        assert_eq!(ack["error_code"], ErrorCode::TtlExpired as i32);
        assert!(is_empty(&mut sender).await);
    }

    #[tokio::test]
    async fn expired_messages_take_no_room_in_a_queue() {
        let router = RouterServiceImpl::with_settings(RouterSettings {
            queue_limit: 1,
            ..Default::default()
        });
        drop(subscribe(&router, "away").await);
        let mut short = message("short");
        short.ttl_ms = 1;
        assert!(send(&router, short).await.accepted);
        tokio::time::sleep(Duration::from_millis(20)).await;
        // No stream is open.
        assert!(send(&router, message("m")).await.accepted);
        let mut away = subscribe(&router, "away").await;
        assert_eq!(next(&mut away).await.0, "m");
    }

    #[test]
    fn a_lease_that_no_clock_can_hold_is_refused() {
        std::env::set_var("SW4RM_DELIVERY_LEASE_SECONDS", u64::MAX.to_string());
        let error = RouterSettings::from_environment().unwrap_err().to_string();
        std::env::remove_var("SW4RM_DELIVERY_LEASE_SECONDS");
        assert!(error.contains("SW4RM_DELIVERY_LEASE_SECONDS"), "{error}");
    }

    #[tokio::test]
    async fn an_agent_that_never_acknowledges_does_not_fill_the_memory() {
        let router = RouterServiceImpl::new();
        let mut items = subscribe(&router, "agent").await;
        let mut deliveries = Vec::new();
        for i in 0..MAX_UNACKNOWLEDGED {
            assert!(send(&router, message(&format!("m{i}"))).await.accepted);
            deliveries.push(next(&mut items).await.1);
        }
        assert!(send(&router, message("late")).await.accepted);
        assert!(is_empty(&mut items).await);
        assert!(release(&router, "agent", deliveries[0]).await);
        assert_eq!(next(&mut items).await.0, "late");
    }

    #[tokio::test]
    async fn a_new_stream_ends_the_old_one() {
        let router = RouterServiceImpl::new();
        let mut old = subscribe(&router, "agent").await;
        let mut new = subscribe(&router, "agent").await;
        assert!(old.next().await.is_none());
        send(&router, message("m")).await;
        assert_eq!(next(&mut new).await.0, "m");
    }
}
