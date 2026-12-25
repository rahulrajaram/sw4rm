//! The router binary, as seen by a client that is not the SDK's own runtime.

use std::io::{BufRead, BufReader};
use std::net::TcpListener;
use std::process::{Child, Command, Stdio};
use std::time::Duration;
use sw4rm_services::proto::sw4rm::common::{Envelope, MessageType};
use sw4rm_services::proto::sw4rm::router::router_service_client::RouterServiceClient;
use sw4rm_services::proto::sw4rm::router::{
    DeliveryAckRequest, SendMessageRequest, StreamItem, StreamRequest,
};
use tokio::time::timeout;
use tonic::transport::Channel;
use tonic::Streaming;
use tonic_health::pb::health_client::HealthClient;
use tonic_health::pb::HealthCheckRequest;

const LIMIT: Duration = Duration::from_secs(120);

/// Stops the service if a test fails.
struct Service(Child);

impl Drop for Service {
    fn drop(&mut self) {
        let _ = self.0.kill();
        let _ = self.0.wait();
    }
}

/// Start the router on a port that the system chooses, and read the port from its log.
fn start_router() -> (Service, String) {
    start(env!("CARGO_BIN_EXE_router-service"), "ROUTER_PORT")
}

fn start(program: &str, port_setting: &str) -> (Service, String) {
    let mut child = Command::new(program)
        .env(port_setting, "0")
        .env("NO_COLOR", "1")
        .stdout(Stdio::piped())
        .spawn()
        .unwrap();
    let log = BufReader::new(child.stdout.take().unwrap());
    let service = Service(child);
    let mut lines = log.lines().map(Result::unwrap);
    let line = lines.find(|line| line.contains("listening on ")).unwrap();
    std::thread::spawn(move || lines.for_each(drop));
    let address = line.rsplit("listening on ").next().unwrap().to_string();
    assert!(address.starts_with("127.0.0.1:"), "{address}");
    (service, format!("http://{address}"))
}

async fn subscribe(client: &mut RouterServiceClient<Channel>, id: &str) -> Streaming<StreamItem> {
    let request = StreamRequest {
        agent_id: id.to_string(),
    };
    client.stream_incoming(request).await.unwrap().into_inner()
}

async fn next(stream: &mut Streaming<StreamItem>) -> (String, i64) {
    let item = timeout(LIMIT, stream.message()).await.unwrap().unwrap();
    let item = item.unwrap();
    (item.msg.unwrap().message_id, item.seq)
}

async fn send(client: &mut RouterServiceClient<Channel>, id: &str) -> bool {
    let msg = Envelope {
        message_id: id.to_string(),
        producer_id: "sender".to_string(),
        message_type: MessageType::Data as i32,
        ..Default::default()
    };
    let answer = client.send_message(SendMessageRequest { msg: Some(msg) });
    answer.await.unwrap().into_inner().accepted
}

#[tokio::test]
async fn a_delivery_is_recorded_once_and_repeated_until_then() {
    let (_service, address) = start_router();
    let mut client = RouterServiceClient::connect(address).await.unwrap();
    assert!(!send(&mut client, "nobody-is-there").await);

    let mut stream = subscribe(&mut client, "agent").await;
    assert!(send(&mut client, "m1").await);
    let first = next(&mut stream).await;
    assert_eq!(first.0, "m1");
    drop(stream);

    let mut stream = subscribe(&mut client, "agent").await;
    assert_eq!(next(&mut stream).await, first);
    for expected in [true, false] {
        let ack = DeliveryAckRequest {
            agent_id: "agent".to_string(),
            seq: first.1,
            message_id: first.0.clone(),
            ..Default::default()
        };
        let answer = client.ack_delivery(ack).await.unwrap().into_inner();
        assert_eq!(answer.recorded, expected);
    }
}

