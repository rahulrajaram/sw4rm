use crate::acks::{build_ack, build_ack_envelope, map_error_to_error_code, read_ack};
use crate::activity_buffer::{is_final_stage, PersistentActivityBuffer};
use crate::clients::router::RouterLike;
use crate::clients::RouterClient;
use crate::constants::*;
use crate::envelope::EnvelopeData;
use crate::persistence::PersistentActivityRecord;
use crate::{Error, Result};
use serde_json::Value;
use std::collections::HashMap;
use std::sync::{Arc, Mutex, MutexGuard};
use std::time::Duration;
use tokio::sync::RwLock;

// Type aliases to reduce complexity
type MessageHandler = Box<dyn Fn(&EnvelopeData) -> Result<Value> + Send + Sync>;

/// Result of sending a message with ACK tracking
///
/// It reports what the router did. Only an ACK from the receiving agent, passed to
/// [`AckLifecycleManager::process_incoming_ack`], shows that a message was handled.
#[derive(Debug, Clone)]
pub struct SendResult {
    /// Whether the router answered.
    pub success: bool,
    pub message_id: String,
    /// Whether the router queued the message for at least one agent.
    pub accepted: bool,
    pub reason: String,
    /// The tracked message: the one sent, or for an ACK the one it acknowledges.
    pub activity_record: Option<PersistentActivityRecord>,
}

/// What to do with a message that arrived.
pub(crate) enum Arrival<'a> {
    /// Handle it. No other attempt starts while the guard exists.
    New(Running<'a>),
    /// It was handled before, with this outcome.
    Finished(PersistentActivityRecord),
    /// Another attempt, with this message ID, is being handled now.
    InProgress(String),
}

/// One operation that is being handled.
pub(crate) struct Running<'a> {
    operations: &'a Operations,
    key: OperationKey,
}

/// Producer and idempotency token, or message ID if there is no token.
type OperationKey = (String, String);
type Operations = Mutex<HashMap<OperationKey, String>>;

impl Drop for Running<'_> {
    fn drop(&mut self) {
        lock(self.operations).remove(&self.key);
    }
}

fn lock(operations: &Operations) -> MutexGuard<'_, HashMap<OperationKey, String>> {
    operations.lock().unwrap_or_else(|e| e.into_inner())
}

fn ack_json(message_id: &str, stage: i32, error_code: i32, note: &str) -> Value {
    build_ack(message_id.to_string(), stage, error_code, note.to_string())
}

/// The error code that a router names in its refusal.
fn refusal_code(reason: &str) -> i32 {
    let reason = reason.to_uppercase();
    if reason.contains("NO_ROUTE") {
        error_code::NO_ROUTE
    } else if reason.contains("BUFFER_FULL") {
        error_code::BUFFER_FULL
    } else {
        error_code::VALIDATION_ERROR
    }
}

/// ACK lifecycle manager for message tracking and automatic acknowledgments.
///
/// A sent message is recorded before it goes out. Router acceptance changes nothing
/// in its record: only an ACK, a refusal, a failed send or the ACK timeout does.
///
/// The manager turns on [`PersistentActivityBuffer::with_finished_eviction`] for its
/// buffer, because every handled message uses a record.
pub struct AckLifecycleManager {
    router: Arc<RwLock<Box<dyn RouterLike>>>,
    buffer: Arc<PersistentActivityBuffer>,
    agent_id: String,
    ack_timeout: Duration,
    running: Operations,
}

impl AckLifecycleManager {
    /// `ack_timeout_seconds` is how long a sent message waits for its RECEIVED ACK
    /// before it counts as timed out; the protocol's default is 10.
    ///
    /// `_auto_ack` has no effect any more. It used to record a message as fulfilled
    /// as soon as the router accepted it.
    pub fn new(
        router: RouterClient,
        buffer: PersistentActivityBuffer,
        agent_id: String,
        _auto_ack: bool,
        ack_timeout_seconds: u64,
    ) -> Self {
        Self::with_router(Box::new(router), buffer, agent_id, ack_timeout_seconds)
    }

    fn with_router(
        router: Box<dyn RouterLike>,
        buffer: PersistentActivityBuffer,
        agent_id: String,
        ack_timeout_seconds: u64,
    ) -> Self {
        Self {
            router: Arc::new(RwLock::new(router)),
            buffer: Arc::new(buffer.with_finished_eviction()),
            agent_id,
            ack_timeout: Duration::from_secs(ack_timeout_seconds),
            running: Operations::default(),
        }
    }

