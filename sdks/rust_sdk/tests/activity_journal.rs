//! Saving one ACK stores one record, and a crash at any point keeps saved ACKs.

use serde_json::json;
use std::fs;
use std::path::{Path, PathBuf};
use sw4rm_sdk::activity_buffer::PersistentActivityBuffer;
use sw4rm_sdk::constants::ack_stage::{FULFILLED, RECEIVED, REJECTED};
use sw4rm_sdk::persistence::{JsonFilePersistence, PersistenceBackend};

fn open_sized(path: &Path, max: usize) -> PersistentActivityBuffer {
    let store = Box::new(JsonFilePersistence::new(path));
    PersistentActivityBuffer::new(max, Some(store)).unwrap()
}

fn open(path: &Path) -> PersistentActivityBuffer {
    open_sized(path, 10_000)
}

fn receive(buffer: &PersistentActivityBuffer, id: &str) {
    buffer
        .record_incoming(json!({"message_id": id, "text": "x".repeat(200)}))
        .unwrap();
}

fn fill(buffer: &PersistentActivityBuffer, count: usize) {
    for i in 0..count {
        receive(buffer, &format!("m{i}"));
    }
    buffer.flush().unwrap();
}

fn ack(buffer: &PersistentActivityBuffer, id: &str, stage: i32) {
    buffer
        .ack(&json!({"ack_for_message_id": id, "ack_stage": stage}))
        .unwrap()
        .expect("the message is recorded");
    buffer.flush().unwrap();
}

/// `(message ID, stage)`, oldest first.
fn stages(buffer: &PersistentActivityBuffer) -> Vec<(String, i32)> {
    let mut recent = buffer.recent(10_000).unwrap();
    recent.reverse();
    recent
        .into_iter()
        .map(|r| (r.message_id, r.ack_stage))
        .collect()
}

fn expected(entries: &[(&str, i32)]) -> Vec<(String, i32)> {
    entries.iter().map(|(id, s)| (id.to_string(), *s)).collect()
}

fn journal(path: &Path) -> PathBuf {
    PathBuf::from(format!("{}.journal", path.display()))
}

fn size(path: &Path) -> u64 {
    fs::metadata(path).unwrap().len()
}

#[test]
fn an_ack_writes_its_own_record_only() {
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("activity.json");
    let buffer = open(&path);
    fill(&buffer, 1000);
    let snapshot = fs::read(&path).unwrap();
    ack(&buffer, "m500", FULFILLED);
    assert!(fs::read(&path).unwrap() == snapshot);
    assert!(size(&journal(&path)) < 1000);
    assert_eq!(stages(&open(&path))[500], ("m500".to_string(), FULFILLED));
}

#[test]
fn the_snapshot_is_rewritten_only_after_the_log_has_grown_as_large() {
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("activity.json");
    let buffer = open(&path);
    fill(&buffer, 300);
    let limit = 2 * size(&path);
    let mut rewrites = 0;
    let mut last = fs::read(&path).unwrap();
    for i in 0..900 {
        ack(&buffer, &format!("m{}", i % 300), FULFILLED);
        // A new snapshot removes the log.
        assert!(!journal(&path).exists() || size(&journal(&path)) < limit);
        let now = fs::read(&path).unwrap();
        rewrites += usize::from(now != last);
        last = now;
    }
    assert!((1..=5).contains(&rewrites), "{rewrites} rewrites");
    assert!(stages(&open(&path)).iter().all(|(_, s)| *s == FULFILLED));
}

#[test]
fn changes_restore_exactly_what_the_buffer_held() {
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("activity.json");
    let buffer = open_sized(&path, 4).with_finished_eviction();
    fill(&buffer, 4);
    ack(&buffer, "m1", FULFILLED);
    receive(&buffer, "new"); // drops m1
    receive(&buffer, "m0"); // a redelivery moves to the end
    buffer.flush().unwrap();
    let held = expected(&[("m2", 0), ("m3", 0), ("new", 0), ("m0", 0)]);
    assert_eq!(stages(&buffer), held);
    assert_eq!(stages(&open(&path)), held);
    ack(&buffer, "m2", FULFILLED);
    receive(&buffer, "m1"); // returns after it was dropped
    buffer.flush().unwrap();
    assert_eq!(stages(&open(&path)), stages(&buffer));
}

#[test]
fn a_cut_in_the_log_loses_only_the_unfinished_save() {
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("activity.json");
    let copy = dir.path().join("copy.json");
    let buffer = open(&path);
    fill(&buffer, 3);
    let ends: Vec<_> = (0..3)
        .map(|i| {
            ack(&buffer, &format!("m{i}"), FULFILLED);
            size(&journal(&path)) as usize
        })
        .collect();
    let log = fs::read(journal(&path)).unwrap();
    for cut in (0..=log.len()).step_by(7) {
        fs::copy(&path, &copy).unwrap();
        fs::write(journal(&copy), &log[..cut]).unwrap();
        let restored = open(&copy);
        let found: Vec<_> = stages(&restored).iter().map(|(_, s)| *s).collect();
        let kept: Vec<_> = ends
            .iter()
            .map(|end| if *end <= cut { FULFILLED } else { 0 })
            .collect();
        assert_eq!(found, kept, "cut at {cut}");
        ack(&restored, "m2", REJECTED);
        assert_eq!(stages(&open(&copy))[2].1, REJECTED);
    }
}

#[test]
fn damage_inside_the_log_is_reported() {
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("activity.json");
    let buffer = open(&path);
    fill(&buffer, 1);
    ack(&buffer, "m0", FULFILLED);
    let snapshot = fs::read(&path).unwrap();
    let log = fs::read_to_string(journal(&path)).unwrap();
    let (header, entry) = log.split_once('\n').unwrap();
    for damaged in [
        format!("{header}\n{{\n{entry}"),
        format!("{{}}\n{entry}"),
        format!("{header}\n[]\n"),
        format!("{header}\n{{\"remove\":[],\"put\":[{{}}]}}\n"),
    ] {
        fs::write(&path, &snapshot).unwrap();
        fs::write(journal(&path), damaged).unwrap();
        let error = JsonFilePersistence::new(&path).load_records().unwrap_err();
        assert!(error.to_string().contains("corrupted"), "{error}");
        // A full save must not leave the damaged log in the way.
        let mut store = JsonFilePersistence::new(&path);
        store.save_records(Default::default(), vec![]).unwrap();
        assert_eq!(stages(&open(&path)), []);
    }
}

#[test]
fn a_log_from_an_earlier_snapshot_is_ignored() {
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("activity.json");
    let buffer = open(&path);
    fill(&buffer, 1);
    ack(&buffer, "m0", RECEIVED);
    let stale = fs::read(journal(&path)).unwrap();
    let mut store = JsonFilePersistence::new(&path);
    let (mut records, order) = store.load_records().unwrap();
    records.get_mut("m0").unwrap().ack_stage = FULFILLED;
    store.save_records(records, order).unwrap();
    fs::write(journal(&path), stale).unwrap();
    assert_eq!(stages(&open(&path)), expected(&[("m0", FULFILLED)]));
}

#[test]
fn a_file_deleted_while_running_is_written_again() {
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("activity.json");
    for lost in [path.clone(), journal(&path)] {
        let buffer = open(&path);
        buffer.clear().unwrap();
        fill(&buffer, 2);
        ack(&buffer, "m0", FULFILLED);
        fs::remove_file(lost).unwrap();
        ack(&buffer, "m1", FULFILLED);
        let all = expected(&[("m0", FULFILLED), ("m1", FULFILLED)]);
        assert_eq!(stages(&open(&path)), all);
    }
}
