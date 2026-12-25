//! Text comes back from every file format exactly as it was saved.

use serde_json::json;
use std::collections::HashMap;
use sw4rm_sdk::activity_buffer::PersistentActivityBuffer;
use sw4rm_sdk::persistence::JsonFilePersistence;
use sw4rm_sdk::secrets::backend::SecretsBackend;
use sw4rm_sdk::secrets::backends::file::FileBackend;
use sw4rm_sdk::worktree_state::{JsonWorktreePersistence, PersistentWorktreeState};
use sw4rm_sdk::{EffectivePolicy, JsonFilePolicyStore, PolicyStore, Scope, SecretKey, SecretValue};

/// An emoji, a combining character, a line feed and an escaped quote.
const TEXT: &str = "🙂 e\u{301}\n\"\u{2028}\u{0}";

#[test]
fn activity_snapshot_and_log() {
    let dir = tempfile::tempdir().unwrap();
    let open = || {
        let store = JsonFilePersistence::new(dir.path().join("activity.json"));
        PersistentActivityBuffer::new(10, Some(Box::new(store))).unwrap()
    };
    let buffer = open();
    for id in ["in the snapshot", TEXT] {
        let envelope = json!({"message_id": id, "text": TEXT});
        buffer.record_incoming(envelope).unwrap();
        buffer.flush().unwrap();
    }
    buffer
        .ack(&json!({"ack_for_message_id": TEXT, "ack_stage": 3, "note": TEXT}))
        .unwrap();
    buffer.flush().unwrap();
    drop(buffer);

    let buffer = open();
    let record = buffer.get(TEXT).unwrap().unwrap();
    assert_eq!(
        (record.envelope["text"].as_str(), record.ack_note.as_str()),
        (Some(TEXT), TEXT)
    );
    let first = buffer.get("in the snapshot").unwrap().unwrap();
    assert_eq!(first.envelope["text"], TEXT);
}

#[test]
fn worktree_binding() {
    let dir = tempfile::tempdir().unwrap();
    let open = || {
        let store = JsonWorktreePersistence::new(dir.path().join("worktree.json"));
        PersistentWorktreeState::new(Some(Box::new(store)), None).unwrap()
    };
    let metadata = HashMap::from([(TEXT.to_string(), TEXT.to_string())]);
    open()
        .bind(TEXT.to_string(), TEXT.to_string(), Some(metadata.clone()))
        .unwrap();
    let state = open();
    let binding = state.current().unwrap();
    assert_eq!(
        (binding.repo_id.as_str(), &binding.metadata),
        (TEXT, &metadata)
    );
}

#[test]
fn policy() {
    let dir = tempfile::tempdir().unwrap();
    let store = JsonFilePolicyStore::new(dir.path()).unwrap();
    let mut policy = EffectivePolicy::new(TEXT.to_string());
    policy.escalation.escalation_reasons = vec![TEXT.to_string()];
    store.save_policy(policy).unwrap();
    let store = JsonFilePolicyStore::new(dir.path()).unwrap();
    let loaded = store.get_policy(TEXT).unwrap();
    assert_eq!(loaded.escalation.escalation_reasons, [TEXT]);
}

#[test]
fn secret() {
    let dir = tempfile::tempdir().unwrap();
    let backend = FileBackend::new(Some(dir.path().join("secrets.json"))).unwrap();
    let (scope, key) = (Scope::new(TEXT), SecretKey::new("a.b"));
    let value = SecretValue::new(TEXT).unwrap();
    backend.set(&scope, &key, &value).unwrap();
    assert_eq!(backend.get(&scope, &key).unwrap(), TEXT);
}