    /// Send a message and track what becomes of it.
    ///
    /// The message is saved first, so a crash while it is being sent leaves a record.
    /// This returns when the router has answered, not when an agent has handled the
    /// message.
    pub async fn send_message_with_ack(&self, envelope: EnvelopeData) -> Result<SendResult> {
        let message_id = envelope.message_id.clone();
        let envelope_json = serde_json::to_value(&envelope).map_err(Error::Serialization)?;
        self.buffer.record_outgoing(envelope_json)?;
        self.save().await?;

        let sent = self._send_message_internal(&envelope).await;
        let outcome = match &sent {
            Ok((true, _)) => None,
            Ok((false, reason)) => {
                Some((ack_stage::REJECTED, refusal_code(reason), reason.clone()))
            }
            Err(e) => Some((ack_stage::FAILED, map_error_to_error_code(e), e.to_string())),
        };
        if let Some((stage, error_code, note)) = outcome {
            self.buffer
                .ack(&ack_json(&message_id, stage, error_code, &note))?;
            self.save().await?;
        }
        let activity_record = self.buffer.get(&message_id)?;
        Ok(Self::send_result(message_id, sent, activity_record))
    }

    fn send_result(
        message_id: String,
        sent: Result<(bool, String)>,
        activity_record: Option<PersistentActivityRecord>,
    ) -> SendResult {
        let success = sent.is_ok();
        let (accepted, reason) = sent.unwrap_or_else(|error| (false, error.to_string()));
        SendResult {
            success,
            message_id,
            accepted,
            reason,
            activity_record,
        }
    }

