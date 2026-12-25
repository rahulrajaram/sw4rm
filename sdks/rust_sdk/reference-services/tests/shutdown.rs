//! The services exit cleanly when asked to stop, even with agents connected.

use std::net::TcpListener;
use std::process::{Child, Command, ExitStatus};
use std::time::Duration;
use sw4rm_sdk::clients::RouterClient;
use tokio::time::{sleep, timeout};

const LIMIT: Duration = Duration::from_secs(120);

/// Stops the service if a test fails.
struct Service(Child);

impl Drop for Service {
    fn drop(&mut self) {
        let _ = self.0.kill();
        let _ = self.0.wait();
    }
}

fn start(program: &str, port_variable: &str) -> (Service, u16) {
    let free = TcpListener::bind("127.0.0.1:0").unwrap();
    let port = free.local_addr().unwrap().port();
    drop(free);
    let child = Command::new(program)
        .env(port_variable, port.to_string())
        .spawn()
        .unwrap();
    (Service(child), port)
}

async fn wait_until_listening(port: u16) {
    timeout(LIMIT, async {
        while tokio::net::TcpStream::connect(("127.0.0.1", port))
            .await
            .is_err()
        {
            sleep(Duration::from_millis(10)).await;
        }
    })
    .await
    .expect("the service must start");
}

async fn stop(service: &mut Service, signal: &str) -> ExitStatus {
    let pid = service.0.id().to_string();
    assert!(Command::new("kill")
        .args([signal, &pid])
        .status()
        .unwrap()
        .success());
    timeout(LIMIT, async {
        loop {
            if let Some(status) = service.0.try_wait().unwrap() {
                return status;
            }
            sleep(Duration::from_millis(10)).await;
        }
    })
    .await
    .expect("the service must stop")
}

#[tokio::test]
async fn services_exit_cleanly_on_either_signal() {
    for (program, port_variable) in [
        (env!("CARGO_BIN_EXE_router-service"), "ROUTER_PORT"),
        (env!("CARGO_BIN_EXE_registry-service"), "REGISTRY_PORT"),
    ] {
        for signal in ["-TERM", "-INT"] {
            let (mut service, port) = start(program, port_variable);
            wait_until_listening(port).await;
            let status = stop(&mut service, signal).await;
            assert!(status.success(), "{program} {signal}: {status}");
        }
    }
}

#[tokio::test]
async fn an_open_message_stream_does_not_block_shutdown() {
    let (mut service, port) = start(env!("CARGO_BIN_EXE_router-service"), "ROUTER_PORT");
    wait_until_listening(port).await;
    let mut client = RouterClient::new(&format!("http://127.0.0.1:{port}"))
        .await
        .unwrap();
    let _stream = client.stream_incoming("agent").await.unwrap();
    assert!(stop(&mut service, "-TERM").await.success());
}
