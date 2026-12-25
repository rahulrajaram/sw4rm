use crate::constants::*;
use crate::envelope::EnvelopeData;
use crate::persistence::{JsonFilePersistence, PersistenceBackend, PersistentActivityRecord};
use crate::{Error, Result};
use chrono::Utc;
use std::collections::{HashMap, HashSet};
use std::sync::{Arc, RwLock};

/// Activity record for tracking message flow
#[derive(Debug, Clone)]
pub struct ActivityRecord {
    pub message_id: String,
    pub direction: String, // "in" | "out"
    pub envelope: serde_json::Value,
    pub ts_ms: i64,
    pub ack_stage: i32,
    pub error_code: i32,
    pub ack_note: String,
}

impl ActivityRecord {
    pub fn new(message_id: String, direction: String, envelope: serde_json::Value) -> Self {
        Self {
            message_id,
            direction,
            envelope,
            ts_ms: Utc::now().timestamp_millis(),
            ack_stage: ack_stage::ACK_STAGE_UNSPECIFIED,
            error_code: error_code::ERROR_CODE_UNSPECIFIED,
            ack_note: String::new(),
        }
    }

    pub fn ack(&mut self, stage: i32, error_code: i32, note: String) {
        self.ack_stage = stage;
        self.error_code = error_code;
        self.ack_note = note;
    }
}

/// In-memory activity buffer with simple reconciliation
#[derive(Debug)]
pub struct ActivityBuffer {
    by_id: HashMap<String, ActivityRecord>,
    order: Vec<String>,
    max_items: usize,
}

impl ActivityBuffer {
    pub fn new(max_items: usize) -> Self {
        Self {
            by_id: HashMap::new(),
            order: Vec::new(),
            max_items,
        }
    }

    pub fn capacity(&self) -> usize {
        self.max_items
    }

    pub fn len(&self) -> usize {
        self.by_id.len()
    }

    pub fn is_empty(&self) -> bool {
        self.by_id.is_empty()
    }

    fn check_capacity(&self) -> Result<()> {
        if self.order.len() >= self.max_items {
            return Err(Error::BufferFull {
                current: self.order.len(),
                max: self.max_items,
            });
        }
        Ok(())
    }

    pub fn record_incoming(&mut self, envelope: serde_json::Value) -> Result<ActivityRecord> {
        self.check_capacity()?;

        let message_id = envelope
            .get("message_id")
            .and_then(|v| v.as_str())
            .ok_or_else(|| Error::InvalidEnvelope("Missing message_id".to_string()))?
            .to_string();

        let record = ActivityRecord::new(message_id.clone(), "in".to_string(), envelope);
        self.by_id.insert(message_id.clone(), record.clone());
        self.order.push(message_id);

        Ok(record)
    }

    pub fn record_outgoing(&mut self, envelope: serde_json::Value) -> Result<ActivityRecord> {
        self.check_capacity()?;

        let message_id = envelope
            .get("message_id")
            .and_then(|v| v.as_str())
            .ok_or_else(|| Error::InvalidEnvelope("Missing message_id".to_string()))?
            .to_string();

        let record = ActivityRecord::new(message_id.clone(), "out".to_string(), envelope);
        self.by_id.insert(message_id.clone(), record.clone());
        self.order.push(message_id);

        Ok(record)
    }

    pub fn ack(&mut self, ack: &serde_json::Value) -> Option<&mut ActivityRecord> {
        let target = ack
            .get("ack_for_message_id")
            .and_then(|v| v.as_str())?
            .to_string();

        let record = self.by_id.get_mut(&target)?;

        let stage = ack
            .get("ack_stage")
            .and_then(|v| v.as_i64())
            .unwrap_or(ack_stage::ACK_STAGE_UNSPECIFIED as i64) as i32;
        if !moves_forward(&target, record.ts_ms, record.ack_stage, stage) {
            return Some(record);
        }

        let error_code = ack
            .get("error_code")
            .and_then(|v| v.as_i64())
            .unwrap_or(error_code::ERROR_CODE_UNSPECIFIED as i64) as i32;

        let note = ack
            .get("note")
            .and_then(|v| v.as_str())
            .unwrap_or("")
            .to_string();

        record.ack(stage, error_code, note);
        Some(record)
    }

    pub fn get(&self, message_id: &str) -> Option<&ActivityRecord> {
        self.by_id.get(message_id)
    }

