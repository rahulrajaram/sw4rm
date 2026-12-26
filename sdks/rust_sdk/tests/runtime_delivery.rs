//! What the runtime does with messages, lost streams, panics and stop requests.

use std::collections::HashSet;
use std::path::Path;
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::{Arc, Mutex};
use std::time::Duration;
use sw4rm_sdk::clients::RouterClient;
use sw4rm_sdk::constants::{ack_stage, error_code, message_type};
use sw4rm_sdk::prelude::*;
use sw4rm_sdk::proto::sw4rm::{common, registry, router};
use tokio::sync::mpsc::{unbounded_channel, UnboundedReceiver, UnboundedSender};
use tokio_stream::wrappers::{TcpListenerStream, UnboundedReceiverStream};
use tonic::{Request, Response, Status};

type Item = std::result::Result<router::StreamItem, Status>;
type Answer<T> = std::result::Result<Response<T>, Status>;

/// What the agent under test did, in order.
#[derive(Debug, Clone, PartialEq)]
enum Seen {
    Registered,
    Deregistered,
    /// One that gets no answer.
    Heartbeat,
    Subscribed,
    /// Message ID, stage, error code.
    Ack(String, i32, i32),
    /// Delivery number, and whether it was a permanent failure.
    Released(i64, bool),
    Handled(String),
    Shutdown,
}

/// A registry and router that report everything and deliver what the test says.
#[derive(Clone)]
struct Services {
    seen: UnboundedSender<Seen>,
    stream: Arc<Mutex<Option<UnboundedSender<Item>>>>,
    known: Arc<Mutex<HashSet<String>>>,
    /// How long the registry takes to register an agent.
    register_ms: Arc<AtomicU64>,
    /// Whether the registry leaves heartbeats without an answer.
    silent: Arc<AtomicBool>,
    /// A router from before 0.7.0 has no AckDelivery.
    old_router: bool,
}

#[tonic::async_trait]
impl registry::registry_service_server::RegistryService for Services {
    async fn register_agent(
        &self,
        request: Request<registry::RegisterAgentRequest>,
    ) -> Answer<registry::RegisterAgentResponse> {
        let agent = request.into_inner().agent.unwrap();
        self.seen.send(Seen::Registered).unwrap();
        // It finishes even if the agent stops waiting.
        let (known, delay) = (self.known.clone(), self.register_ms.load(Ordering::SeqCst));
        tokio::spawn(async move {
            tokio::time::sleep(Duration::from_millis(delay)).await;
            known.lock().unwrap().insert(agent.agent_id);
        })
        .await
        .unwrap();
        Ok(Response::new(registry::RegisterAgentResponse {
            accepted: true,
            reason: String::new(),
        }))
    }

    async fn heartbeat(
        &self,
        request: Request<registry::HeartbeatRequest>,
    ) -> Answer<registry::HeartbeatResponse> {
        if self.silent.load(Ordering::SeqCst) {
            self.seen.send(Seen::Heartbeat).unwrap();
            std::future::pending::<()>().await;
        }
        let ok = self
            .known
            .lock()
            .unwrap()
            .contains(&request.into_inner().agent_id);
        Ok(Response::new(registry::HeartbeatResponse { ok }))
    }

    async fn deregister_agent(
        &self,
        request: Request<registry::DeregisterAgentRequest>,
    ) -> Answer<registry::DeregisterAgentResponse> {
        self.known.lock().unwrap().remove(&request.into_inner().agent_id);
        self.seen.send(Seen::Deregistered).unwrap();
        Ok(Response::new(registry::DeregisterAgentResponse {
            ok: true,
        }))
    }
}

