use crate::types::{new_uuid, now_hlc_stub};
use serde::{Deserialize, Serialize};
use std::collections::HashMap;
use std::sync::{LazyLock, Mutex};

/// Envelope builder for SW4RM protocol messages
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct EnvelopeBuilder {
    pub message_id: String,
    pub idempotency_token: String,
    pub producer_id: String,
    pub correlation_id: String,
    #[serde(default)]
    pub parent_correlation_id: String,
    pub sequence_number: u64,
    pub retry_count: u32,
    pub message_type: i32,
    pub content_type: String,
    pub content_length: u64,
    pub repo_id: String,
    pub worktree_id: String,
    pub hlc_timestamp: String,
    /// Wire timestamp; None when the sender omitted it. Presence is
    /// round-tripped explicitly instead of being fabricated (R9).
    pub timestamp: Option<WireTimestamp>,
    pub ttl_ms: u64,
    pub payload: Vec<u8>,
    pub state: i32,
    pub effective_policy_id: String,
    pub audit_proof: Vec<u8>,
    pub audit_policy_id: String,
}

fn next_sequence(producer_id: &str) -> u64 {
    static LAST: LazyLock<Mutex<HashMap<String, u64>>> = LazyLock::new(Default::default);
    let mut last = LAST.lock().unwrap_or_else(|poisoned| poisoned.into_inner());
    let sequence = last.entry(producer_id.to_string()).or_default();
    *sequence += 1;
    *sequence
}

impl EnvelopeBuilder {
    /// Create a new envelope builder with required fields
    ///
    /// Sequence numbers start at 1 for each producer in each process.
    pub fn new(producer_id: String, message_type: i32) -> Self {
        let now = std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .unwrap_or_default();
        Self {
            message_id: new_uuid(),
            idempotency_token: String::new(),
            sequence_number: next_sequence(&producer_id),
            producer_id,
            correlation_id: new_uuid(),
            parent_correlation_id: String::new(),
            retry_count: 0,
            message_type,
            content_type: "application/json".to_string(),
            content_length: 0,
            repo_id: String::new(),
            worktree_id: String::new(),
            hlc_timestamp: now_hlc_stub(),
            timestamp: Some(WireTimestamp {
                seconds: now.as_secs() as i64,
                nanos: now.subsec_nanos() as i32,
            }),
            ttl_ms: 0,
            payload: Vec::new(),
            state: crate::constants::envelope_state::SENT,
            effective_policy_id: String::new(),
            audit_proof: Vec::new(),
            audit_policy_id: String::new(),
        }
    }

    /// Set the idempotency token
    pub fn with_idempotency_token(mut self, token: String) -> Self {
        self.idempotency_token = token;
        self
    }

    /// Set the correlation ID
    pub fn with_correlation_id(mut self, id: String) -> Self {
        self.correlation_id = id;
        self
    }

    /// Set the parent workflow correlation for delegated work.
    pub fn with_parent_correlation_id(mut self, id: String) -> Self {
        self.parent_correlation_id = id;
        self
    }

    /// Set the sequence number
    pub fn with_sequence_number(mut self, seq: u64) -> Self {
        self.sequence_number = seq;
        self
    }

    /// Set the retry count
    pub fn with_retry_count(mut self, count: u32) -> Self {
        self.retry_count = count;
        self
    }

    /// Set the content type
    pub fn with_content_type(mut self, content_type: String) -> Self {
        self.content_type = content_type;
        self
    }

    /// Set the payload
    pub fn with_payload(mut self, payload: Vec<u8>) -> Self {
        self.content_length = payload.len() as u64;
        self.payload = payload;
        // Default to binary when raw payload is supplied
        self.content_type = "application/octet-stream".to_string();
        self
    }

    /// Set the JSON payload
    pub fn with_json_payload<T: Serialize>(mut self, data: &T) -> Result<Self, serde_json::Error> {
        let payload = serde_json::to_vec(data)?;
        self.content_length = payload.len() as u64;
        self.payload = payload;
        self.content_type = "application/json".to_string();
        Ok(self)
    }

    /// Set the repository ID
    pub fn with_repo_id(mut self, repo_id: String) -> Self {
        self.repo_id = repo_id;
        self
    }

    /// Set the worktree ID
    pub fn with_worktree_id(mut self, worktree_id: String) -> Self {
        self.worktree_id = worktree_id;
        self
    }