#[tokio::test]
async fn the_router_answers_the_health_check() {
    let (_service, address) = start_router();
    let channel = Channel::from_shared(address).unwrap().connect().await.unwrap();
    let mut health = HealthClient::new(channel);
    let answer = health.check(HealthCheckRequest::default()).await;
    assert_eq!(answer.unwrap().into_inner().status, 1);
}

#[test]
fn a_service_that_cannot_listen_says_what_to_change() {
    let taken = TcpListener::bind("127.0.0.1:0").unwrap();
    let port = taken.local_addr().unwrap().port().to_string();
    for (port, expected) in [
        (port.as_str(), format!("127.0.0.1:{port}")),
        ("70000", "ROUTER_PORT=\"70000\"".to_string()),
    ] {
        let output = Command::new(env!("CARGO_BIN_EXE_router-service"))
            .env("ROUTER_PORT", port)
            .env("NO_COLOR", "1")
            .output()
            .unwrap();
        let log = String::from_utf8_lossy(&output.stdout);
        assert!(!output.status.success());
        assert!(log.contains(&expected) && log.contains("ROUTER_PORT"), "{log}");
        assert!(!log.contains("listening on"), "{log}");
    }
}

#[test]
fn start_services_reads_the_same_settings() {
    for setting in ["REGISTRY_PORT", "ROUTER_PORT"] {
        let output = Command::new(env!("CARGO_BIN_EXE_start-services"))
            .env("REGISTRY_PORT", "0")
            .env("ROUTER_PORT", "0")
            .env(setting, "70000")
            .env("NO_COLOR", "1")
            .output()
            .unwrap();
        let log = String::from_utf8_lossy(&output.stdout);
        assert!(!output.status.success());
        assert!(log.contains(&format!("{setting}=\"70000\"")), "{log}");
    }
}

#[tokio::test]
async fn a_demo_agent_asks_no_llm_without_the_operator() {
    let (_router, router) = start_router();
    let (_registry, registry) = start(env!("CARGO_BIN_EXE_registry-service"), "REGISTRY_PORT");
    let port = |address: &str| address.rsplit(':').next().unwrap().to_string();
    let folder = std::env::temp_dir().join(format!("sw4rm-agent-{}", uuid::Uuid::new_v4()));
    std::fs::create_dir(&folder).unwrap();
    let agent = Command::new(env!("CARGO_BIN_EXE_backend-agent"))
        .env("ROUTER_HOST", "127.0.0.1")
        .env("ROUTER_PORT", port(&router))
        .env("REGISTRY_HOST", "127.0.0.1")
        .env("REGISTRY_PORT", port(&registry))
        .env("CLAUDE_CLI", "/nonexistent")
        .env_remove("SW4RM_DEMO_ALLOW_LLM")
        .current_dir(&folder)
        .spawn()
        .unwrap();
    let _agent = Service(agent);

    let mut client = RouterServiceClient::connect(router).await.unwrap();
    let mut stream = subscribe(&mut client, "user").await;
    let command = Envelope {
        message_id: "command".to_string(),
        producer_id: "user".to_string(),
        message_type: MessageType::Control as i32,
        content_type: "application/vnd.sw4rm.scheduler.command+json;v=1".to_string(),
        payload: br#"{"to": "backend", "stage": "generate"}"#.to_vec(),
        ..Default::default()
    };
    // Refused until the agent has opened its stream.
    let sent = async {
        loop {
            let msg = Some(command.clone());
            let answer = client.send_message(SendMessageRequest { msg }).await;
            if answer.unwrap().into_inner().accepted {
                break;
            }
            tokio::time::sleep(Duration::from_millis(100)).await;
        }
    };
    timeout(LIMIT, sent).await.unwrap();
    let item = timeout(LIMIT, stream.message()).await.unwrap().unwrap();
    let report = item.unwrap().msg.unwrap().payload;
    std::fs::remove_dir_all(&folder).unwrap();
    assert!(String::from_utf8(report).unwrap().contains("llm_disabled"));
}