    /// Decide what to do with a message, and claim it if it is new.
    pub(crate) fn arrive(&self, envelope: &EnvelopeData) -> Result<Arrival<'_>> {
        let operation = match envelope.idempotency_token.as_str() {
            "" => &envelope.message_id,
            token => token,
        };
        let key = (envelope.producer_id.clone(), operation.to_string());
        let mut running = lock(&self.running);
        if let Some(message_id) = running.get(&key) {
            return Ok(Arrival::InProgress(message_id.clone()));
        }
        if let Some(record) = self.buffer.finished_before(envelope)? {
            return Ok(Arrival::Finished(record));
        }
        running.insert(key.clone(), envelope.message_id.clone());
        Ok(Arrival::New(Running {
            operations: &self.running,
            key,
        }))
    }

    /// Answer a message that [`Self::arrive`] did not call new.
    pub(crate) async fn answer_repeat(
        &self,
        message_id: &str,
        arrival: Arrival<'_>,
    ) -> Result<SendResult> {
        let (stage, code, note) = match arrival {
            // The same delivery again: its final ACK may not have gone out.
            Arrival::Finished(first) if first.message_id == message_id => {
                (first.ack_stage, first.error_code, first.ack_note)
            }
            Arrival::Finished(first) => (
                first.ack_stage,
                error_code::DUPLICATE_DETECTED,
                format!("Duplicate of {}: {}", first.message_id, first.ack_note),
            ),
            Arrival::InProgress(first) => (
                ack_stage::RECEIVED,
                error_code::ALREADY_IN_PROGRESS,
                format!("Duplicate of {first}, which is still being handled"),
            ),
            Arrival::New(_) => return Err(Error::Internal("not a repeat".to_string())),
        };
        self.transmit_ack(message_id, stage, code, &note).await
    }

    async fn transmit_ack(
        &self,
        message_id: &str,
        stage: i32,
        error_code: i32,
        note: &str,
    ) -> Result<SendResult> {
        let envelope = build_ack_envelope(
            self.agent_id.clone(),
            message_id.to_string(),
            stage,
            Some(error_code),
            Some(note.to_string()),
            None,
            None,
        )?;
        let sent = self._send_message_internal(&envelope).await;
        Ok(Self::send_result(envelope.message_id, sent, None))
    }

    /// Record a received message. Tracking is advisory (spec section 10): a full
    /// buffer must not stop the message from being handled.
    fn record_received(&self, envelope: &EnvelopeData) -> Result<()> {
        let envelope_json = serde_json::to_value(envelope).map_err(Error::Serialization)?;
        match self.buffer.record_incoming(envelope_json) {
            Err(error @ Error::BufferFull { .. }) => {
                tracing::warn!(
                    "Handling message {} untracked: {}",
                    envelope.message_id,
                    error
                );
                Ok(())
            }
            result => result.map(|_| ()),
        }
    }

    async fn _send_message_internal(&self, envelope: &EnvelopeData) -> Result<(bool, String)> {
        let mut router = self.router.write().await;
        let send_result = router.route_send(envelope).await?;
        Ok((send_result.accepted, send_result.reason))
    }

    /// Save the buffer. Saving waits for the disk, so keep it off the async threads.
    async fn save(&self) -> Result<()> {
        let buffer = Arc::clone(&self.buffer);
        tokio::task::spawn_blocking(move || buffer.flush())
            .await
            .map_err(|e| Error::Internal(format!("Saving activity failed: {e}")))?
    }

    /// Process an incoming ACK message.
    ///
    /// This waits for the disk. Async code should call it on a blocking thread.
    pub fn process_incoming_ack(
        &self,
        envelope: &EnvelopeData,
    ) -> Result<Option<PersistentActivityRecord>> {
        let record = self.apply_incoming_ack(envelope)?;
        if record.is_some() {
            self.buffer.flush()?;
        }
        Ok(record)
    }

    /// [`Self::process_incoming_ack`] for callers on an async thread.
    pub(crate) async fn receive_ack(&self, envelope: &EnvelopeData) -> Result<()> {
        if self.apply_incoming_ack(envelope)?.is_some() {
            self.save().await?;
        }
        Ok(())
    }

    /// Update the record of the message that `envelope` acknowledges, unsaved.
    fn apply_incoming_ack(
        &self,
        envelope: &EnvelopeData,
    ) -> Result<Option<PersistentActivityRecord>> {
        if envelope.message_type != message_type::ACKNOWLEDGEMENT {
            return Ok(None);
        }

        let ack = read_ack(envelope)?;
        let message_id = ack["ack_for_message_id"].as_str().unwrap_or_default();
        // An ACK speaks about a message that we sent, never about one we received.
        match self.buffer.get(message_id)? {
            Some(record) if record.direction == "out" => self.buffer.ack(&ack),
            _ => {
                tracing::debug!("ACK for {:?}, which this agent did not send", message_id);
                Ok(None)
            }
        }
    }

    /// Send an ACK message for a received message.
    ///
    /// A final stage is saved in the received message's own record before the ACK goes
    /// out, so that a crash cannot repeat finished work. If the router does not take
    /// the ACK, the record says so in its note; check the result to send it again. An
    /// earlier stage is recorded once the router has taken the ACK.
    pub async fn send_ack(
        &self,
        ack_for_message_id: String,
        stage: i32,
        error_code: Option<i32>,
        note: Option<String>,
    ) -> Result<SendResult> {
        let message_id = ack_for_message_id;
        let error_code = error_code.unwrap_or(error_code::ERROR_CODE_UNSPECIFIED);
        let note = note.unwrap_or_default();
        let update = ack_json(&message_id, stage, error_code, &note);

        if is_final_stage(stage) {
            self.buffer.ack(&update)?;
            self.save().await?;
        }
        let mut result = self
            .transmit_ack(&message_id, stage, error_code, &note)
            .await?;
        if is_final_stage(stage) {
            if !result.accepted {
                let problem = format!("ACK not accepted: {}", result.reason);
                let note = match note.as_str() {
                    "" => problem,
                    note => format!("{note} ({problem})"),
                };
                self.buffer.set_note(&message_id, note)?;
                self.save().await?;
            }
        } else if result.accepted {
            self.buffer.ack(&update)?;
        }
        result.activity_record = self.buffer.get(&message_id)?;
        Ok(result)
    }

    /// Finish sent messages that got no RECEIVED ACK within the ACK timeout.
    ///
    /// Every method that lists sent messages does this first.
    fn time_out(&self, latest: i64) -> Result<()> {
        let note = format!("No RECEIVED ACK within {} s", self.ack_timeout.as_secs());
        for record in self.buffer.unacked()? {
            if record.direction == "out"
                && record.ack_stage == ack_stage::ACK_STAGE_UNSPECIFIED
                && record.ts_ms < latest
            {
                self.buffer.ack(&ack_json(
                    &record.message_id,
                    ack_stage::TIMED_OUT,
                    error_code::ACK_TIMEOUT,
                    &note,
                ))?;
            }
        }
        Ok(())
    }

    /// Messages from before this time have waited too long for an ACK.
    fn ack_limit(&self) -> i64 {
        chrono::Utc::now().timestamp_millis() - self.ack_timeout.as_millis() as i64
    }

    /// Get sent messages that still wait for a final ACK.
    ///
    /// A message without a RECEIVED ACK within the ACK timeout is finished as
    /// `TIMED_OUT` with `ACK_TIMEOUT` and is no longer listed.
    pub fn get_unacked_outgoing(&self) -> Result<Vec<PersistentActivityRecord>> {
        self.time_out(self.ack_limit())?;
        let unacked = self.buffer.unacked()?;
        let outgoing: Vec<PersistentActivityRecord> = unacked
            .into_iter()
            .filter(|record| record.direction == "out")
            .collect();
        Ok(outgoing)
    }

    /// Get incoming messages that still need ACKs to be sent
    pub fn get_pending_acks(&self) -> Result<Vec<PersistentActivityRecord>> {
        let unacked = self.buffer.unacked()?;
        let pending: Vec<PersistentActivityRecord> = unacked
            .into_iter()
            .filter(|record| {
                record.direction == "in"
                    && matches!(
                        record.ack_stage,
                        ack_stage::ACK_STAGE_UNSPECIFIED | ack_stage::RECEIVED
                    )
            })
            .collect();
        Ok(pending)
    }

    /// Find messages that may need retry or follow-up ACKs.
    ///
    /// These are the unfinished ones older than the ACK timeout, and the sent ones
    /// that this call finishes as `TIMED_OUT`.
    pub fn reconcile_acks(&self) -> Result<Vec<PersistentActivityRecord>> {
        // One limit for both steps, or a message could time out without being reported.
        let latest = self.ack_limit();
        let mut stale = self.buffer.unacked()?;
        stale.retain(|record| record.ts_ms < latest);
        self.time_out(latest)?;
        for record in &mut stale {
            if let Some(now) = self.buffer.get(&record.message_id)? {
                *record = now;
            }
        }
        Ok(stale)
    }

    /// Automatically send RECEIVED ACK for incoming message
    pub async fn auto_ack_received(&self, envelope: &EnvelopeData) -> Result<SendResult> {
        // Record incoming message
        self.record_received(envelope)?;

        // Send RECEIVED ACK
        self.send_ack(envelope.message_id.clone(), ack_stage::RECEIVED, None, None)
            .await
    }

    /// Send READ ACK to indicate message has been processed
    pub async fn auto_ack_read(&self, message_id: String) -> Result<SendResult> {
        self.send_ack(message_id, ack_stage::READ, None, None).await
    }

    /// Send FULFILLED ACK to indicate successful processing
    pub async fn auto_ack_fulfilled(
        &self,
        message_id: String,
        note: Option<String>,
    ) -> Result<SendResult> {
        self.send_ack(message_id, ack_stage::FULFILLED, None, note)
            .await
    }

    /// Send REJECTED ACK to indicate processing rejection
    pub async fn auto_ack_rejected(
        &self,
        message_id: String,
        reason: String,
        error_code: Option<i32>,
    ) -> Result<SendResult> {
        let code = error_code.unwrap_or(error_code::VALIDATION_ERROR);
        self.send_ack(message_id, ack_stage::REJECTED, Some(code), Some(reason))
            .await
    }

    /// Send FAILED ACK to indicate processing failure
    pub async fn auto_ack_failed(&self, message_id: String, error: &Error) -> Result<SendResult> {
        let error_code = map_error_to_error_code(error);
        self.send_ack(
            message_id,
            ack_stage::FAILED,
            Some(error_code),
            Some(error.to_string()),
        )
        .await
    }
}