    /// Set the TTL in milliseconds
    pub fn with_ttl_ms(mut self, ttl_ms: u64) -> Self {
        self.ttl_ms = ttl_ms;
        self
    }

    /// Set the envelope state
    pub fn with_state(mut self, state: i32) -> Self {
        self.state = state;
        self
    }

    /// Set the effective policy ID
    pub fn with_effective_policy_id(mut self, policy_id: String) -> Self {
        self.effective_policy_id = policy_id;
        self
    }

    /// Set the audit proof bytes
    pub fn with_audit_proof(mut self, proof: Vec<u8>) -> Self {
        self.audit_proof = proof;
        self
    }

    /// Set the audit policy ID
    pub fn with_audit_policy_id(mut self, policy_id: String) -> Self {
        self.audit_policy_id = policy_id;
        self
    }

    /// Build the envelope
    pub fn build(self) -> EnvelopeData {
        EnvelopeData {
            message_id: self.message_id,
            idempotency_token: self.idempotency_token,
            producer_id: self.producer_id,
            correlation_id: self.correlation_id,
            parent_correlation_id: self.parent_correlation_id,
            sequence_number: self.sequence_number,
            retry_count: self.retry_count,
            message_type: self.message_type,
            content_type: self.content_type,
            content_length: self.content_length,
            repo_id: self.repo_id,
            worktree_id: self.worktree_id,
            hlc_timestamp: self.hlc_timestamp,
            timestamp: self.timestamp,
            ttl_ms: self.ttl_ms,
            payload: self.payload,
            state: self.state,
            effective_policy_id: self.effective_policy_id,
            audit_proof: self.audit_proof,
            audit_policy_id: self.audit_policy_id,
        }
    }
}

/// JSON-friendly timestamp shape for [`EnvelopeData`]; converts losslessly
/// to and from `prost_types::Timestamp` at the wire boundary.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize, Default)]
pub struct WireTimestamp {
    pub seconds: i64,
    pub nanos: i32,
}

impl From<WireTimestamp> for prost_types::Timestamp {
    fn from(value: WireTimestamp) -> Self {
        Self {
            seconds: value.seconds,
            nanos: value.nanos,
        }
    }
}

impl From<prost_types::Timestamp> for WireTimestamp {
    fn from(value: prost_types::Timestamp) -> Self {
        Self {
            seconds: value.seconds,
            nanos: value.nanos,
        }
    }
}

/// Final envelope data structure
#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(from = "StoredEnvelope")]
pub struct EnvelopeData {
    pub message_id: String,
    pub idempotency_token: String,
    pub producer_id: String,
    pub correlation_id: String,
    #[serde(default)]
    pub parent_correlation_id: String,
    pub sequence_number: u64,
    pub retry_count: u32,
    pub message_type: i32,
    pub content_type: String,
    pub content_length: u64,
    pub repo_id: String,
    pub worktree_id: String,
    pub hlc_timestamp: String,
    /// Wire timestamp; None when the sender omitted it. Presence is
    /// round-tripped explicitly instead of being fabricated (R9).
    pub timestamp: Option<WireTimestamp>,
    pub ttl_ms: u64,
    pub payload: Vec<u8>,
    pub state: i32,
    pub effective_policy_id: String,
    pub audit_proof: Vec<u8>,
    pub audit_policy_id: String,
}

/// [`EnvelopeData`] as any version of the SDK saved it.
///
/// Version 0.6 stored the timestamp in two fields of its own.
#[derive(Deserialize)]
struct StoredEnvelope {
    message_id: String,
    idempotency_token: String,
    producer_id: String,
    correlation_id: String,
    #[serde(default)]
    parent_correlation_id: String,
    sequence_number: u64,
    retry_count: u32,
    message_type: i32,
    content_type: String,
    content_length: u64,
    repo_id: String,
    worktree_id: String,
    hlc_timestamp: String,
    #[serde(default)]
    timestamp: Option<WireTimestamp>,
    ttl_ms: u64,
    payload: Vec<u8>,
    state: i32,
    effective_policy_id: String,
    audit_proof: Vec<u8>,
    audit_policy_id: String,
    timestamp_seconds: Option<i64>,
    timestamp_nanos: Option<i32>,
}