    pub fn unacked(&self) -> Result<Vec<&ActivityRecord>> {
        let records = self
            .by_id
            .values()
            .filter(|r| {
                matches!(
                    r.ack_stage,
                    ack_stage::ACK_STAGE_UNSPECIFIED | ack_stage::RECEIVED | ack_stage::READ
                )
            })
            .collect();
        Ok(records)
    }

    pub fn recent(&self, n: usize) -> Result<Vec<&ActivityRecord>> {
        let start = if self.order.len() > n {
            self.order.len() - n
        } else {
            0
        };

        let records = self.order[start..]
            .iter()
            .rev()
            .filter_map(|id| self.by_id.get(id))
            .collect();
        Ok(records)
    }

    pub fn get_by_id(&self, message_id: &str) -> Option<&ActivityRecord> {
        self.get(message_id)
    }
}

/// Thread-safe persistent activity buffer
pub struct PersistentActivityBuffer {
    inner: Arc<RwLock<PersistentActivityBufferInner>>,
}

struct PersistentActivityBufferInner {
    by_id: HashMap<String, PersistentActivityRecord>,
    order: Vec<String>,
    max_items: usize,
    persistence: Box<dyn PersistenceBackend>,
    evict_finished: bool,
    /// What the next save has to store.
    unsaved: Unsaved,
}

/// Changes since the last save. `changed` lists IDs in the order to store them.
#[derive(Default)]
struct Unsaved {
    changed: Vec<String>,
    /// The same IDs as `changed`, to look one up without a scan.
    pending: HashSet<String>,
    removed: HashSet<String>,
}

impl Unsaved {
    fn change(&mut self, id: &str) {
        if self.pending.insert(id.to_string()) {
            self.changed.push(id.to_string());
        }
    }

    fn remove(&mut self, id: &str) {
        if self.pending.remove(id) {
            self.changed.retain(|changed| changed != id);
        }
        self.removed.insert(id.to_string());
    }
}

/// Whether an ACK stage is final, so the record needs no further ACK activity.
pub(crate) fn is_final_stage(stage: i32) -> bool {
    matches!(
        stage,
        ack_stage::FULFILLED | ack_stage::REJECTED | ack_stage::FAILED | ack_stage::TIMED_OUT
    )
}

/// Whether an ACK for `id` with stage `new` changes a record that is at `current`.
///
/// The first final stage stays, progress never goes back, and an unknown stage says
/// nothing (spec section 11.1). Such an ACK is only logged.
fn moves_forward(id: &str, recorded_ms: i64, current: i32, new: i32) -> bool {
    let known = (ack_stage::RECEIVED..=ack_stage::TIMED_OUT).contains(&new);
    if !known {
        tracing::warn!("Ignored an ACK for {:?} with the unknown stage {}", id, new);
        return false;
    }
    if is_final_stage(current) || new < current {
        tracing::info!(
            "Late ACK for {:?}, recorded at {} ms: stage stays {}, not {} at {} ms",
            id,
            recorded_ms,
            current,
            new,
            Utc::now().timestamp_millis()
        );
        return false;
    }
    true
}

impl PersistentActivityBuffer {
    /// Open the buffer and load what was saved.
    ///
    /// Without `persistence` it uses `sw4rm_activity_rust.json` in the working
    /// directory. A file is for one buffer at a time: opening it again before the
    /// first buffer is dropped is an error.
    ///
    /// A full buffer refuses new records with [`Error::BufferFull`], unless
    /// [`Self::with_finished_eviction`] is used.
    pub fn new(max_items: usize, persistence: Option<Box<dyn PersistenceBackend>>) -> Result<Self> {
        let mut persistence =
            persistence.unwrap_or_else(|| Box::new(JsonFilePersistence::default()));
        persistence.lock()?;

        let mut inner = PersistentActivityBufferInner {
            by_id: HashMap::new(),
            order: Vec::new(),
            max_items,
            persistence,
            evict_finished: false,
            unsaved: Unsaved::default(),
        };

        // Load existing data
        inner.load_from_persistence()?;

        Ok(Self {
            inner: Arc::new(RwLock::new(inner)),
        })
    }

    /// Let a full buffer drop its oldest finished record to make room.
    ///
    /// Finished means fulfilled, rejected, failed or timed out. Unfinished records are
    /// never dropped: if only those remain, recording still returns
    /// [`Error::BufferFull`]. A late ACK for a dropped record matches nothing.
    pub fn with_finished_eviction(self) -> Self {
        if let Ok(mut inner) = self.inner.write() {
            inner.evict_finished = true;
        }
        self
    }

