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

//! Audit proof extension for SW4RM protocol.
//!
//! This module provides audit trail capabilities with optional proof generation
//! and verification, inspired by ZK-MCP research.

use hmac::{Hmac, Mac};
use sha2::{Digest, Sha256};
use std::collections::HashMap;
use uuid::Uuid;

use crate::envelope::EnvelopeData;
use crate::{Error, Result};

const SIMPLE_HASH: &str = "simple_hash";
const HMAC_SHA256: &str = "hmac_sha256";

/// Represents a cryptographic or logical proof for an audit event.
#[derive(Debug, Clone, PartialEq)]
pub struct AuditProof {
    /// Unique identifier for this proof
    pub proof_id: String,
    /// Type of proof ("simple_hash", "hmac_sha256", "noop", or your own)
    pub proof_type: String,
    /// The actual proof data as bytes
    pub proof_data: Vec<u8>,
    /// Timestamp when the proof was created (HLC or unix ms)
    pub created_at: String,
    /// Set by the application; the SDK's checks do not read it
    pub verified: bool,
    /// Who performed the action, covered by the proof
    pub actor_id: String,
    /// What was done to the envelope, covered by the proof
    pub action: String,
}

impl AuditProof {
    /// Create a new AuditProof
    pub fn new(
        proof_id: String,
        proof_type: String,
        proof_data: Vec<u8>,
        created_at: String,
    ) -> Self {
        Self {
            proof_id,
            proof_type,
            proof_data,
            created_at,
            verified: false,
            actor_id: String::new(),
            action: String::new(),
        }
    }

    /// Create a no-op proof. It proves nothing, and only [`NoOpAuditor`]
    /// accepts it.
    pub fn noop() -> Self {
        Self {
            proof_id: Uuid::new_v4().to_string(),
            proof_type: "noop".to_string(),
            proof_data: Vec::new(),
            created_at: chrono::Utc::now().timestamp_millis().to_string(),
            verified: true,
            actor_id: String::new(),
            action: String::new(),
        }
    }
}

/// Defines audit requirements for envelope processing.
#[derive(Debug, Clone, PartialEq)]
pub struct AuditPolicy {
    /// Unique identifier for this policy
    pub policy_id: String,
    /// Whether proof is required for this policy
    pub require_proof: bool,
    /// Level of verification required (e.g., "none", "basic", "strict")
    pub verification_level: String,
    /// How many days to retain audit records
    pub retention_days: i32,
}

impl Default for AuditPolicy {
    fn default() -> Self {
        Self {
            policy_id: String::new(),
            require_proof: false,
            verification_level: "none".to_string(),
            retention_days: 90,
        }
    }
}

/// Represents a complete audit record for an envelope action.
#[derive(Debug, Clone, PartialEq)]
pub struct AuditRecord {
    /// Unique identifier for this audit record
    pub record_id: String,
    /// The message_id of the envelope being audited
    pub envelope_id: String,
    /// The action performed (e.g., "send", "receive", "process")
    pub action: String,
    /// ID of the agent/component that performed the action
    pub actor_id: String,
    /// When the action occurred (HLC or unix ms)
    pub timestamp: String,
    /// Optional proof associated with this action
    pub proof: Option<AuditProof>,
}

impl AuditRecord {
    /// Create a new AuditRecord
    pub fn new(
        envelope_id: String,
        action: String,
        actor_id: String,
        proof: Option<AuditProof>,
    ) -> Self {
        Self {
            record_id: Uuid::new_v4().to_string(),
            envelope_id,
            action,
            actor_id,
            timestamp: chrono::Utc::now().timestamp_millis().to_string(),
            proof,
        }
    }
}

/// Trait for audit implementations
pub trait Auditor: Send + Sync {
    /// Create a proof for an envelope action
    fn create_proof(&self, envelope: &EnvelopeData, action: &str) -> AuditProof;

    /// Verify that a proof was made for an envelope
    fn verify_proof(&self, envelope: &EnvelopeData, proof: &AuditProof) -> bool;

