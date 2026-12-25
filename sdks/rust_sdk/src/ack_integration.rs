use crate::acks::{build_ack_envelope, map_error_to_error_code};
use crate::activity_buffer::{is_final_stage, PersistentActivityBuffer};
use crate::clients::router::RouterLike;
use crate::clients::RouterClient;
use crate::constants::*;
use crate::envelope::EnvelopeData;
use crate::persistence::PersistentActivityRecord;
use crate::{Error, Result};
use serde_json::Value;
use std::collections::HashMap;
use std::sync::Arc;
use std::time::Duration;
use tokio::sync::RwLock;

// Type aliases to reduce complexity
type MessageHandler = Box<dyn Fn(&EnvelopeData) -> Result<Value> + Send + Sync>;

/// Result of sending a message with ACK tracking
#[derive(Debug, Clone)]
pub struct SendResult {
    pub success: bool,
    pub message_id: String,
    pub accepted: bool,
    pub reason: String,
    pub activity_record: Option<PersistentActivityRecord>,
}

/// The change our ACK makes to the received message's own record.
struct ReceivedUpdate {
    message_id: String,
    stage: i32,
    error_code: i32,
    note: String,
}

fn ack_json(message_id: &str, stage: i32, error_code: i32, note: &str) -> Value {
    serde_json::json!({
        "ack_for_message_id": message_id,
        "ack_stage": stage,
        "error_code": error_code,
        "note": note
    })
}

/// ACK lifecycle manager for message tracking and automatic acknowledgments.
///
/// The manager turns on finished-record eviction for its buffer: every handled
/// message adds several records, so a full buffer must be able to drop them.
pub struct AckLifecycleManager {
    router: Arc<RwLock<Box<dyn RouterLike>>>,
    buffer: Arc<PersistentActivityBuffer>,
    agent_id: String,
    auto_ack: bool,
    ack_timeout: Duration,
}

impl AckLifecycleManager {
    pub fn new(
        router: RouterClient,
        buffer: PersistentActivityBuffer,
        agent_id: String,
        auto_ack: bool,
        ack_timeout_seconds: u64,
    ) -> Self {
        Self {
            router: Arc::new(RwLock::new(Box::new(router))),
            buffer: Arc::new(buffer.with_finished_eviction()),
            agent_id,
            auto_ack,
            ack_timeout: Duration::from_secs(ack_timeout_seconds),
        }
    }

    #[cfg(test)]
    fn new_for_test(
        router: Box<dyn RouterLike>,
        buffer: PersistentActivityBuffer,
        agent_id: String,
        auto_ack: bool,
        ack_timeout_seconds: u64,
    ) -> Self {
        Self {
            router: Arc::new(RwLock::new(router)),
            buffer: Arc::new(buffer.with_finished_eviction()),
            agent_id,
            auto_ack,
            ack_timeout: Duration::from_secs(ack_timeout_seconds),
        }
    }

    /// Send a message with automatic ACK lifecycle handling
    pub async fn send_message_with_ack(&self, envelope: EnvelopeData) -> Result<SendResult> {
        self.send_tracked(envelope, None).await
    }

    /// Send and track `envelope`.
    ///
    /// `received_update` marks the envelope as our ACK for a received message and
    /// holds the update for that message's own record. Such an ACK is sent even
    /// if the buffer has no room to track it.
    async fn send_tracked(
        &self,
        envelope: EnvelopeData,
        received_update: Option<ReceivedUpdate>,
    ) -> Result<SendResult> {
        let message_id = envelope.message_id.clone();

        // Record outgoing message
        let envelope_json = serde_json::to_value(&envelope).map_err(Error::Serialization)?;
        let activity_record = match self.buffer.record_outgoing(envelope_json) {
            Ok(record) => Some(record),
            Err(error @ Error::BufferFull { .. }) if received_update.is_some() => {
                tracing::warn!("Sending ACK {} untracked: {}", message_id, error);
                None
            }
            Err(error) => return Err(error),
        };

        let (success, accepted, reason, own_stage) =
            match self._send_message_internal(&envelope).await {
                Ok((true, reason)) => (
                    true,
                    true,
                    reason,
                    (ack_stage::FULFILLED, error_code::ERROR_CODE_UNSPECIFIED),
                ),
                Ok((false, reason)) => (
                    true,
                    false,
                    reason,
                    (ack_stage::REJECTED, error_code::VALIDATION_ERROR),
                ),
                Err(e) => (
                    false,
                    false,
                    e.to_string(),
                    (ack_stage::FAILED, map_error_to_error_code(&e)),
                ),
            };

        // Failures are always recorded. So is the outcome of an ACK, because
        // nobody acknowledges it. Other messages need auto_ack.
        let record_outcome = self.auto_ack || !success || received_update.is_some();
        if record_outcome {
            let (stage, error_code) = own_stage;
            self.buffer
                .ack(&ack_json(&message_id, stage, error_code, &reason))?;
        }
        if let Some(update) = &received_update {
            self.update_received(update, accepted, &reason)?;
        }
        if record_outcome {
            self.save().await?;
        }

        Ok(SendResult {
            success,
            message_id,
            accepted,
            reason,
            activity_record,
        })
    }