    pub fn record_incoming(&self, envelope: serde_json::Value) -> Result<PersistentActivityRecord> {
        self.record("in", envelope)
    }

    pub fn record_outgoing(&self, envelope: serde_json::Value) -> Result<PersistentActivityRecord> {
        self.record("out", envelope)
    }

    fn record(
        &self,
        direction: &str,
        envelope: serde_json::Value,
    ) -> Result<PersistentActivityRecord> {
        let mut inner = self
            .inner
            .write()
            .map_err(|_| Error::Internal("Lock poisoned".to_string()))?;

        let message_id = envelope
            .get("message_id")
            .and_then(|v| v.as_str())
            .ok_or_else(|| Error::InvalidEnvelope("Missing message_id".to_string()))?
            .to_string();

        inner.make_room_for(&message_id)?;

        let record =
            PersistentActivityRecord::new(message_id.clone(), direction.to_string(), envelope);
        inner.by_id.insert(message_id.clone(), record.clone());
        inner.unsaved.change(&message_id);
        inner.order.push(message_id);

        Ok(record)
    }

    pub fn ack(&self, ack: &serde_json::Value) -> Result<Option<PersistentActivityRecord>> {
        let mut inner = self
            .inner
            .write()
            .map_err(|_| Error::Internal("Lock poisoned".to_string()))?;

        let target = ack
            .get("ack_for_message_id")
            .and_then(|v| v.as_str())
            .ok_or_else(|| Error::InvalidEnvelope("Missing ack_for_message_id".to_string()))?
            .to_string();

        if let Some(record) = inner.by_id.get_mut(&target) {
            let stage = ack
                .get("ack_stage")
                .and_then(|v| v.as_i64())
                .unwrap_or(ack_stage::ACK_STAGE_UNSPECIFIED as i64) as i32;
            if !moves_forward(&target, record.ts_ms, record.ack_stage, stage) {
                return Ok(Some(record.clone()));
            }

            let error_code =
                ack.get("error_code")
                    .and_then(|v| v.as_i64())
                    .unwrap_or(error_code::ERROR_CODE_UNSPECIFIED as i64) as i32;

            let note = ack
                .get("note")
                .and_then(|v| v.as_str())
                .unwrap_or("")
                .to_string();

            record.ack(stage, error_code, note);
            let result = record.clone();
            inner.unsaved.change(&target);
            Ok(Some(result))
        } else {
            Ok(None)
        }
    }

    /// Replace the note of a record, whatever its stage.
    pub(crate) fn set_note(&self, message_id: &str, note: String) -> Result<()> {
        let mut inner = self
            .inner
            .write()
            .map_err(|_| Error::Internal("Lock poisoned".to_string()))?;
        if let Some(record) = inner.by_id.get_mut(message_id) {
            record.ack_note = note;
            inner.unsaved.change(message_id);
        }
        Ok(())
    }

    /// The first finished work that `envelope` would repeat: the same message, or an
    /// earlier attempt of its producer with the same idempotency token.
    ///
    /// Failed work does not count, so a retry can succeed.
    pub(crate) fn finished_before(
        &self,
        envelope: &EnvelopeData,
    ) -> Result<Option<PersistentActivityRecord>> {
        let inner = self
            .inner
            .read()
            .map_err(|_| Error::Internal("Lock poisoned".to_string()))?;
        let oldest_ms = Utc::now().timestamp_millis() - DEDUP_WINDOW_S as i64 * 1000;
        let field = |record: &PersistentActivityRecord, name: &str, value: &str| {
            record.envelope.get(name).and_then(|v| v.as_str()) == Some(value)
        };
        let repeats = |record: &&PersistentActivityRecord| {
            let same_token = !envelope.idempotency_token.is_empty()
                && field(record, "idempotency_token", &envelope.idempotency_token);
            record.direction == "in"
                && matches!(record.ack_stage, ack_stage::FULFILLED | ack_stage::REJECTED)
                && record.ts_ms >= oldest_ms
                && field(record, "producer_id", &envelope.producer_id)
                && (record.message_id == envelope.message_id || same_token)
        };
        let records = inner.order.iter().filter_map(|id| inner.by_id.get(id));
        Ok(records.into_iter().find(repeats).cloned())
    }

