//! The other SDKs lock an activity file through an abstract socket of this name.
//!
//! This is one test in a file of its own: it changes the working directory, and a
//! process that a parallel test starts could hold a socket open for a moment.
#![cfg(target_os = "linux")]

use std::io::ErrorKind;
use std::os::{linux::net::SocketAddrExt, unix::fs::symlink, unix::net};
use std::path::Path;
use sw4rm_sdk::persistence::{JsonFilePersistence, PersistenceBackend};

/// The name as other tools compute it from a directory and a file name.
fn lock_name(directory: &Path, file: &str) -> String {
    let script = r#"printf %s "$(stat -L -c %d:%i "$1"):$2" | sha256sum | cut -c 1-64"#;
    let output = std::process::Command::new("sh")
        .args(["-c", script, "sh"])
        .arg(directory)
        .arg(file)
        .output()
        .unwrap();
    format!("sw4rm-{}", String::from_utf8(output.stdout).unwrap().trim())
}

#[test]
fn an_activity_file_has_one_user_among_all_sdks() {
    let dir = tempfile::tempdir().unwrap();
    let real = dir.path().join("real");
    std::fs::create_dir_all(real.join("x")).unwrap();
    symlink(&real, dir.path().join("link")).unwrap();
    // The name of the file counts, not what it links to.
    symlink("elsewhere", real.join("a.json")).unwrap();
    std::env::set_current_dir(&real).unwrap();

    let name = lock_name(&real, "a.json");
    let other_sdk = || {
        let address = net::SocketAddr::from_abstract_name(&name).unwrap();
        net::UnixListener::bind_addr(&address)
    };
    let absolute = dir.path().join("link/a.json");
    for path in [absolute.as_path(), Path::new("a.json"), Path::new("x/.././a.json")] {
        let held = other_sdk().unwrap();
        let mut store = JsonFilePersistence::new(path);
        let error = store.lock().unwrap_err().to_string();
        assert!(error.contains("a.json is already open"), "{error}");

        drop(held);
        store.lock().unwrap();
        assert_eq!(other_sdk().unwrap_err().kind(), ErrorKind::AddrInUse);
        drop(store);
    }
    other_sdk().unwrap();
}