#[tonic::async_trait]
impl router::router_service_server::RouterService for Services {
    async fn send_message(
        &self,
        request: Request<router::SendMessageRequest>,
    ) -> Answer<router::SendMessageResponse> {
        let message = request.into_inner().msg.unwrap();
        if message.message_type == message_type::HEARTBEAT {
            return Ok(Response::new(router::SendMessageResponse {
                accepted: true,
                reason: String::new(),
            }));
        }
        let ack: serde_json::Value = serde_json::from_slice(&message.payload).unwrap();
        self.seen
            .send(Seen::Ack(
                ack["ack_for_message_id"].as_str().unwrap().to_string(),
                ack["ack_stage"].as_i64().unwrap() as i32,
                ack["error_code"].as_i64().unwrap() as i32,
            ))
            .unwrap();
        Ok(Response::new(router::SendMessageResponse {
            accepted: true,
            reason: String::new(),
        }))
    }

    type StreamIncomingStream = UnboundedReceiverStream<Item>;

    async fn stream_incoming(
        &self,
        _: Request<router::StreamRequest>,
    ) -> Answer<Self::StreamIncomingStream> {
        let (tx, rx) = unbounded_channel();
        *self.stream.lock().unwrap() = Some(tx);
        self.seen.send(Seen::Subscribed).unwrap();
        Ok(Response::new(UnboundedReceiverStream::new(rx)))
    }

    async fn ack_delivery(
        &self,
        request: Request<router::DeliveryAckRequest>,
    ) -> Answer<router::DeliveryAckResponse> {
        if self.old_router {
            return Err(Status::unimplemented("unknown method"));
        }
        let ack = request.into_inner();
        self.seen
            .send(Seen::Released(ack.seq, ack.outcome != 0))
            .unwrap();
        Ok(Response::new(router::DeliveryAckResponse {
            recorded: true,
        }))
    }
}

#[derive(Clone)]
struct TestAgent {
    config: AgentConfig,
    preemption: PreemptionManager,
    seen: UnboundedSender<Seen>,
}

#[async_trait::async_trait]
impl Agent for TestAgent {
    async fn on_message(&mut self, envelope: EnvelopeData) -> Result<()> {
        self.seen
            .send(Seen::Handled(envelope.message_id.clone()))
            .unwrap();
        match envelope.string_payload().unwrap().as_str() {
            "panic" => panic!("broken handler"),
            "fail" => Err(Error::Internal("try again".to_string())),
            "invalid" => Err(Error::Validation("not for me".to_string())),
            "stop" => {
                self.preemption.request_preemption(None);
                Ok(())
            }
            "stop slowly" => {
                let reason = Some("maintenance".to_string());
                self.preemption.request_preemption(reason);
                tokio::time::sleep(Duration::from_millis(50)).await;
                Ok(())
            }
            "stop and panic" => {
                self.preemption.request_preemption(None);
                tokio::time::sleep(Duration::from_millis(50)).await;
                panic!("broken handler")
            }
            "stop and hang" => {
                self.preemption.request_preemption(None);
                std::future::pending().await
            }
            _ => Ok(()),
        }
    }

    async fn on_shutdown(&mut self) -> Result<()> {
        self.seen.send(Seen::Shutdown).unwrap();
        Ok(())
    }

    fn config(&self) -> &AgentConfig {
        &self.config
    }

    fn preemption_manager(&self) -> &PreemptionManager {
        &self.preemption
    }
}

struct Run {
    services: Services,
    seen: UnboundedReceiver<Seen>,
    preemption: PreemptionManager,
    agent: TestAgent,
    result: tokio::task::JoinHandle<(AgentRuntime, Result<()>)>,
}

impl Run {
    /// Start an agent and wait until it has subscribed.
    async fn start(dir: &Path) -> Self {
        Self::start_with(dir, false).await
    }

    async fn start_with(dir: &Path, old_router: bool) -> Self {
        Self::start_timed(dir, old_router, 30_000).await
    }