    /// Record an audit event
    fn record(
        &mut self,
        envelope: &EnvelopeData,
        action: &str,
        proof: Option<AuditProof>,
    ) -> AuditRecord;

    /// Query audit records for an envelope
    fn query(&self, envelope_id: &str) -> Vec<AuditRecord>;
}

/// No-op auditor implementation (always succeeds, doesn't store)
#[derive(Debug, Default)]
pub struct NoOpAuditor;

impl NoOpAuditor {
    pub fn new() -> Self {
        Self
    }
}

impl Auditor for NoOpAuditor {
    fn create_proof(&self, _envelope: &EnvelopeData, _action: &str) -> AuditProof {
        AuditProof::noop()
    }

    fn verify_proof(&self, _envelope: &EnvelopeData, _proof: &AuditProof) -> bool {
        true
    }

    fn record(
        &mut self,
        envelope: &EnvelopeData,
        action: &str,
        proof: Option<AuditProof>,
    ) -> AuditRecord {
        AuditRecord::new(
            envelope.message_id.clone(),
            action.to_string(),
            envelope.producer_id.clone(),
            proof,
        )
    }

    fn query(&self, _envelope_id: &str) -> Vec<AuditRecord> {
        Vec::new()
    }
}

/// In-memory auditor. Its records are lost when the process ends.
#[derive(Default)]
pub struct InMemoryAuditor {
    records: HashMap<String, Vec<AuditRecord>>,
    actor_id: Option<String>,
    key: Option<Vec<u8>>,
}

impl std::fmt::Debug for InMemoryAuditor {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("InMemoryAuditor")
            .field("records", &self.records)
            .field("actor_id", &self.actor_id)
            .field("keyed", &self.key.is_some())
            .finish()
    }
}

impl InMemoryAuditor {
    pub fn new() -> Self {
        Self::default()
    }

    /// Name the agent using this auditor.
    ///
    /// The default is the producer of each envelope, which is wrong for an
    /// agent that received it.
    pub fn with_actor(mut self, actor_id: impl Into<String>) -> Self {
        self.actor_id = Some(actor_id.into());
        self
    }

    /// Make and accept keyed proofs only. Without a key anyone can make a valid
    /// proof. An empty key is an error.
    pub fn with_key(mut self, key: impl Into<Vec<u8>>) -> Result<Self> {
        let key = key.into();
        require_key(&key)?;
        self.key = Some(key);
        Ok(self)
    }

    fn actor<'a>(&'a self, envelope: &'a EnvelopeData) -> &'a str {
        self.actor_id.as_deref().unwrap_or(&envelope.producer_id)
    }

    /// Get all records across all envelopes
    pub fn get_all_records(&self) -> Vec<AuditRecord> {
        self.records.values().flatten().cloned().collect()
    }

    /// Clear all audit records
    pub fn clear(&mut self) {
        self.records.clear();
    }
}

impl Auditor for InMemoryAuditor {
    fn create_proof(&self, envelope: &EnvelopeData, action: &str) -> AuditProof {
        let actor_id = self.actor(envelope);
        match &self.key {
            Some(key) => keyed_proof(envelope, actor_id, action, key),
            None => create_simple_proof(envelope, actor_id, action),
        }
    }

    fn verify_proof(&self, envelope: &EnvelopeData, proof: &AuditProof) -> bool {
        match &self.key {
            Some(key) => verify_keyed_proof(envelope, proof, key),
            None => verify_audit_proof(envelope, proof),
        }
    }

    fn record(
        &mut self,
        envelope: &EnvelopeData,
        action: &str,
        proof: Option<AuditProof>,
    ) -> AuditRecord {
        let record = AuditRecord::new(
            envelope.message_id.clone(),
            action.to_string(),
            self.actor(envelope).to_string(),
            proof,
        );

        self.records
            .entry(envelope.message_id.clone())
            .or_default()
            .push(record.clone());

        record
    }

    fn query(&self, envelope_id: &str) -> Vec<AuditRecord> {
        self.records.get(envelope_id).cloned().unwrap_or_default()
    }
}