    pub fn get(&self, message_id: &str) -> Result<Option<PersistentActivityRecord>> {
        let inner = self
            .inner
            .read()
            .map_err(|_| Error::Internal("Lock poisoned".to_string()))?;
        Ok(inner.by_id.get(message_id).cloned())
    }

    pub fn unacked(&self) -> Result<Vec<PersistentActivityRecord>> {
        let inner = self
            .inner
            .read()
            .map_err(|_| Error::Internal("Lock poisoned".to_string()))?;
        let records = inner
            .by_id
            .values()
            .filter(|r| {
                matches!(
                    r.ack_stage,
                    ack_stage::ACK_STAGE_UNSPECIFIED | ack_stage::RECEIVED | ack_stage::READ
                )
            })
            .cloned()
            .collect();
        Ok(records)
    }

    pub fn recent(&self, n: usize) -> Result<Vec<PersistentActivityRecord>> {
        let inner = self
            .inner
            .read()
            .map_err(|_| Error::Internal("Lock poisoned".to_string()))?;
        let start = if inner.order.len() > n {
            inner.order.len() - n
        } else {
            0
        };

        let records = inner.order[start..]
            .iter()
            .rev()
            .filter_map(|id| inner.by_id.get(id))
            .cloned()
            .collect();

        Ok(records)
    }

    pub fn flush(&self) -> Result<()> {
        let mut inner = self
            .inner
            .write()
            .map_err(|_| Error::Internal("Lock poisoned".to_string()))?;
        inner.save_to_persistence()
    }

    pub fn reconcile(&self) -> Result<Vec<PersistentActivityRecord>> {
        let unacked = self.unacked()?;
        let outgoing_unacked = unacked
            .into_iter()
            .filter(|r| r.direction == "out")
            .collect();

        Ok(outgoing_unacked)
    }

    pub fn clear(&self) -> Result<()> {
        let mut inner = self
            .inner
            .write()
            .map_err(|_| Error::Internal("Lock poisoned".to_string()))?;
        inner.by_id.clear();
        inner.order.clear();
        inner.persistence.clear()?;
        inner.unsaved = Unsaved::default();
        Ok(())
    }

    pub fn capacity(&self) -> usize {
        self.inner.read().map(|i| i.max_items).unwrap_or(0)
    }

    pub fn is_empty(&self) -> bool {
        self.inner
            .read()
            .map(|i| i.by_id.is_empty())
            .unwrap_or(true)
    }
}

impl PersistentActivityBufferInner {
    fn load_from_persistence(&mut self) -> Result<()> {
        let (records_data, order) = self.persistence.load_records()?;
        self.by_id = records_data;
        // Older snapshots can list a redelivered message more than once. Its
        // latest place counts, as it does for a redelivery.
        let mut seen = HashSet::new();
        self.order = order
            .into_iter()
            .rev()
            .filter(|id| seen.insert(id.clone()))
            .collect();
        self.order.reverse();
        // Trim to capacity, keeping every unfinished record even if that leaves
        // the buffer over its limit.
        while self.order.len() > self.max_items && self.drop_oldest_finished() {}
        tracing::info!("Loaded {} records from persistence", self.by_id.len());
        Ok(())
    }

    /// Reserve a slot for `message_id`. A redelivered message replaces its
    /// earlier record, so it needs no extra slot.
    fn make_room_for(&mut self, message_id: &str) -> Result<()> {
        if self.by_id.contains_key(message_id) {
            self.order.retain(|id| id != message_id);
            self.unsaved.remove(message_id);
            return Ok(());
        }
        while self.order.len() >= self.max_items {
            if !(self.evict_finished && self.drop_oldest_finished()) {
                return Err(Error::BufferFull {
                    current: self.order.len(),
                    max: self.max_items,
                });
            }
        }
        Ok(())
    }

    /// Drop the oldest finished record. Returns false if there is none.
    fn drop_oldest_finished(&mut self) -> bool {
        let oldest = self.order.iter().position(|id| {
            self.by_id
                .get(id)
                .is_some_and(|record| is_final_stage(record.ack_stage))
        });
        let Some(index) = oldest else {
            return false;
        };
        let id = self.order.remove(index);
        self.by_id.remove(&id);
        self.unsaved.remove(&id);
        tracing::debug!("Dropped finished activity record {} to make room", id);
        true
    }