    async fn start_timed(dir: &Path, old_router: bool, timeout_ms: u64) -> Self {
        let (tx, seen) = unbounded_channel();
        let services = Services {
            seen: tx.clone(),
            stream: Default::default(),
            known: Default::default(),
            register_ms: Default::default(),
            silent: Default::default(),
            old_router,
        };
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        // An address without a scheme works too.
        let address = listener.local_addr().unwrap().to_string();
        tokio::spawn(
            tonic::transport::Server::builder()
                .add_service(registry::registry_service_server::RegistryServiceServer::new(
                    services.clone(),
                ))
                .add_service(router::router_service_server::RouterServiceServer::new(
                    services.clone(),
                ))
                .serve_with_incoming(TcpListenerStream::new(listener)),
        );
        let endpoints = Endpoints {
            registry: address.clone(),
            router: address.clone(),
            scheduler: address,
            ..Endpoints::default()
        };
        let mut config =
            AgentConfig::new("agent".to_string(), "Agent".to_string()).with_endpoints(endpoints);
        config.heartbeat_interval_ms = 20;
        config.timeout_ms = timeout_ms;
        let preemption = PreemptionManager::new();
        let agent = TestAgent {
            config: config.clone(),
            preemption: preemption.clone(),
            seen: tx,
        };
        let runtime = AgentRuntime::new(config).with_activity_file(dir.join("agent.json"));
        let result = Self::spawn(runtime, agent.clone());
        let mut run = Self {
            services,
            seen,
            preemption,
            agent,
            result,
        };
        run.until(Seen::Subscribed).await;
        run
    }

    fn spawn(
        mut runtime: AgentRuntime,
        agent: TestAgent,
    ) -> tokio::task::JoinHandle<(AgentRuntime, Result<()>)> {
        tokio::spawn(async move {
            let result = runtime.run(agent).await;
            (runtime, result)
        })
    }

    fn deliver(&self, seq: i64, message: common::Envelope) {
        let item = router::StreamItem {
            msg: Some(message),
            seq,
        };
        let stream = self.services.stream.lock().unwrap();
        stream.as_ref().unwrap().send(Ok(item)).unwrap();
    }

    /// Everything seen up to and including `last`.
    async fn until(&mut self, last: Seen) -> Vec<Seen> {
        let mut all = Vec::new();
        while all.last() != Some(&last) {
            let next = tokio::time::timeout(Duration::from_secs(120), self.seen.recv()).await;
            match next {
                Ok(Some(next)) => all.push(next),
                _ => panic!("no {last:?} after {all:?}"),
            }
        }
        all
    }

    async fn end(self) -> Result<()> {
        tokio::time::timeout(Duration::from_secs(120), self.result)
            .await
            .expect("the runtime must end")
            .unwrap()
            .1
    }
}

fn message(id: &str, payload: &str) -> common::Envelope {
    common::Envelope {
        message_id: id.to_string(),
        producer_id: "peer".to_string(),
        message_type: message_type::DATA,
        content_type: "text/plain".to_string(),
        payload: payload.as_bytes().to_vec(),
        ..Default::default()
    }
}

fn ack(id: &str, stage: i32, code: i32) -> Seen {
    Seen::Ack(id.to_string(), stage, code)
}

#[tokio::test]
async fn a_lost_stream_ends_the_runtime_with_an_error() {
    let dir = tempfile::tempdir().unwrap();
    let mut run = Run::start(dir.path()).await;
    run.services.stream.lock().unwrap().take();
    run.until(Seen::Shutdown).await;
    let result = tokio::time::timeout(Duration::from_secs(120), &mut run.result).await;
    let error = result.unwrap().unwrap().1.unwrap_err().to_string();
    assert!(error.contains("ended the message stream"), "{error}");
    let after: Vec<_> = std::iter::from_fn(|| run.seen.try_recv().ok()).collect();
    assert!(!after.contains(&Seen::Deregistered), "{after:?}");
}

