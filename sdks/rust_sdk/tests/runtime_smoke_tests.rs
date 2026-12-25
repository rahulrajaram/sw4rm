#![allow(clippy::type_complexity)]
use sw4rm_sdk::persistence::{JsonFilePersistence, PersistenceBackend};
use sw4rm_sdk::{prelude::*, proto::sw4rm};
use tokio::sync::mpsc;
use tokio_stream::wrappers::UnboundedReceiverStream;
use tonic::{Request, Response, Status};

/// Records which connection each heartbeat arrived on.
#[derive(Debug, Clone, Default)]
struct MockRegistryService {
    heartbeats: std::sync::Arc<std::sync::Mutex<Vec<std::net::SocketAddr>>>,
}

#[tonic::async_trait]
impl sw4rm::registry::registry_service_server::RegistryService for MockRegistryService {
    async fn register_agent(
        &self,
        _request: Request<sw4rm::registry::RegisterAgentRequest>,
    ) -> std::result::Result<Response<sw4rm::registry::RegisterAgentResponse>, Status> {
        Ok(Response::new(sw4rm::registry::RegisterAgentResponse {
            accepted: true,
            reason: String::new(),
        }))
    }
    async fn heartbeat(
        &self,
        request: Request<sw4rm::registry::HeartbeatRequest>,
    ) -> std::result::Result<Response<sw4rm::registry::HeartbeatResponse>, Status> {
        let connection = request.remote_addr().unwrap();
        self.heartbeats.lock().unwrap().push(connection);
        Ok(Response::new(sw4rm::registry::HeartbeatResponse {
            ok: true,
        }))
    }
    async fn deregister_agent(
        &self,
        _request: Request<sw4rm::registry::DeregisterAgentRequest>,
    ) -> std::result::Result<Response<sw4rm::registry::DeregisterAgentResponse>, Status> {
        Ok(Response::new(sw4rm::registry::DeregisterAgentResponse {
            ok: true,
        }))
    }
}

#[derive(Debug, Clone, Default)]
struct MockRouterService {
    streams: std::sync::Arc<
        std::sync::Mutex<
            std::collections::HashMap<
                String,
                mpsc::UnboundedSender<std::result::Result<sw4rm::router::StreamItem, Status>>,
            >,
        >,
    >,
    acks_received: std::sync::Arc<std::sync::atomic::AtomicUsize>,
    deliveries_released: std::sync::Arc<std::sync::atomic::AtomicUsize>,
}

/// Poll until `condition` holds, so slow machines do not lose a fixed-sleep race.
async fn wait_until(what: &str, condition: impl Fn() -> bool) {
    tokio::time::timeout(std::time::Duration::from_secs(120), async {
        while !condition() {
            tokio::time::sleep(std::time::Duration::from_millis(5)).await;
        }
    })
    .await
    .unwrap_or_else(|_| panic!("timed out waiting for {what}"));
}

impl MockRouterService {
    fn has_stream(&self, agent_id: &str) -> bool {
        self.streams.lock().unwrap().contains_key(agent_id)
    }

    fn send_to(&self, agent_id: &str, env: sw4rm::common::Envelope) {
        if let Some(tx) = self.streams.lock().unwrap().get(agent_id) {
            let _ = tx.send(Ok(sw4rm::router::StreamItem {
                msg: Some(env),
                seq: 1,
            }));
        }
    }
}

#[tonic::async_trait]
impl sw4rm::router::router_service_server::RouterService for MockRouterService {
    async fn send_message(
        &self,
        request: Request<sw4rm::router::SendMessageRequest>,
    ) -> std::result::Result<Response<sw4rm::router::SendMessageResponse>, Status> {
        let message_type = request.into_inner().msg.map(|msg| msg.message_type);
        if message_type == Some(sw4rm::common::MessageType::Acknowledgement as i32) {
            self.acks_received
                .fetch_add(1, std::sync::atomic::Ordering::SeqCst);
        }
        Ok(Response::new(sw4rm::router::SendMessageResponse {
            accepted: true,
            reason: String::new(),
        }))
    }