impl From<StoredEnvelope> for EnvelopeData {
    fn from(stored: StoredEnvelope) -> Self {
        let old_timestamp = stored.timestamp_seconds.map(|seconds| WireTimestamp {
            seconds,
            nanos: stored.timestamp_nanos.unwrap_or_default(),
        });
        Self {
            message_id: stored.message_id,
            idempotency_token: stored.idempotency_token,
            producer_id: stored.producer_id,
            correlation_id: stored.correlation_id,
            parent_correlation_id: stored.parent_correlation_id,
            sequence_number: stored.sequence_number,
            retry_count: stored.retry_count,
            message_type: stored.message_type,
            content_type: stored.content_type,
            content_length: stored.content_length,
            repo_id: stored.repo_id,
            worktree_id: stored.worktree_id,
            hlc_timestamp: stored.hlc_timestamp,
            timestamp: stored.timestamp.or(old_timestamp),
            ttl_ms: stored.ttl_ms,
            payload: stored.payload,
            state: stored.state,
            effective_policy_id: stored.effective_policy_id,
            audit_proof: stored.audit_proof,
            audit_policy_id: stored.audit_policy_id,
        }
    }
}

impl EnvelopeData {
    /// Extract JSON payload from envelope
    pub fn json_payload<T: for<'de> Deserialize<'de>>(&self) -> Result<T, serde_json::Error> {
        serde_json::from_slice(&self.payload)
    }

    /// Get payload as string
    pub fn string_payload(&self) -> Result<String, std::string::FromUtf8Error> {
        String::from_utf8(self.payload.clone())
    }
}

/// Convert SDK data to the canonical wire message. Policy/audit fields remain local.
impl From<&EnvelopeData> for crate::proto::sw4rm::common::Envelope {
    fn from(envelope: &EnvelopeData) -> Self {
        Self {
            message_id: envelope.message_id.clone(),
            idempotency_token: envelope.idempotency_token.clone(),
            producer_id: envelope.producer_id.clone(),
            correlation_id: envelope.correlation_id.clone(),
            parent_correlation_id: envelope.parent_correlation_id.clone(),
            sequence_number: envelope.sequence_number,
            retry_count: envelope.retry_count,
            message_type: envelope.message_type,
            content_type: envelope.content_type.clone(),
            content_length: envelope.content_length,
            repo_id: envelope.repo_id.clone(),
            worktree_id: envelope.worktree_id.clone(),
            hlc_timestamp: envelope.hlc_timestamp.clone(),
            ttl_ms: envelope.ttl_ms,
            timestamp: envelope.timestamp.map(Into::into),
            payload: envelope.payload.clone(),
            state: envelope.state,
        }
    }
}