#[tokio::test]
async fn a_stop_request_keeps_its_reason_while_a_message_is_handled() {
    let dir = tempfile::tempdir().unwrap();
    let mut run = Run::start(dir.path()).await;
    let preemption = run.preemption.clone();
    run.deliver(1, message("m", "stop slowly"));
    run.until(Seen::Shutdown).await;
    assert_eq!(preemption.preemption_reason().as_deref(), Some("maintenance"));
    run.end().await.unwrap();
}

#[tokio::test]
async fn a_stop_ends_one_run_only() {
    let dir = tempfile::tempdir().unwrap();
    let mut run = Run::start(dir.path()).await;
    run.deliver(1, message("first", "stop slowly"));
    run.until(Seen::Deregistered).await;
    let (runtime, result) = (&mut run.result).await.unwrap();
    result.unwrap();

    run.result = Run::spawn(runtime, run.agent.clone());
    run.until(Seen::Subscribed).await;
    run.deliver(2, message("second", "stop slowly"));
    let seen = run.until(Seen::Deregistered).await;
    assert!(seen.contains(&Seen::Handled("second".to_string())));
    let (runtime, result) = (&mut run.result).await.unwrap();
    result.unwrap();

    // A request made between two runs still counts.
    run.preemption.request_preemption(None);
    run.result = Run::spawn(runtime, run.agent.clone());
    run.end().await.unwrap();
}

#[tokio::test]
async fn a_stop_that_ends_in_a_panic_does_not_stop_the_next_run() {
    let dir = tempfile::tempdir().unwrap();
    let mut run = Run::start(dir.path()).await;
    run.deliver(1, message("first", "stop and panic"));
    let (runtime, result) = (&mut run.result).await.unwrap();
    assert!(result.is_err());

    run.result = Run::spawn(runtime, run.agent.clone());
    run.until(Seen::Subscribed).await;
    run.deliver(2, message("second", "hello"));
    run.until(Seen::Handled("second".to_string())).await;
    let stream = run.services.stream.lock().unwrap().take();
    drop(stream); // The run fails, and a stop is requested before the next one.
    let (runtime, result) = (&mut run.result).await.unwrap();
    assert!(result.is_err());
    run.preemption.request_preemption(None);
    run.result = Run::spawn(runtime, run.agent.clone());
    run.end().await.unwrap();
}

#[tokio::test]
async fn an_agent_that_stops_while_it_registers_again_is_not_left_registered() {
    let dir = tempfile::tempdir().unwrap();
    let mut run = Run::start(dir.path()).await;
    run.services.register_ms.store(200, Ordering::SeqCst);
    // The registry restarts and forgets its agents.
    run.services.known.lock().unwrap().clear();
    run.until(Seen::Registered).await;
    run.preemption.request_preemption(None);
    let known = run.services.known.clone();
    run.end().await.unwrap();
    tokio::time::sleep(Duration::from_millis(400)).await;
    assert!(known.lock().unwrap().is_empty());
}

#[tokio::test]
async fn a_stop_takes_no_longer_than_the_grace_time() {
    // The registry does not answer the last heartbeat. Whether the agent deregisters.
    let stops = |timeout_ms, handling| async move {
        let dir = tempfile::tempdir().unwrap();
        let mut run = Run::start_timed(dir.path(), false, timeout_ms).await;
        run.services.silent.store(true, Ordering::SeqCst);
        run.until(Seen::Heartbeat).await;
        match handling {
            true => run.deliver(1, message("m", "stop and hang")),
            false => run.preemption.request_preemption(None),
        }
        // The grace time is 8 seconds. The handler and the heartbeat share it.
        let limit = Duration::from_secs(12);
        let stopped = tokio::time::timeout(limit, run.until(Seen::Deregistered)).await;
        stopped.is_ok() && run.end().await.is_ok()
    };
    // With the default time limit for calls and with none.
    let stopped = tokio::join!(
        stops(30_000, false),
        stops(0, false),
        stops(30_000, true),
        stops(0, true)
    );
    assert_eq!(stopped, (true, true, true, true));
}