/// Join parts with their lengths, so that no two part lists look the same.
fn frame<'a>(parts: impl IntoIterator<Item = &'a [u8]>) -> Vec<u8> {
    let mut framed = Vec::new();
    for part in parts {
        framed.extend((part.len() as u64).to_be_bytes());
        framed.extend(part);
    }
    framed
}

fn envelope_digest(envelope: &EnvelopeData) -> [u8; 32] {
    // Naming every field makes a new one a compile error here until someone
    // decides whether proofs cover it.
    let EnvelopeData {
        message_id,
        idempotency_token,
        producer_id,
        correlation_id,
        parent_correlation_id,
        sequence_number,
        retry_count,
        message_type,
        content_type,
        content_length,
        repo_id,
        worktree_id,
        hlc_timestamp,
        timestamp,
        ttl_ms,
        payload,
        // Changes while the message is being handled.
        state: _,
        // Local to this SDK, so a receiver never sees them.
        effective_policy_id: _,
        audit_proof: _,
        audit_policy_id: _,
    } = envelope;
    let (seconds, nanos) = timestamp
        .map(|t| (t.seconds.to_string(), t.nanos.to_string()))
        .unwrap_or_default();
    Sha256::digest(frame([
        b"sw4rm-envelope-v1".as_slice(),
        message_id.as_bytes(),
        idempotency_token.as_bytes(),
        producer_id.as_bytes(),
        correlation_id.as_bytes(),
        parent_correlation_id.as_bytes(),
        sequence_number.to_string().as_bytes(),
        retry_count.to_string().as_bytes(),
        message_type.to_string().as_bytes(),
        content_type.as_bytes(),
        content_length.to_string().as_bytes(),
        repo_id.as_bytes(),
        worktree_id.as_bytes(),
        hlc_timestamp.as_bytes(),
        ttl_ms.to_string().as_bytes(),
        seconds.as_bytes(),
        nanos.as_bytes(),
        payload,
    ]))
    .into()
}

/// Hash the wire fields of an envelope, except its delivery `state`.
pub fn compute_envelope_hash(envelope: &EnvelopeData) -> String {
    hex::encode(envelope_digest(envelope))
}

/// The bytes a proof is computed over. Every SDK builds the same ones; see
/// `tests/conformance_vectors/README.md`.
fn proof_message(envelope: &EnvelopeData, proof: &AuditProof) -> Vec<u8> {
    frame([
        b"sw4rm-audit-proof-v1".as_slice(),
        &envelope_digest(envelope),
        proof.proof_id.as_bytes(),
        proof.actor_id.as_bytes(),
        proof.action.as_bytes(),
        proof.created_at.as_bytes(),
    ])
}

fn require_key(key: &[u8]) -> Result<()> {
    if key.is_empty() {
        return Err(Error::Validation(
            "an audit proof key must not be empty".to_string(),
        ));
    }
    Ok(())
}

fn keyed(key: &[u8], message: &[u8]) -> Hmac<Sha256> {
    Hmac::<Sha256>::new_from_slice(key)
        .expect("HMAC accepts a key of any length")
        .chain_update(message)
}

fn unsigned_proof(proof_type: &str, actor_id: &str, action: &str) -> AuditProof {
    AuditProof {
        actor_id: actor_id.to_string(),
        action: action.to_string(),
        ..AuditProof::new(
            Uuid::new_v4().to_string(),
            proof_type.to_string(),
            Vec::new(),
            chrono::Utc::now().timestamp_millis().to_string(),
        )
    }
}

/// Record that `actor_id` performed `action` on this exact envelope.
///
/// The proof is a plain hash. It shows that the envelope, actor, action or time
/// was changed by accident or mixed up, but anyone who can change them can also
/// make a new proof. Use [`create_keyed_proof`] to prevent that. Any SDK can
/// check the result.
pub fn create_simple_proof(envelope: &EnvelopeData, actor_id: &str, action: &str) -> AuditProof {
    let mut proof = unsigned_proof(SIMPLE_HASH, actor_id, action);
    proof.proof_data = Sha256::digest(proof_message(envelope, &proof)).to_vec();
    proof
}

