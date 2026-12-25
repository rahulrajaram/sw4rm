//! The default activity file is a bare name in the working directory. This is
//! the only test in this binary because it changes the working directory.

use sw4rm_sdk::activity_buffer::PersistentActivityBuffer;

#[test]
fn default_activity_file_saves_and_reloads() {
    let dir = tempfile::tempdir().unwrap();
    std::env::set_current_dir(dir.path()).unwrap();

    // The name of 0.6.0 and of the Python SDK: not read, not changed.
    std::fs::write("sw4rm_activity.json", "records of another agent").unwrap();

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
    assert!(std::path::Path::new("sw4rm_activity_rust.json").exists());
    let other = std::fs::read_to_string("sw4rm_activity.json").unwrap();
    assert_eq!(other, "records of another agent");
}