/// High-level message processor with automatic ACK handling
pub struct MessageProcessor {
    ack_manager: AckLifecycleManager,
    message_handlers: HashMap<i32, MessageHandler>,
    default_handler: Option<MessageHandler>,
}

impl MessageProcessor {
    pub fn new(ack_manager: AckLifecycleManager) -> Self {
        Self {
            ack_manager,
            message_handlers: HashMap::new(),
            default_handler: None,
        }
    }

    /// Register a handler for a specific message type
    pub fn register_handler<F>(&mut self, message_type: i32, handler: F)
    where
        F: Fn(&EnvelopeData) -> Result<Value> + Send + Sync + 'static,
    {
        self.message_handlers
            .insert(message_type, Box::new(handler));
    }

    /// Set a default handler for unregistered message types
    pub fn set_default_handler<F>(&mut self, handler: F)
    where
        F: Fn(&EnvelopeData) -> Result<Value> + Send + Sync + 'static,
    {
        self.default_handler = Some(Box::new(handler));
    }

    /// Process an incoming message with automatic ACK handling.
    ///
    /// A message whose idempotency token the same producer already used within the
    /// last hour is not handled again: the sender gets the first outcome.
    pub async fn process_message(&self, envelope: &EnvelopeData) -> Result<SendResult> {
        let message_type = envelope.message_type;
        let message_id = envelope.message_id.clone();

        // Never answer an ACK with an ACK: two agents would keep acknowledging
        // each other forever.
        if message_type == message_type::ACKNOWLEDGEMENT {
            self.ack_manager.receive_ack(envelope).await?;
            let processed = Ok((true, "ACK processed".to_string()));
            return Ok(AckLifecycleManager::send_result(
                message_id, processed, None,
            ));
        }

        // Hold the guard until the final ACK is recorded.
        let _running = match self.ack_manager.arrive(envelope)? {
            Arrival::New(running) => running,
            repeat => return self.ack_manager.answer_repeat(&message_id, repeat).await,
        };

        // Send RECEIVED ACK immediately
        self.ack_manager.auto_ack_received(envelope).await?;

        // Send READ ACK before processing
        self.ack_manager.auto_ack_read(message_id.clone()).await?;

        // Find and execute handler
        let handler_result = if let Some(handler) = self.message_handlers.get(&message_type) {
            handler(envelope)
        } else if let Some(default_handler) = &self.default_handler {
            default_handler(envelope)
        } else {
            return self
                .ack_manager
                .auto_ack_rejected(
                    message_id,
                    format!("No handler for message type {}", message_type),
                    Some(error_code::UNSUPPORTED_MESSAGE_TYPE),
                )
                .await;
        };

        match handler_result {
            Ok(_result) => {
                // Send FULFILLED ACK on successful processing
                self.ack_manager
                    .auto_ack_fulfilled(message_id, Some("Processed successfully".to_string()))
                    .await
            }
            Err(e) => {
                // Send FAILED ACK on processing error
                self.ack_manager.auto_ack_failed(message_id, &e).await
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::constants;
    use crate::envelope::EnvelopeBuilder;
    use crate::persistence::{JsonFilePersistence, PersistenceBackend};
    use async_trait::async_trait;
    use tempfile::NamedTempFile;

    /// Router acceptance leaves a message unfinished. The receiver's ACKs move it on,
    /// the first final one stays, and unknown stages mean nothing.
    #[tokio::test]
    async fn only_acks_from_the_receiver_finish_an_accepted_message() {
        let dir = tempfile::tempdir().unwrap();
        let manager = manager_at(&dir.path().join("activity.json"), 10, true);
        let envelope = data_message();
        let id = envelope.message_id.clone();
        let sent = manager.send_message_with_ack(envelope).await.unwrap();
        assert!(sent.accepted);
        assert_eq!(sent.activity_record.unwrap().ack_stage, 0);
        assert_eq!(manager.get_unacked_outgoing().unwrap().len(), 1);

        for (stage, stays_at) in [
            (99, 0),
            (ack_stage::READ, ack_stage::READ),
            (ack_stage::RECEIVED, ack_stage::READ),
            (ack_stage::FULFILLED, ack_stage::FULFILLED),
            (ack_stage::READ, ack_stage::FULFILLED),
            (ack_stage::FAILED, ack_stage::FULFILLED),
        ] {
            let ack = peer_ack(&id, stage);
            let record = manager.process_incoming_ack(&ack).unwrap().unwrap();
            assert_eq!(record.ack_stage, stays_at, "after stage {stage}");
        }
        assert!(manager.get_unacked_outgoing().unwrap().is_empty());
    }

    #[tokio::test]
    async fn acks_can_name_the_stage_or_be_protobuf() {
        use prost::Message;
        let dir = tempfile::tempdir().unwrap();
        let manager = manager_at(&dir.path().join("activity.json"), 10, true);
        let outcome = |id: &str| {
            let record = manager.buffer.get(id).unwrap().unwrap();
            (record.ack_stage, record.error_code, record.ack_note)
        };
        let expected = (
            ack_stage::REJECTED,
            error_code::BUFFER_FULL,
            "why".to_string(),
        );

        let message = data_message();
        let id = message.message_id.clone();
        manager.send_message_with_ack(message).await.unwrap();
        let mut ack = peer_ack(&id, 0);
        ack.payload = serde_json::to_vec(&serde_json::json!({
            "ack_for_message_id": id,
            "ack_stage": "REJECTED",
            "error_code": "BUFFER_FULL",
            "note": "why",
        }))
        .unwrap();
        manager.process_incoming_ack(&ack).unwrap();
        assert_eq!(outcome(&id), expected);

        let message = data_message();
        let id = message.message_id.clone();
        manager.send_message_with_ack(message).await.unwrap();
        ack.content_type = "application/protobuf".to_string();
        ack.payload = crate::proto::sw4rm::common::Ack {
            ack_for_message_id: id.clone(),
            ack_stage: ack_stage::REJECTED,
            error_code: error_code::BUFFER_FULL,
            note: "why".to_string(),
        }
        .encode_to_vec();
        manager.process_incoming_ack(&ack).unwrap();
        assert_eq!(outcome(&id), expected);
    }

    #[tokio::test]
    async fn an_ack_cannot_change_a_received_message() {
        let dir = tempfile::tempdir().unwrap();
        let manager = manager_at(&dir.path().join("activity.json"), 10, true);
        let received = data_message();
        manager.record_received(&received).unwrap();
        let ack = peer_ack(&received.message_id, ack_stage::FULFILLED);
        assert!(manager.process_incoming_ack(&ack).unwrap().is_none());
        let record = manager.buffer.get(&received.message_id).unwrap().unwrap();
        assert_eq!(record.ack_stage, 0);
    }

    #[tokio::test]
    async fn a_message_nobody_receives_times_out() {
        let dir = tempfile::tempdir().unwrap();
        let mut manager = manager_at(&dir.path().join("activity.json"), 10, true);
        let message = data_message();
        let id = message.message_id.clone();
        manager.send_message_with_ack(message).await.unwrap();
        assert!(manager.reconcile_acks().unwrap().is_empty());

        manager.ack_timeout = Duration::ZERO;
        tokio::time::sleep(Duration::from_millis(5)).await;
        let stale = manager.reconcile_acks().unwrap();
        assert_eq!(stale[0].ack_stage, ack_stage::TIMED_OUT);
        assert_eq!(stale[0].error_code, error_code::ACK_TIMEOUT);
        assert!(manager.get_unacked_outgoing().unwrap().is_empty());

        // A late ACK does not change the final state.
        let late = peer_ack(&id, ack_stage::FULFILLED);
        let record = manager.process_incoming_ack(&late).unwrap().unwrap();
        assert_eq!(record.ack_stage, ack_stage::TIMED_OUT);
    }

    #[tokio::test]
    async fn every_message_that_times_out_is_reported_once() {
        const MESSAGES: usize = 2000;
        let dir = tempfile::tempdir().unwrap();
        let mut manager = manager_at(&dir.path().join("activity.json"), MESSAGES, true);
        manager.ack_timeout = Duration::from_millis(20);
        let (mut sent, mut reported) = (0, Vec::new());
        // Messages reach the limit all the time while the others are looked at.
        while sent < MESSAGES || !manager.buffer.unacked().unwrap().is_empty() {
            for _ in 0..20.min(MESSAGES - sent) {
                let envelope = serde_json::to_value(data_message()).unwrap();
                manager.buffer.record_outgoing(envelope).unwrap();
                sent += 1;
            }
            let stale = manager.reconcile_acks().unwrap();
            reported.extend(stale.into_iter().map(|record| record.message_id));
        }
        assert_eq!(reported.len(), MESSAGES);
        reported.sort();
        reported.dedup();
        assert_eq!(reported.len(), MESSAGES);
    }

    /// Looks into the activity file while the message is on its way.
    struct FileReader(std::path::PathBuf);

    #[async_trait]
    impl crate::clients::router::RouterLike for FileReader {
        async fn route_send(
            &mut self,
            envelope: &EnvelopeData,
        ) -> Result<crate::clients::router::SendResult> {
            let (saved, _) = JsonFilePersistence::new(&self.0).load_records()?;
            assert!(saved.contains_key(&envelope.message_id));
            Err(Error::Connection("gone".to_string()))
        }
    }

    #[tokio::test]
    async fn a_message_is_saved_before_it_is_sent() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("activity.json");
        let store = Box::new(JsonFilePersistence::new(&path));
        let buffer = PersistentActivityBuffer::new(10, Some(store)).unwrap();
        let router = Box::new(FileReader(path));
        let manager = AckLifecycleManager::with_router(router, buffer, "agent-1".into(), 5);
        let sent = manager.send_message_with_ack(data_message()).await.unwrap();
        assert!(!sent.success && !sent.accepted);
        assert_eq!(sent.activity_record.unwrap().ack_stage, ack_stage::FAILED);
    }

    #[tokio::test]
    async fn finished_work_is_not_repeated_after_a_restart() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("activity.json");
        let runs = Arc::new(std::sync::atomic::AtomicUsize::new(0));
        let attempt = |producer: &str, token: &str| {
            EnvelopeBuilder::new(producer.to_string(), message_type::DATA)
                .with_idempotency_token(token.to_string())
                .build()
        };
        // Each message goes to a processor that has just started.
        let process = |envelope: EnvelopeData| {
            let mut processor = MessageProcessor::new(manager_at(&path, 100, true));
            let counter = runs.clone();
            processor.set_default_handler(move |_| {
                counter.fetch_add(1, std::sync::atomic::Ordering::SeqCst);
                Ok(Value::Null)
            });
            async move { processor.process_message(&envelope).await.unwrap() }
        };
        let count = || runs.load(std::sync::atomic::Ordering::SeqCst);

        let first = attempt("a", "T");
        process(first.clone()).await;
        process(first).await;
        process(attempt("a", "T")).await;
        assert_eq!(count(), 1, "one delivery again and one retry");
        process(attempt("b", "T")).await;
        process(attempt("a", "U")).await;
        process(attempt("a", "")).await;
        process(attempt("a", "")).await;
        assert_eq!(count(), 5, "four other operations");
    }

    #[tokio::test]
    async fn an_operation_runs_once_at_a_time() {
        let dir = tempfile::tempdir().unwrap();
        let manager = manager_at(&dir.path().join("activity.json"), 10, true);
        let mut first = data_message();
        first.idempotency_token = "T".to_string();
        let second = EnvelopeData {
            message_id: "second".to_string(),
            ..first.clone()
        };
        let running = manager.arrive(&first).unwrap();
        assert!(matches!(running, Arrival::New(_)));
        let repeat = manager.arrive(&second).unwrap();
        assert!(matches!(&repeat, Arrival::InProgress(id) if *id == first.message_id));
        drop(running);
        assert!(matches!(manager.arrive(&second).unwrap(), Arrival::New(_)));
    }

    /// A store whose save succeeds only if another task runs meanwhile.
    struct WaitingStore(std::sync::Mutex<std::sync::mpsc::Receiver<()>>);

    impl PersistenceBackend for WaitingStore {
        fn save_records(
            &mut self,
            _records: HashMap<String, PersistentActivityRecord>,
            _order: Vec<String>,
        ) -> Result<()> {
            let other_task = self.0.lock().unwrap();
            other_task
                .recv_timeout(Duration::from_secs(5))
                .map_err(|_| Error::Internal("the save blocked the other tasks".to_string()))
        }

        fn load_records(
            &mut self,
        ) -> Result<(HashMap<String, PersistentActivityRecord>, Vec<String>)> {
            Ok(Default::default())
        }

        fn clear(&mut self) -> Result<()> {
            Ok(())
        }
    }

    #[tokio::test(flavor = "current_thread")]
    async fn saving_a_received_ack_lets_other_tasks_run() {
        let (tx, rx) = std::sync::mpsc::channel();
        let store = Box::new(WaitingStore(std::sync::Mutex::new(rx)));
        let router = Box::new(FakeRouter {
            accepted: true,
            reason: String::new(),
        });
        let buffer = PersistentActivityBuffer::new(10, Some(store)).unwrap();
        let manager = AckLifecycleManager::with_router(router, buffer, "agent-1".to_string(), 5);
        manager
            .buffer
            .record_outgoing(serde_json::json!({"message_id": "sent"}))
            .unwrap();
        let processor = MessageProcessor::new(manager);

        let ack = peer_ack("sent", ack_stage::FULFILLED);
        let (processed, _) = tokio::join!(processor.process_message(&ack), async {
            tx.send(()).unwrap();
        });
        processed.unwrap();
    }

    fn peer_ack(message_id: &str, stage: i32) -> EnvelopeData {
        build_ack_envelope(
            "peer".to_string(),
            message_id.to_string(),
            stage,
            None,
            None,
            None,
            None,
        )
        .unwrap()
    }

    // Fake router implementing RouterLike to validate pass-through of accepted/reason
    struct FakeRouter {
        accepted: bool,
        reason: String,
    }

    #[async_trait]
    impl crate::clients::router::RouterLike for FakeRouter {
        async fn route_send(
            &mut self,
            _envelope: &EnvelopeData,
        ) -> Result<crate::clients::router::SendResult> {
            Ok(crate::clients::router::SendResult {
                accepted: self.accepted,
                reason: self.reason.clone(),
            })
        }
    }

    #[tokio::test]
    async fn test_ack_manager_passes_router_result_and_updates_buffer() {
        let temp_file = NamedTempFile::new().unwrap();
        std::fs::remove_file(temp_file.path()).unwrap();
        let persistence = Box::new(JsonFilePersistence::new(temp_file.path()));
        let buffer = PersistentActivityBuffer::new(100, Some(persistence)).unwrap();

        let fake = FakeRouter {
            accepted: false,
            reason: "validation failed".to_string(),
        };
        let manager =
            AckLifecycleManager::with_router(Box::new(fake), buffer, "agent-1".to_string(), 5);

        let envelope = EnvelopeBuilder::new("agent-1".to_string(), constants::message_type::DATA)
            .with_json_payload(&serde_json::json!({"hello": "world"}))
            .unwrap()
            .build();

        let msg_id = envelope.message_id.clone();
        let res = manager.send_message_with_ack(envelope).await.unwrap();
        assert!(!res.accepted);
        assert_eq!(res.reason, "validation failed");

        // Verify activity in buffer updated to REJECTED
        let rec = manager.buffer.get(&msg_id).unwrap().unwrap();
        assert_eq!(rec.ack_stage, constants::ack_stage::REJECTED);
        assert_eq!(rec.ack_note, "validation failed");
    }

    fn manager_at(path: &std::path::Path, capacity: usize, accepted: bool) -> AckLifecycleManager {
        let router = FakeRouter {
            accepted,
            reason: "refused".to_string(),
        };
        let persistence = Box::new(JsonFilePersistence::new(path));
        AckLifecycleManager::with_router(
            Box::new(router),
            PersistentActivityBuffer::new(capacity, Some(persistence)).unwrap(),
            "agent-1".to_string(),
            3600,
        )
    }

    fn data_message() -> EnvelopeData {
        EnvelopeBuilder::new("peer".to_string(), constants::message_type::DATA).build()
    }

    async fn saved_record_after_fulfilled(accepted: bool) -> PersistentActivityRecord {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("activity.json");
        let manager = manager_at(&path, 100, accepted);
        let envelope = data_message();
        let id = envelope.message_id.clone();
        manager.auto_ack_received(&envelope).await.unwrap();
        assert_eq!(manager.get_pending_acks().unwrap().len(), 1);
        manager.auto_ack_fulfilled(id.clone(), None).await.unwrap();
        assert!(manager.get_pending_acks().unwrap().is_empty());

        // Copy the files before the manager is dropped, because that saves too.
        let copy = dir.path().join("copy.json");
        std::fs::copy(&path, &copy).unwrap();
        let journal = dir.path().join("activity.json.journal");
        if journal.exists() {
            std::fs::copy(journal, dir.path().join("copy.json.journal")).unwrap();
        }
        let saved = Box::new(JsonFilePersistence::new(&copy));
        let reloaded = PersistentActivityBuffer::new(100, Some(saved)).unwrap();
        reloaded.get(&id).unwrap().unwrap()
    }

    #[tokio::test]
    async fn final_ack_finishes_the_received_message() {
        let record = saved_record_after_fulfilled(true).await;
        assert_eq!(record.ack_stage, constants::ack_stage::FULFILLED);
        assert_eq!(record.ack_note, "");
    }

    #[tokio::test]
    async fn refused_final_ack_is_noted_on_the_received_message() {
        let record = saved_record_after_fulfilled(false).await;
        assert_eq!(record.ack_stage, constants::ack_stage::FULFILLED);
        assert_eq!(record.ack_note, "ACK not accepted: refused");
    }

    #[tokio::test]
    async fn refusing_router_does_not_fill_the_buffer() {
        let dir = tempfile::tempdir().unwrap();
        let manager = manager_at(&dir.path().join("activity.json"), 6, false);
        for _ in 0..20 {
            let envelope = data_message();
            let id = envelope.message_id.clone();
            manager.auto_ack_received(&envelope).await.unwrap();
            manager.auto_ack_fulfilled(id.clone(), None).await.unwrap();
            assert!(manager.buffer.get(&id).unwrap().is_some());
        }
    }

    #[tokio::test]
    async fn buffer_full_of_unfinished_records_still_acknowledges() {
        let dir = tempfile::tempdir().unwrap();
        let manager = manager_at(&dir.path().join("activity.json"), 1, true);
        manager.record_received(&data_message()).unwrap();

        let envelope = data_message();
        let received = manager.auto_ack_received(&envelope).await.unwrap();
        assert!(received.accepted && received.activity_record.is_none());
        assert_eq!(manager.buffer.unacked().unwrap().len(), 1);

        // Ordinary messages are still rejected rather than sent untracked.
        assert!(matches!(
            manager.send_message_with_ack(data_message()).await,
            Err(Error::BufferFull { .. })
        ));
    }

    #[tokio::test]
    async fn received_acks_are_neither_tracked_nor_acknowledged() {
        let dir = tempfile::tempdir().unwrap();
        let processor =
            MessageProcessor::new(manager_at(&dir.path().join("activity.json"), 10, true));
        let ack = peer_ack("unknown", ack_stage::FULFILLED);
        processor.process_message(&ack).await.unwrap();
        // An ACK sent in reply would have been recorded as outgoing.
        assert!(processor.ack_manager.buffer.is_empty());
    }
}