    type StreamIncomingStream =
        UnboundedReceiverStream<std::result::Result<sw4rm::router::StreamItem, Status>>;

    async fn stream_incoming(
        &self,
        request: Request<sw4rm::router::StreamRequest>,
    ) -> std::result::Result<Response<Self::StreamIncomingStream>, Status> {
        let agent_id = request.into_inner().agent_id;
        let (tx, rx) =
            mpsc::unbounded_channel::<std::result::Result<sw4rm::router::StreamItem, Status>>();
        self.streams.lock().unwrap().insert(agent_id, tx);
        Ok(Response::new(UnboundedReceiverStream::new(rx)))
    }

    async fn ack_delivery(
        &self,
        request: Request<sw4rm::router::DeliveryAckRequest>,
    ) -> std::result::Result<Response<sw4rm::router::DeliveryAckResponse>, Status> {
        self.deliveries_released
            .fetch_add(1, std::sync::atomic::Ordering::SeqCst);
        Ok(Response::new(sw4rm::router::DeliveryAckResponse {
            recorded: request.into_inner().seq > 0,
        }))
    }
}

struct MockServer {
    addr: std::net::SocketAddr,
    registry: MockRegistryService,
    router: MockRouterService,
}

impl MockServer {
    async fn start() -> Self {
        let addr: std::net::SocketAddr = "127.0.0.1:0".parse().unwrap();
        let listener = tokio::net::TcpListener::bind(addr).await.unwrap();
        let addr = listener.local_addr().unwrap();
        let router = MockRouterService::default();
        let router_clone = router.clone();
        let registry = MockRegistryService::default();
        let registry_clone = registry.clone();
        tokio::spawn(async move {
            tonic::transport::Server::builder()
                .add_service(
                    sw4rm::registry::registry_service_server::RegistryServiceServer::new(
                        registry_clone,
                    ),
                )
                .add_service(
                    sw4rm::router::router_service_server::RouterServiceServer::new(router_clone),
                )
                .serve_with_incoming(tokio_stream::wrappers::TcpListenerStream::new(listener))
                .await
                .unwrap();
        });
        Self {
            addr,
            registry,
            router,
        }
    }
    fn endpoint(&self) -> String {
        format!("http://{}", self.addr)
    }
    fn send_to_agent(&self, agent_id: &str, env: sw4rm::common::Envelope) {
        self.router.send_to(agent_id, env);
    }
}

struct SmokeAgent {
    config: AgentConfig,
    preemption: PreemptionManager,
    msgs: std::sync::Arc<std::sync::atomic::AtomicUsize>,
    acks: std::sync::Arc<std::sync::atomic::AtomicUsize>,
}

#[async_trait::async_trait]
impl Agent for SmokeAgent {
    async fn on_message(&mut self, _envelope: EnvelopeData) -> Result<()> {
        self.msgs.fetch_add(1, std::sync::atomic::Ordering::SeqCst);
        Ok(())
    }
    async fn on_ack(&mut self, _envelope: EnvelopeData) -> Result<()> {
        self.acks.fetch_add(1, std::sync::atomic::Ordering::SeqCst);
        Ok(())
    }
    fn config(&self) -> &AgentConfig {
        &self.config
    }
    fn preemption_manager(&self) -> &PreemptionManager {
        &self.preemption
    }
}