impl From<crate::proto::sw4rm::common::Envelope> for EnvelopeData {
    fn from(envelope: crate::proto::sw4rm::common::Envelope) -> Self {
        Self {
            message_id: envelope.message_id,
            idempotency_token: envelope.idempotency_token,
            producer_id: envelope.producer_id,
            correlation_id: envelope.correlation_id,
            parent_correlation_id: envelope.parent_correlation_id,
            sequence_number: envelope.sequence_number,
            retry_count: envelope.retry_count,
            message_type: envelope.message_type,
            content_type: envelope.content_type,
            content_length: envelope.content_length,
            repo_id: envelope.repo_id,
            worktree_id: envelope.worktree_id,
            hlc_timestamp: envelope.hlc_timestamp,
            ttl_ms: envelope.ttl_ms,
            timestamp: envelope.timestamp.map(Into::into),
            payload: envelope.payload,
            state: envelope.state,
            effective_policy_id: String::new(),
            audit_proof: Vec::new(),
            audit_policy_id: String::new(),
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn test_envelope_builder_basic_creation() {
        let envelope = EnvelopeBuilder::new(
            "test-agent".to_string(),
            crate::constants::message_type::DATA,
        )
        .build();

        assert_eq!(envelope.producer_id, "test-agent");
        assert_eq!(envelope.message_type, crate::constants::message_type::DATA);
        assert!(!envelope.message_id.is_empty());
        // idempotency_token is optional; may be empty by default
        assert!(envelope.sequence_number > 0);
        assert_eq!(envelope.retry_count, 0);
    }

    #[test]
    fn test_envelope_builder_with_payload() {
        let test_payload = b"Hello, World!".to_vec();
        let envelope = EnvelopeBuilder::new(
            "test-agent".to_string(),
            crate::constants::message_type::DATA,
        )
        .with_payload(test_payload.clone())
        .build();

        assert_eq!(envelope.payload, test_payload);
        assert_eq!(envelope.content_length, test_payload.len() as u64);
        assert_eq!(envelope.content_type, "application/octet-stream");
    }

    #[test]
    fn test_envelope_builder_with_json_payload() {
        let test_data = json!({
            "message": "Hello, JSON!",
            "timestamp": "2024-01-01T00:00:00Z",
            "data": [1, 2, 3, 4, 5]
        });

        let envelope = EnvelopeBuilder::new(
            "test-agent".to_string(),
            crate::constants::message_type::DATA,
        )
        .with_json_payload(&test_data)
        .unwrap()
        .build();

        assert_eq!(envelope.content_type, "application/json");
        assert!(envelope.content_length > 0);
        assert!(!envelope.payload.is_empty());

        // Verify we can deserialize back to the original data
        let deserialized: serde_json::Value = envelope.json_payload().unwrap();
        assert_eq!(deserialized, test_data);
    }

    #[test]
    fn test_envelope_serialization_roundtrip() {
        let original_data = json!({
            "message": "Test serialization",
            "nested": {"value": 42, "array": [1, 2, 3]}
        });

        let envelope = EnvelopeBuilder::new(
            "serialize-test".to_string(),
            crate::constants::message_type::DATA,
        )
        .with_json_payload(&original_data)
        .unwrap()
        .build();

        // Serialize to JSON
        let serialized = serde_json::to_string(&envelope).unwrap();

        // Deserialize back
        let deserialized: EnvelopeData = serde_json::from_str(&serialized).unwrap();

        // Verify all fields match
        assert_eq!(deserialized.message_id, envelope.message_id);
        assert_eq!(deserialized.producer_id, envelope.producer_id);
        assert_eq!(deserialized.message_type, envelope.message_type);
        assert_eq!(deserialized.payload, envelope.payload);
    }

    #[test]
    fn each_producer_numbers_its_messages() {
        let number = |producer: &str| {
            let envelope = EnvelopeBuilder::new(producer.to_string(), 2).build();
            envelope.sequence_number
        };
        assert_eq!([number("seq-a"), number("seq-a")], [1, 2]);
        assert_eq!([number("seq-b"), number("seq-a")], [1, 3]);
    }

    #[test]
    fn a_saved_envelope_keeps_its_timestamp() {
        let envelope = EnvelopeBuilder::new("a".to_string(), 2).build();
        let timestamp = WireTimestamp {
            seconds: 12,
            nanos: 34,
        };
        let mut saved = serde_json::to_value(&envelope).unwrap();
        saved["timestamp"] = json!({"seconds": 12, "nanos": 34});
        let loaded: EnvelopeData = serde_json::from_value(saved.clone()).unwrap();
        assert_eq!(loaded.timestamp, Some(timestamp));

        // As 0.6 saved it.
        let old = saved.as_object_mut().unwrap();
        old.remove("timestamp");
        old.insert("timestamp_seconds".to_string(), json!(12));
        old.insert("timestamp_nanos".to_string(), json!(34));
        let loaded: EnvelopeData = serde_json::from_value(saved).unwrap();
        assert_eq!(loaded.timestamp, Some(timestamp));
        assert_eq!(loaded.message_id, envelope.message_id);
    }

    #[test]
    fn test_envelope_payload_extraction_methods() {
        // Test with JSON payload
        let json_data = json!({"message": "JSON test", "number": 42});
        let json_envelope = EnvelopeBuilder::new(
            "test-agent".to_string(),
            crate::constants::message_type::DATA,
        )
        .with_json_payload(&json_data)
        .unwrap()
        .build();

        let extracted_json: serde_json::Value = json_envelope.json_payload().unwrap();
        assert_eq!(extracted_json, json_data);
    }

    #[test]
    fn test_envelope_error_handling() {
        // Test invalid JSON payload extraction
        let bad_json_envelope = EnvelopeBuilder::new(
            "test-agent".to_string(),
            crate::constants::message_type::DATA,
        )
        .with_payload(b"invalid json {".to_vec())
        .with_content_type("application/json".to_string())
        .build();

        let json_result: Result<serde_json::Value, _> = bad_json_envelope.json_payload();
        assert!(json_result.is_err());

        // But string extraction should still work
        let string_result = bad_json_envelope.string_payload();
        assert!(string_result.is_ok());
        assert_eq!(string_result.unwrap(), "invalid json {");
    }
}