    fn save_to_persistence(&mut self) -> Result<()> {
        if self.unsaved.changed.is_empty() && self.unsaved.removed.is_empty() {
            return Ok(());
        }

        let changed: Vec<_> = self
            .unsaved
            .changed
            .iter()
            .filter_map(|id| self.by_id.get(id))
            .collect();
        let removed: Vec<_> = self.unsaved.removed.iter().cloned().collect();
        if !self.persistence.save_changes(&changed, &removed)? {
            self.persistence
                .save_records(self.by_id.clone(), self.order.clone())?;
        }
        self.unsaved = Unsaved::default();
        Ok(())
    }
}

impl Drop for PersistentActivityBuffer {
    fn drop(&mut self) {
        // Best effort save on drop
        if let Ok(mut inner) = self.inner.write() {
            let _ = inner.save_to_persistence();
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::constants;
    use crate::persistence::JsonFilePersistence;
    use serde_json::json;
    use tempfile::NamedTempFile;

    #[test]
    fn test_activity_buffer_creation() {
        let buffer = ActivityBuffer::new(100);
        assert_eq!(buffer.capacity(), 100);
        assert_eq!(buffer.len(), 0);
        assert!(buffer.is_empty());
        assert!(buffer.unacked().unwrap().is_empty());
    }

    #[test]
    fn test_activity_buffer_record_incoming() {
        let mut buffer = ActivityBuffer::new(10);

        let message = json!({
            "message_id": "msg-1",
            "producer_id": "test-agent",
            "message_type": constants::message_type::DATA,
            "payload": "test data"
        });

        let record = buffer.record_incoming(message.clone()).unwrap();

        assert_eq!(record.message_id, "msg-1");
        assert_eq!(record.envelope["producer_id"], "test-agent");
        assert_eq!(record.direction, "in");
        assert_eq!(
            record.ack_stage,
            constants::ack_stage::ACK_STAGE_UNSPECIFIED
        );
        assert_eq!(buffer.len(), 1);
        assert!(!buffer.is_empty());
    }

    #[test]
    fn test_activity_buffer_ack_processing() {
        let mut buffer = ActivityBuffer::new(10);

        // Record incoming message
        let message = json!({
            "message_id": "msg-ack-test",
            "producer_id": "test-agent",
            "message_type": constants::message_type::DATA,
            "payload": "ack test data"
        });

        buffer.record_incoming(message).unwrap();

        // Send ACK
        let ack = json!({
            "ack_for_message_id": "msg-ack-test",
            "ack_stage": constants::ack_stage::RECEIVED,
            "error_code": constants::error_code::ERROR_CODE_UNSPECIFIED,
            "note": "Message received successfully"
        });

        let ack_result = buffer.ack(&ack);
        assert!(ack_result.is_some());

        let updated_record = ack_result.unwrap();
        assert_eq!(updated_record.ack_stage, constants::ack_stage::RECEIVED);
        assert_eq!(updated_record.ack_note, "Message received successfully");
    }

    #[test]
    fn test_persistent_activity_buffer_creation() {
        let temp_file = NamedTempFile::new().unwrap();
        std::fs::remove_file(temp_file.path()).unwrap();
        let persistence = Box::new(JsonFilePersistence::new(temp_file.path()));

        let buffer = PersistentActivityBuffer::new(50, Some(persistence));
        assert!(buffer.is_ok());

        let buffer = buffer.unwrap();
        assert_eq!(buffer.capacity(), 50);
        assert!(buffer.is_empty());
    }

    #[test]
    fn test_activity_buffer_rejects_when_full() {
        let mut buffer = ActivityBuffer::new(3);

        // Fill buffer to capacity
        for i in 1..=3 {
            let message = json!({
                "message_id": format!("capacity-{}", i),
                "producer_id": "test-agent",
                "message_type": constants::message_type::DATA,
                "payload": format!("data-{}", i)
            });
            buffer.record_incoming(message).unwrap();
        }

        assert_eq!(buffer.len(), 3);

        // Next insert should fail with BufferFull
        let message = json!({
            "message_id": "capacity-4",
            "producer_id": "test-agent",
            "message_type": constants::message_type::DATA,
            "payload": "data-4"
        });
        let result = buffer.record_incoming(message);
        assert!(result.is_err());
        match result.unwrap_err() {
            Error::BufferFull { current, max } => {
                assert_eq!(current, 3);
                assert_eq!(max, 3);
            }
            other => panic!("Expected BufferFull, got: {:?}", other),
        }
    }

    #[test]
    fn test_activity_buffer_error_handling() {
        let mut buffer = ActivityBuffer::new(10);

        // Test with invalid message (missing required fields)
        let invalid_message = json!({"incomplete": "message"});
        let result = buffer.record_incoming(invalid_message);
        assert!(result.is_err());

        // Test ACK for non-existent message
        let ack_for_missing = json!({
            "ack_for_message_id": "does-not-exist",
            "ack_stage": constants::ack_stage::RECEIVED,
            "error_code": constants::error_code::ERROR_CODE_UNSPECIFIED,
            "note": "test"
        });

        let ack_result = buffer.ack(&ack_for_missing);
        assert!(ack_result.is_none());
    }

    const DONE: i32 = constants::ack_stage::FULFILLED;

    fn persistent(path: &std::path::Path, max_items: usize) -> PersistentActivityBuffer {
        PersistentActivityBuffer::new(max_items, Some(Box::new(JsonFilePersistence::new(path))))
            .unwrap()
    }

    fn record_in(buffer: &PersistentActivityBuffer, id: &str) -> Result<PersistentActivityRecord> {
        buffer.record_incoming(json!({"message_id": id}))
    }

    fn finish(buffer: &PersistentActivityBuffer, id: &str, stage: i32) {
        buffer
            .ack(&json!({"ack_for_message_id": id, "ack_stage": stage}))
            .unwrap()
            .unwrap();
    }

    fn ids(buffer: &PersistentActivityBuffer) -> Vec<String> {
        let mut records = buffer.recent(usize::MAX).unwrap();
        records.reverse();
        records.into_iter().map(|r| r.message_id).collect()
    }

    #[test]
    fn eviction_drops_oldest_finished_and_never_unfinished() {
        let dir = tempfile::tempdir().unwrap();
        let buffer = persistent(&dir.path().join("a.json"), 3);
        for id in ["a", "b", "c"] {
            record_in(&buffer, id).unwrap();
        }
        finish(&buffer, "b", DONE);
        finish(&buffer, "c", constants::ack_stage::READ);

        // Only on request: a dropped record no longer recognizes a repeated message.
        assert!(matches!(
            record_in(&buffer, "d"),
            Err(Error::BufferFull { current: 3, max: 3 })
        ));
        assert_eq!(ids(&buffer), ["a", "b", "c"]);

        let buffer = buffer.with_finished_eviction();
        record_in(&buffer, "d").unwrap();
        assert_eq!(ids(&buffer), ["a", "c", "d"]);

        assert!(matches!(
            record_in(&buffer, "e"),
            Err(Error::BufferFull { current: 3, max: 3 })
        ));
        assert_eq!(ids(&buffer), ["a", "c", "d"]);
    }

    #[test]
    fn redelivered_message_reuses_its_slot() {
        let dir = tempfile::tempdir().unwrap();
        let buffer = persistent(&dir.path().join("a.json"), 2);
        for id in ["a", "b", "a"] {
            record_in(&buffer, id).unwrap();
        }
        assert_eq!(ids(&buffer), ["b", "a"]);
    }

    #[test]
    fn loading_into_a_smaller_buffer_keeps_unfinished_records() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("a.json");
        let buffer = persistent(&path, 4);
        for id in ["a", "b", "c", "d"] {
            record_in(&buffer, id).unwrap();
        }
        finish(&buffer, "c", DONE);
        buffer.flush().unwrap();
        drop(buffer);

        assert_eq!(ids(&persistent(&path, 2)), ["a", "b", "d"]);
    }

    #[test]
    fn repeated_ids_in_a_saved_order_keep_the_latest_place() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("activity.json");
        let record = |id: &str| {
            let mut record =
                PersistentActivityRecord::new(id.to_string(), "in".to_string(), json!({}));
            record.ack_stage = constants::ack_stage::FULFILLED;
            record
        };
        let saved = json!({
            "records": {"a": record("a"), "b": record("b")},
            "order": ["a", "b", "a"],
            "version": "1.0",
        });
        std::fs::write(&path, saved.to_string()).unwrap();

        let open = |capacity| {
            let store = Box::new(JsonFilePersistence::new(&path));
            let buffer = PersistentActivityBuffer::new(capacity, Some(store)).unwrap();
            let recent = buffer.recent(10).unwrap();
            recent.into_iter().map(|r| r.message_id).collect::<Vec<_>>()
        };
        assert_eq!(open(10), ["a", "b"]);
        // The older message is the one dropped to fit a smaller buffer.
        assert_eq!(open(1), ["a"]);
    }
}