#[tokio::test]
async fn test_runtime_stream_and_preemption() {
    let state_dir = tempfile::tempdir().unwrap();

    // Start mock server (registry + router)
    let server = MockServer::start().await;
    let endpoints = Endpoints {
        registry: server.endpoint(),
        router: server.endpoint(),
        scheduler: server.endpoint(),
        hitl: server.endpoint(),
        worktree: server.endpoint(),
        tool: server.endpoint(),
        connector: server.endpoint(),
        negotiation: server.endpoint(),
        reasoning: server.endpoint(),
        logging: server.endpoint(),
    };

    let config =
        AgentConfig::new("smoke-agent".to_string(), "Smoke".to_string()).with_endpoints(endpoints);
    let msgs = std::sync::Arc::new(std::sync::atomic::AtomicUsize::new(0));
    let agent = SmokeAgent {
        config: config.clone(),
        preemption: PreemptionManager::new(),
        msgs: msgs.clone(),
        acks: Default::default(),
    };

    let mut runtime =
        AgentRuntime::new(config).with_activity_file(state_dir.path().join("agent.json"));

    // Run runtime in background
    let rt_handle = tokio::spawn(async move {
        // Runs until the preemption request below.
        runtime.run(agent).await
    });

    // The mock router drops messages for agents that have not subscribed yet.
    wait_until("the agent to subscribe", || {
        server.router.has_stream("smoke-agent")
    })
    .await;

    // Send a DATA message to agent stream
    let env = sw4rm::common::Envelope {
        message_id: "m1".to_string(),
        idempotency_token: String::new(),
        producer_id: "tester".to_string(),
        correlation_id: String::new(),
        sequence_number: 1,
        retry_count: 0,
        message_type: sw4rm::common::MessageType::Data as i32,
        content_type: "text/plain".to_string(),
        content_length: 4,
        repo_id: String::new(),
        worktree_id: String::new(),
        hlc_timestamp: String::new(),
        ttl_ms: 0,
        timestamp: None,
        payload: b"ping".to_vec(),
        state: 0,
        parent_correlation_id: String::new(),
    };
    server.send_to_agent("smoke-agent", env);

    wait_until("the message to be handled", || {
        msgs.load(std::sync::atomic::Ordering::SeqCst) > 0
    })
    .await;
    assert_eq!(msgs.load(std::sync::atomic::Ordering::SeqCst), 1);

    // Trigger preemption by sending a CONTROL JSON message
    let control_payload =
        serde_json::to_vec(&serde_json::json!({"type": "PREEMPT_REQUEST", "reason": "test"}))
            .unwrap();
    let ctrl = sw4rm::common::Envelope {
        message_id: "m2".to_string(),
        idempotency_token: String::new(),
        producer_id: "tester".to_string(),
        correlation_id: String::new(),
        sequence_number: 2,
        retry_count: 0,
        message_type: sw4rm::common::MessageType::Control as i32,
        content_type: "application/json".to_string(),
        content_length: control_payload.len() as u64,
        repo_id: String::new(),
        worktree_id: String::new(),
        hlc_timestamp: String::new(),
        ttl_ms: 0,
        timestamp: None,
        payload: control_payload,
        state: 0,
        parent_correlation_id: String::new(),
    };
    server.send_to_agent("smoke-agent", ctrl);

    tokio::time::timeout(std::time::Duration::from_secs(120), rt_handle)
        .await
        .expect("the runtime must stop when preempted")
        .unwrap()
        .unwrap();
}

#[tokio::test]
async fn runtime_keeps_acknowledging_past_activity_capacity() {
    const MESSAGES: usize = 30;
    let state_dir = tempfile::tempdir().unwrap();
    let activity_file = state_dir.path().join("agent.json");

    let server = MockServer::start().await;
    let endpoints = Endpoints {
        registry: server.endpoint(),
        router: server.endpoint(),
        scheduler: server.endpoint(),
        ..Endpoints::default()
    };
    let config =
        AgentConfig::new("busy-agent".to_string(), "Busy".to_string()).with_endpoints(endpoints);
    let agent = SmokeAgent {
        config: config.clone(),
        preemption: PreemptionManager::new(),
        msgs: Default::default(),
        acks: Default::default(),
    };
    let mut runtime = AgentRuntime::new(config)
        .with_activity_file(&activity_file)
        .with_activity_capacity(6);
    let rt_handle = tokio::spawn(async move {
        if let Err(error) = runtime.run(agent).await {
            eprintln!("agent runtime exited early: {error}");
        }
    });
    wait_until("the agent to subscribe", || {
        server.router.has_stream("busy-agent")
    })
    .await;

    for i in 0..MESSAGES {
        server.send_to_agent(
            "busy-agent",
            sw4rm::common::Envelope {
                message_id: format!("m{i}"),
                producer_id: "tester".to_string(),
                message_type: sw4rm::common::MessageType::Data as i32,
                ..Default::default()
            },
        );
    }

    // One RECEIVED and one FULFILLED ACK for every message.
    wait_until("every message to be acknowledged twice", || {
        server
            .router
            .acks_received
            .load(std::sync::atomic::Ordering::SeqCst)
            == 2 * MESSAGES
    })
    .await;
    rt_handle.abort();
    // The newest messages are tracked: older finished ones made room for them.
    let (records, _) = JsonFilePersistence::new(&activity_file).load_records().unwrap();
    assert!(records.contains_key(&format!("m{}", MESSAGES - 1)));
    assert!(records.len() <= 6, "{} records", records.len());
}