    /// Move a received message's own record to the stage we acknowledged.
    ///
    /// A final stage is recorded even if the router did not take the ACK: our
    /// handling is over, and an unreachable router must not fill the buffer.
    fn update_received(&self, update: &ReceivedUpdate, accepted: bool, reason: &str) -> Result<()> {
        let note = match (accepted, update.note.is_empty()) {
            (true, _) => update.note.clone(),
            (false, _) if !is_final_stage(update.stage) => return Ok(()),
            (false, true) => format!("ACK not accepted: {reason}"),
            (false, false) => format!("{} (ACK not accepted: {reason})", update.note),
        };
        self.buffer.ack(&ack_json(
            &update.message_id,
            update.stage,
            update.error_code,
            &note,
        ))?;
        Ok(())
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

        // Parse ACK from envelope payload
        let ack_data: Value = envelope
            .json_payload()
            .map_err(|e| Error::InvalidEnvelope(format!("Invalid ACK payload: {}", e)))?;

        self.buffer.ack(&ack_data)
    }

    /// Send an ACK message for a received message.
    ///
    /// The received message's own record moves to `stage` once the router accepts
    /// the ACK. A final stage is recorded either way, with a note if the ACK was
    /// not accepted; check the result to retry it.
    pub async fn send_ack(
        &self,
        ack_for_message_id: String,
        stage: i32,
        error_code: Option<i32>,
        note: Option<String>,
    ) -> Result<SendResult> {
        let received_update = ReceivedUpdate {
            message_id: ack_for_message_id.clone(),
            stage,
            error_code: error_code.unwrap_or(error_code::ERROR_CODE_UNSPECIFIED),
            note: note.clone().unwrap_or_default(),
        };
        let ack_envelope = build_ack_envelope(
            self.agent_id.clone(),
            ack_for_message_id,
            stage,
            error_code,
            note,
            None,
            None,
        )?;

        self.send_tracked(ack_envelope, Some(received_update)).await
    }

    /// Get outgoing messages that need ACK reconciliation
    pub fn get_unacked_outgoing(&self) -> Result<Vec<PersistentActivityRecord>> {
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

    /// Find messages that may need retry or follow-up ACKs
    pub fn reconcile_acks(&self) -> Result<Vec<PersistentActivityRecord>> {
        let now = chrono::Utc::now().timestamp_millis();
        let timeout_ms = self.ack_timeout.as_millis() as i64;

        let unacked = self.buffer.unacked()?;
        let stale: Vec<PersistentActivityRecord> = unacked
            .into_iter()
            .filter(|record| {
                let age_ms = now - record.ts_ms;
                age_ms > timeout_ms
            })
            .collect();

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

    /// Process an incoming message with automatic ACK handling
    pub async fn process_message(&self, envelope: &EnvelopeData) -> Result<SendResult> {
        let message_type = envelope.message_type;
        let message_id = envelope.message_id.clone();

        // Never answer an ACK with an ACK: two agents would keep acknowledging
        // each other forever.
        if message_type == message_type::ACKNOWLEDGEMENT {
            self.ack_manager.receive_ack(envelope).await?;
            return Ok(SendResult {
                success: true,
                message_id,
                accepted: true,
                reason: "ACK processed".to_string(),
                activity_record: None,
            });
        }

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

    /// With `auto_ack` the router's answer finishes a sent message, until the
    /// receiver's own ACKs replace it. Without it only the receiver's ACKs count.
    #[tokio::test]
    async fn receiver_acks_replace_the_router_outcome() {
        for (auto_ack, unacked_after_send) in [(true, 0), (false, 1)] {
            let dir = tempfile::tempdir().unwrap();
            let mut manager = manager_at(&dir.path().join("activity.json"), 10, true);
            manager.auto_ack = auto_ack;
            let envelope = data_message();
            let id = envelope.message_id.clone();
            let sent = manager.send_message_with_ack(envelope).await.unwrap();
            assert!(sent.accepted);
            assert_eq!(
                manager.get_unacked_outgoing().unwrap().len(),
                unacked_after_send
            );

            for (stage, unacked) in [(ack_stage::RECEIVED, 1), (ack_stage::FULFILLED, 0)] {
                let ack = peer_ack(&id, stage);
                let record = manager.process_incoming_ack(&ack).unwrap().unwrap();
                assert_eq!((record.message_id, record.ack_stage), (id.clone(), stage));
                assert_eq!(manager.get_unacked_outgoing().unwrap().len(), unacked);
            }
        }
    }

    #[tokio::test]
    async fn sent_acks_are_finished_without_auto_ack() {
        for accepted in [true, false] {
            let dir = tempfile::tempdir().unwrap();
            let mut manager = manager_at(&dir.path().join("activity.json"), 6, accepted);
            manager.auto_ack = false;
            for _ in 0..20 {
                let envelope = data_message();
                let id = envelope.message_id.clone();
                manager.auto_ack_received(&envelope).await.unwrap();
                manager.auto_ack_fulfilled(id.clone(), None).await.unwrap();
                assert!(manager.buffer.get(&id).unwrap().is_some());
            }
            assert!(manager.get_unacked_outgoing().unwrap().is_empty());
        }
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
        let manager =
            AckLifecycleManager::new_for_test(router, buffer, "agent-1".to_string(), true, 5);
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
        let manager = AckLifecycleManager::new_for_test(
            Box::new(fake),
            buffer,
            "agent-1".to_string(),
            true,
            5,
        );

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
        AckLifecycleManager::new_for_test(
            Box::new(router),
            PersistentActivityBuffer::new(capacity, Some(persistence)).unwrap(),
            "agent-1".to_string(),
            true,
            5,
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

        // Read the snapshot, not memory: the update must already be saved.
        let saved = Box::new(JsonFilePersistence::new(&path));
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
