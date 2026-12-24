//! The default activity file is a bare name in the working directory. This is
//! the only test in this binary because it changes the working directory.

use sw4rm_sdk::activity_buffer::PersistentActivityBuffer;

#[test]
fn default_activity_file_saves_and_reloads() {
    let dir = tempfile::tempdir().unwrap();
    std::env::set_current_dir(dir.path()).unwrap();

    let buffer = PersistentActivityBuffer::new(10, None).unwrap();
    buffer
        .record_incoming(serde_json::json!({"message_id": "m1"}))
        .unwrap();
    buffer
        .flush()
        .expect("saving to the default file must succeed");
    drop(buffer);

    let reloaded = PersistentActivityBuffer::new(10, None).unwrap();
    assert!(reloaded.get("m1").unwrap().is_some());
}