/// Like [`create_simple_proof`], but only holders of `key` can make one.
///
/// Every holder can, so a shared key does not show which of them did. Use a
/// random key of at least 32 bytes. An empty key is an error.
pub fn create_keyed_proof(
    envelope: &EnvelopeData,
    actor_id: &str,
    action: &str,
    key: &[u8],
) -> Result<AuditProof> {
    require_key(key)?;
    Ok(keyed_proof(envelope, actor_id, action, key))
}

fn keyed_proof(envelope: &EnvelopeData, actor_id: &str, action: &str, key: &[u8]) -> AuditProof {
    let mut proof = unsigned_proof(HMAC_SHA256, actor_id, action);
    let mac = keyed(key, &proof_message(envelope, &proof));
    proof.proof_data = mac.finalize().into_bytes().to_vec();
    proof
}

/// Check that a simple proof matches this envelope and its own details.
///
/// A no-op proof proves nothing and is rejected. So is a keyed proof, which
/// needs [`verify_keyed_proof`].
pub fn verify_audit_proof(envelope: &EnvelopeData, proof: &AuditProof) -> bool {
    proof.proof_type == SIMPLE_HASH
        && proof.proof_data == Sha256::digest(proof_message(envelope, proof)).as_slice()
}

/// Check that a holder of `key` made this proof for this envelope.
///
/// A simple proof is rejected, so nobody can swap one in for a keyed proof. An
/// empty key verifies nothing.
pub fn verify_keyed_proof(envelope: &EnvelopeData, proof: &AuditProof, key: &[u8]) -> bool {
    proof.proof_type == HMAC_SHA256
        && !key.is_empty()
        && keyed(key, &proof_message(envelope, proof))
            .verify_slice(&proof.proof_data)
            .is_ok()
}

#[cfg(test)]
mod tests {
    // Proofs are tested through the public API in tests/audit_proofs.rs.
    use super::*;
    use crate::constants::message_type;
    use crate::envelope::EnvelopeBuilder;

    fn envelope(producer_id: &str) -> EnvelopeData {
        EnvelopeBuilder::new(producer_id.to_string(), message_type::DATA).build()
    }

    #[test]
    fn default_policy_requires_no_proof() {
        let policy = AuditPolicy::default();

        assert!(policy.policy_id.is_empty());
        assert!(!policy.require_proof);
        assert_eq!(policy.verification_level, "none");
        assert_eq!(policy.retention_days, 90);
    }

    #[test]
    fn noop_auditor_returns_a_record_but_keeps_none() {
        let mut auditor = NoOpAuditor::new();
        let envelope = envelope("agent-1");

        let record = auditor.record(&envelope, "send", None);

        assert_eq!(record.envelope_id, envelope.message_id);
        assert_eq!(record.action, "send");
        assert_eq!(record.actor_id, "agent-1");
        assert!(record.proof.is_none());
        assert!(auditor.query(&envelope.message_id).is_empty());
    }

    #[test]
    fn inmemory_auditor_keeps_records_in_order_per_envelope() {
        let mut auditor = InMemoryAuditor::new();
        let (first, second) = (envelope("agent-1"), envelope("agent-2"));
        let proof = auditor.create_proof(&first, "send");

        let sent = auditor.record(&first, "send", Some(proof.clone()));
        let received = auditor.record(&first, "receive", None);
        let other = auditor.record(&second, "send", None);

        assert_eq!(sent.proof, Some(proof));
        assert_eq!(auditor.query(&first.message_id), [sent, received]);
        assert_eq!(auditor.query(&second.message_id), [other]);
        assert!(auditor.query("nonexistent-id").is_empty());
        assert_eq!(auditor.get_all_records().len(), 3);

        auditor.clear();
        assert!(auditor.get_all_records().is_empty());
        assert!(auditor.query(&first.message_id).is_empty());
    }
}
