//! The stop script may signal a process only while it is still our service.
#![cfg(unix)]

use std::os::unix::process::ExitStatusExt;
use std::path::Path;
use std::process::{Child, Command};
use std::time::{Duration, Instant};

/// Start a stand-in service that runs `on_term` when it is asked to stop.
fn start(dir: &Path, name: &str, on_term: &str) -> Child {
    let script = dir.join(name);
    let ready = dir.join(format!("{name}.ready"));
    let body = format!(
        "trap '{on_term}' TERM\n: > '{}'\nwhile :; do sleep 0.05; done\n",
        ready.display()
    );
    std::fs::write(&script, body).unwrap();
    let child = Command::new("bash").arg(&script).spawn().unwrap();
    let deadline = Instant::now() + Duration::from_secs(120);
    while !ready.exists() {
        assert!(Instant::now() < deadline, "{name} did not start");
        std::thread::sleep(Duration::from_millis(5));
    }
    std::fs::write(dir.join("service.pid"), child.id().to_string()).unwrap();
    child
}

/// Stop whatever `service.pid` names, treating `dir/service` as our service.
fn stop(dir: &Path) {
    let library = concat!(env!("CARGO_MANIFEST_DIR"), "/scripts/lib.sh");
    let status = Command::new("bash")
        .args([
            "-ec",
            r#"source "$0"; stop_from_pidfile "$1" "$2""#,
        ])
        .arg(library)
        .arg(dir.join("service.pid"))
        .arg(format!("{}/service$", dir.display()))
        .status()
        .unwrap();
    assert!(status.success());
    assert!(!dir.join("service.pid").exists());
}

fn assert_survived(mut child: Child) {
    let status = child.try_wait().unwrap();
    child.kill().unwrap();
    child.wait().unwrap();
    assert!(status.is_none(), "an unrelated process was stopped");
}

#[test]
fn a_service_that_ignores_term_is_killed() {
    let dir = tempfile::tempdir().unwrap();
    let mut service = start(dir.path(), "service", ":");
    stop(dir.path());
    assert_eq!(service.wait().unwrap().signal(), Some(9));
}

#[test]
fn a_service_without_a_pidfile_is_left_alone() {
    let dir = tempfile::tempdir().unwrap();
    let service = start(dir.path(), "service", "exit");
    std::fs::remove_file(dir.path().join("service.pid")).unwrap();
    stop(dir.path());
    assert_survived(service);
}

#[test]
fn a_port_counts_as_used_only_while_something_listens() {
    let library = concat!(env!("CARGO_MANIFEST_DIR"), "/scripts/lib.sh");
    let is_open = |port: u16| {
        Command::new("bash")
            .args(["-c", r#"source "$0"; port_is_open "$1""#, library])
            .arg(port.to_string())
            .status()
            .unwrap()
            .success()
    };
    let listener = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
    let port = listener.local_addr().unwrap().port();
    let client = std::net::TcpStream::connect(("127.0.0.1", port)).unwrap();
    assert!(is_open(port));
    assert!(!is_open(client.local_addr().unwrap().port()));
}

#[test]
fn a_stale_pidfile_does_not_stop_another_process() {
    let dir = tempfile::tempdir().unwrap();
    let other = start(dir.path(), "unrelated", "exit");
    stop(dir.path());
    assert_survived(other);
}

#[test]
fn a_pid_reused_after_term_is_not_killed() {
    let dir = tempfile::tempdir().unwrap();
    // On TERM the PID starts belonging to a different program.
    let reused = start(dir.path(), "service", "exec sleep 60");
    stop(dir.path());
    assert_survived(reused);
}