#[tokio::test]
async fn a_health_check_tells_an_old_router_from_another_service() {
    let dir = tempfile::tempdir().unwrap();
    let run = Run::start_with(dir.path(), true).await;
    let address = &run.agent.config.endpoints.router;
    let mut client = RouterClient::new(address).await.unwrap();
    assert!(client.health_check().await.unwrap());

    let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
    let address = listener.local_addr().unwrap().to_string();
    let registry = registry::registry_service_server::RegistryServiceServer::new;
    tokio::spawn(
        tonic::transport::Server::builder()
            .add_service(registry(run.services.clone()))
            .serve_with_incoming(TcpListenerStream::new(listener)),
    );
    let mut client = RouterClient::new(&address).await.unwrap();
    assert!(!client.health_check().await.unwrap());
}

#[tokio::test]
async fn a_blank_name_does_not_name_another_agent() {
    let dir = tempfile::tempdir().unwrap();
    let mut run = Run::start(dir.path()).await;
    let mut blank = message("blank", r#"{"to": ""}"#);
    blank.content_type = "application/json".to_string();
    run.deliver(1, blank);
    let seen = run.until(Seen::Released(1, false)).await;
    assert!(seen.contains(&ack("blank", ack_stage::FULFILLED, 0)), "{seen:?}");
}

#[tokio::test]
async fn only_the_agent_that_a_stop_command_names_stops() {
    let dir = tempfile::tempdir().unwrap();
    let mut run = Run::start(dir.path()).await;
    let terminate = |id, to| common::Envelope {
        message_type: message_type::CONTROL,
        content_type: "application/json".to_string(),
        ..message(id, &format!(r#"{{"type": "TERMINATE", "to": "{to}"}}"#))
    };
    run.deliver(1, terminate("theirs", "someone-else"));
    run.deliver(2, message("m", ""));
    let seen = run.until(Seen::Released(2, false)).await;
    assert!(seen.contains(&Seen::Handled("m".to_string())));
    run.deliver(3, terminate("ours", "agent"));
    run.until(Seen::Deregistered).await;
    run.end().await.unwrap();
}

#[tokio::test]
async fn a_panic_is_reported_and_keeps_the_message() {
    let dir = tempfile::tempdir().unwrap();
    let mut run = Run::start(dir.path()).await;
    run.deliver(1, message("bad", "panic"));
    let seen = run.until(Seen::Shutdown).await;
    assert!(seen.contains(&ack("bad", ack_stage::FAILED, error_code::INTERNAL_ERROR)));
    assert!(!seen.contains(&Seen::Released(1, false)) && !seen.contains(&Seen::Released(1, true)));
    let error = run.end().await.unwrap_err().to_string();
    assert!(
        error.contains("message bad") && error.contains("broken handler"),
        "{error}"
    );
}

#[tokio::test]
async fn every_result_has_its_own_acknowledgement() {
    let dir = tempfile::tempdir().unwrap();
    let mut run = Run::start(dir.path()).await;
    let typed = |id: &str, message_type| common::Envelope {
        message_type,
        ..message(id, "")
    };
    run.deliver(1, message("ok", ""));
    run.deliver(2, message("fail", "fail"));
    run.deliver(3, message("invalid", "invalid"));
    run.deliver(4, typed("tool", message_type::TOOL_CALL));
    run.deliver(5, typed("zero", 0));
    run.deliver(6, typed("unknown", 42));
    let mut other = message("other", r#"{"to": "someone-else"}"#);
    other.content_type = "application/json".to_string();
    run.deliver(7, other);
    let seen = run.until(Seen::Released(7, false)).await;

    let received = |id| ack(id, ack_stage::RECEIVED, 0);
    let refused = |id| {
        let code = error_code::UNSUPPORTED_MESSAGE_TYPE;
        ack(id, ack_stage::REJECTED, code)
    };
    let handled = |id: &str| Seen::Handled(id.to_string());
    let expected = [
        received("ok"),
        handled("ok"),
        ack("ok", ack_stage::FULFILLED, 0),
        Seen::Released(1, false),
        received("fail"),
        handled("fail"),
        ack("fail", ack_stage::FAILED, error_code::INTERNAL_ERROR),
        // Not released: the router may deliver it again.
        received("invalid"),
        handled("invalid"),
        ack("invalid", ack_stage::REJECTED, error_code::VALIDATION_ERROR),
        Seen::Released(3, true),
        received("tool"),
        refused("tool"),
        Seen::Released(4, true),
        received("zero"),
        refused("zero"),
        Seen::Released(5, true),
        received("unknown"),
        refused("unknown"),
        Seen::Released(6, true),
        // The other agent acknowledges its own messages.
        handled("other"),
        Seen::Released(7, false),
    ];
    assert_eq!(seen, expected);
    run.result.abort();
}

#[tokio::test]
async fn finished_messages_are_released_without_running_again() {
    let dir = tempfile::tempdir().unwrap();
    let with_token = |id| common::Envelope {
        idempotency_token: "T".to_string(),
        ..message(id, "")
    };
    let mut run = Run::start(dir.path()).await;
    run.deliver(1, with_token("first"));
    run.deliver(2, with_token("retry"));
    let seen = run.until(Seen::Released(2, false)).await;
    let code = error_code::DUPLICATE_DETECTED;
    assert!(seen.contains(&ack("retry", ack_stage::FULFILLED, code)));
    assert!(!seen.contains(&Seen::Handled("retry".to_string())));
    run.preemption.request_preemption(None);
    run.end().await.unwrap();

    // The process stopped before the router got the delivery ACK.
    let mut run = Run::start(dir.path()).await;
    run.deliver(1, with_token("first"));
    let seen = run.until(Seen::Released(1, false)).await;
    let expected = [ack("first", ack_stage::FULFILLED, 0), Seen::Released(1, false)];
    assert_eq!(seen, expected);
    run.result.abort();
}

#[tokio::test]
async fn a_failed_message_runs_again_when_redelivered() {
    let dir = tempfile::tempdir().unwrap();
    let mut run = Run::start(dir.path()).await;
    run.deliver(1, message("m", "fail"));
    run.deliver(1, message("m", ""));
    let seen = run.until(Seen::Released(1, false)).await;
    let runs = seen.iter().filter(|s| matches!(s, Seen::Handled(_)));
    assert_eq!(runs.count(), 2);
    run.result.abort();
}

#[tokio::test]
async fn an_idle_agent_stops_when_asked() {
    let dir = tempfile::tempdir().unwrap();
    let mut run = Run::start(dir.path()).await;
    run.preemption
        .request_preemption(Some("maintenance".to_string()));
    let seen = run.until(Seen::Deregistered).await;
    assert_eq!(seen, [Seen::Shutdown, Seen::Deregistered]);
    run.end().await.unwrap();
}

#[tokio::test]
async fn a_forgotten_agent_registers_again() {
    let dir = tempfile::tempdir().unwrap();
    let mut run = Run::start(dir.path()).await;
    run.services.known.lock().unwrap().clear();
    run.until(Seen::Registered).await;
    run.result.abort();
}

#[tokio::test]
async fn a_router_without_delivery_acks_still_works() {
    let dir = tempfile::tempdir().unwrap();
    let mut run = Run::start_with(dir.path(), true).await;
    run.deliver(1, message("a", ""));
    run.deliver(2, message("b", "stop"));
    let seen = run.until(Seen::Deregistered).await;
    let runs = seen.iter().filter(|s| matches!(s, Seen::Handled(_)));
    assert_eq!(runs.count(), 2);
    run.end().await.unwrap();
}