#[tokio::test]
async fn runtime_does_not_acknowledge_acks() {
    use std::sync::atomic::Ordering::SeqCst;
    let state_dir = tempfile::tempdir().unwrap();
    let server = MockServer::start().await;
    let endpoints = Endpoints {
        registry: server.endpoint(),
        router: server.endpoint(),
        scheduler: server.endpoint(),
        ..Endpoints::default()
    };
    let config =
        AgentConfig::new("ack-agent".to_string(), "Ack".to_string()).with_endpoints(endpoints);
    let msgs = std::sync::Arc::new(std::sync::atomic::AtomicUsize::new(0));
    let acks = std::sync::Arc::new(std::sync::atomic::AtomicUsize::new(0));
    let agent = SmokeAgent {
        config: config.clone(),
        preemption: PreemptionManager::new(),
        msgs: msgs.clone(),
        acks: acks.clone(),
    };
    let mut runtime =
        AgentRuntime::new(config).with_activity_file(state_dir.path().join("agent.json"));
    let rt_handle = tokio::spawn(async move {
        if let Err(error) = runtime.run(agent).await {
            eprintln!("agent runtime exited early: {error}");
        }
    });
    wait_until("the agent to subscribe", || {
        server.router.has_stream("ack-agent")
    })
    .await;

    // One valid and one malformed ACK. Both must leave the router's queue.
    for payload in [r#"{"ack_for_message_id":"m1","ack_stage":3}"#, "not json"] {
        server.send_to_agent(
            "ack-agent",
            sw4rm::common::Envelope {
                message_id: format!("ack-{}", payload.len()),
                producer_id: "peer".to_string(),
                message_type: sw4rm::common::MessageType::Acknowledgement as i32,
                content_type: "application/json".to_string(),
                payload: payload.as_bytes().to_vec(),
                ..Default::default()
            },
        );
    }
    wait_until("both deliveries to be released", || {
        server.router.deliveries_released.load(SeqCst) == 2
    })
    .await;
    assert_eq!(server.router.acks_received.load(SeqCst), 0);
    assert_eq!(msgs.load(SeqCst), 0, "ACKs must not reach on_message");
    assert_eq!(acks.load(SeqCst), 2);
    rt_handle.abort();
}

#[tokio::test]
async fn heartbeats_share_one_connection() {
    let state_dir = tempfile::tempdir().unwrap();
    let server = MockServer::start().await;
    let endpoints = Endpoints {
        registry: server.endpoint(),
        router: server.endpoint(),
        scheduler: server.endpoint(),
        ..Endpoints::default()
    };
    let mut config =
        AgentConfig::new("live-agent".to_string(), "Live".to_string()).with_endpoints(endpoints);
    config.heartbeat_interval_ms = 10;
    let agent = SmokeAgent {
        config: config.clone(),
        preemption: PreemptionManager::new(),
        msgs: Default::default(),
        acks: Default::default(),
    };
    let mut runtime =
        AgentRuntime::new(config).with_activity_file(state_dir.path().join("agent.json"));
    let rt_handle = tokio::spawn(async move {
        if let Err(error) = runtime.run(agent).await {
            eprintln!("agent runtime exited early: {error}");
        }
    });

    let heartbeats = server.registry.heartbeats.clone();
    wait_until("five heartbeats", || heartbeats.lock().unwrap().len() >= 5).await;
    rt_handle.abort();

    let connections: std::collections::HashSet<_> =
        heartbeats.lock().unwrap().iter().copied().collect();
    assert_eq!(connections.len(), 1);
}
