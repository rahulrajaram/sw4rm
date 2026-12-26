use crate::ack_integration::{AckLifecycleManager, Arrival, SendResult};
use crate::activity_buffer::PersistentActivityBuffer;
use crate::clients::*;
use crate::config::AgentConfig;
use crate::constants::{error_code, message_type};
use crate::envelope::EnvelopeData;
use crate::persistence::JsonFilePersistence;
use crate::proto::sw4rm::common::AgentState;
use crate::runtime::preemption::PreemptionManager;
use crate::transport::refused;
use crate::{Error, Result};
use async_trait::async_trait;
use std::collections::{BTreeMap, HashMap};
use std::future::Future;
use std::panic::AssertUnwindSafe;
use std::path::PathBuf;
use std::time::Duration;
use tokio::sync::oneshot;
use tokio::time::Instant;
use tokio_stream::StreamExt;

/// Base trait for SW4RM agents
#[async_trait]
pub trait Agent: Send + Sync {
    /// Called when the agent starts up
    async fn on_startup(&mut self) -> Result<()> {
        Ok(())
    }

    /// Called when the agent shuts down
    async fn on_shutdown(&mut self) -> Result<()> {
        Ok(())
    }

    /// Handle incoming messages.
    ///
    /// The router delivers every message to every agent. Skip those that name another
    /// agent in the `to` field of their JSON payload: the runtime does not
    /// acknowledge them to the sender.
    ///
    /// The result decides what happens to the message:
    ///
    /// - `Ok` releases it, and the sender gets a FULFILLED ACK.
    /// - [`Error::Validation`], [`Error::InvalidEnvelope`],
    ///   [`Error::UnsupportedMessageType`] and [`Error::Serialization`] refuse it for
    ///   good: the sender gets a REJECTED ACK and the router drops it.
    /// - Any other error leaves it with the router, which may deliver it again. The
    ///   sender gets a FAILED ACK.
    async fn on_message(&mut self, envelope: EnvelopeData) -> Result<()>;

    /// Handle control messages (preemption, shutdown, etc.)
    ///
    /// The default ignores those that name another agent in `to`.
    async fn on_control(&mut self, envelope: EnvelopeData) -> Result<()> {
        if is_for_another(&envelope, &self.config().agent_id) {
            return Ok(());
        }
        // Default implementation handles CONTROL requests related to preemption/shutdown
        if envelope.content_type == "application/json" {
            if let Ok(body) = envelope.json_payload::<HashMap<String, serde_json::Value>>() {
                if let Some(kind) = body.get("type").and_then(|v| v.as_str()) {
                    match kind {
                        "PREEMPT_REQUEST" => {
                            let reason = body
                                .get("reason")
                                .and_then(|v| v.as_str())
                                .map(|s| s.to_string());
                            self.preemption_manager().request_preemption(reason.clone());
                            tracing::info!("Preemption requested: {:?}", reason);
                        }
                        "TERMINATE" | "SHUTDOWN" => {
                            let reason = body
                                .get("reason")
                                .and_then(|v| v.as_str())
                                .map(|s| s.to_string());
                            let grace_ms =
                                body.get("grace_ms").and_then(|v| v.as_u64()).unwrap_or(0);
                            self.preemption_manager().request_preemption(reason.clone());
                            if grace_ms > 0 {
                                self.preemption_manager().set_deadline(grace_ms);
                            }
                            tracing::info!(
                                "{} requested: reason={:?}, grace_ms={}",
                                kind,
                                reason,
                                grace_ms
                            );
                        }
                        _ => {}
                    }
                }
            }
        }
        Ok(())
    }

    /// Handle tool call messages. The default refuses them.
    async fn on_tool_call(&mut self, envelope: EnvelopeData) -> Result<()> {
        Err(Error::UnsupportedMessageType(envelope.message_type))
    }

    /// Handle HITL messages. The default refuses them.
    async fn on_hitl(&mut self, envelope: EnvelopeData) -> Result<()> {
        Err(Error::UnsupportedMessageType(envelope.message_type))
    }

    /// Handle negotiation messages. The default refuses them.
    async fn on_negotiation(&mut self, envelope: EnvelopeData) -> Result<()> {
        Err(Error::UnsupportedMessageType(envelope.message_type))
    }

    /// Handle an ACK for a message this agent sent
    ///
    /// The runtime has already updated its activity log. ACKs are not passed to
    /// `on_message` and are never acknowledged themselves.
    async fn on_ack(&mut self, envelope: EnvelopeData) -> Result<()> {
        let _ = envelope; // Default: the activity log update is enough
        Ok(())
    }

    /// Get the agent's configuration
    fn config(&self) -> &AgentConfig;

    /// Get the preemption manager
    fn preemption_manager(&self) -> &PreemptionManager;
}

const DEFAULT_ACTIVITY_CAPACITY: usize = 1000;

/// How long a sent message waits for its RECEIVED ACK (spec section 11).
const ACK_TIMEOUT_SECONDS: u64 = 10;

/// How long the message that is being handled and the last heartbeat may still take,
/// together, after a stop signal.
const STOP_GRACE: Duration = Duration::from_secs(8);

/// Runtime for executing SW4RM agents
///
/// The runtime tracks messages in an activity file, by default
/// `sw4rm_activity_rust.json` in the working directory. The file supports a single
/// writer: give each agent its own with [`AgentRuntime::with_activity_file`].
pub struct AgentRuntime {
    config: AgentConfig,
    preemption: PreemptionManager,
    /// What was asked of these managers has already ended a run.
    ended_by: Vec<(PreemptionManager, usize)>,
    registry_client: Option<RegistryClient>,
    router_client: Option<RouterClient>,
    scheduler_client: Option<SchedulerClient>,
    activity_file: Option<PathBuf>,
    activity_capacity: usize,
}

/// Whether a JSON payload names another agent in its `to` field.
fn is_for_another(envelope: &EnvelopeData, agent_id: &str) -> bool {
    let payload = envelope.json_payload::<serde_json::Value>();
    let to = payload
        .ok()
        .and_then(|p| p.get("to")?.as_str().map(String::from));
    // A blank name names nobody.
    to.is_some_and(|to| !to.trim().is_empty() && to != agent_id)
}

/// Whether handling the message again would fail the same way.
fn is_permanent(error: &Error) -> bool {
    matches!(
        error,
        Error::Validation(_)
            | Error::InvalidEnvelope(_)
            | Error::UnsupportedMessageType(_)
            | Error::Serialization(_)
    )
}

/// What the router should do with a delivery.
#[derive(Debug, Clone, Copy, PartialEq)]
enum Release {
    Handled,
    Refused,
    /// Keep it, so that it can be delivered again.
    Keep,
}

/// Wait for Ctrl+C or, on Unix, for SIGTERM.
async fn stop_signal() -> &'static str {
    #[cfg(unix)]
    {
        use tokio::signal::unix::{signal, SignalKind};
        if let Ok(mut terminate) = signal(SignalKind::terminate()) {
            return tokio::select! {
                _ = tokio::signal::ctrl_c() => "Ctrl+C",
                _ = terminate.recv() => "SIGTERM",
            };
        }
    }
    let _ = tokio::signal::ctrl_c().await;
    "Ctrl+C"
}

/// Run `work`, with a panic as an error.
async fn catch_panic<T>(what: &str, work: impl Future<Output = Result<T>>) -> Result<Result<T>> {
    use futures::FutureExt;
    AssertUnwindSafe(work)
        .catch_unwind()
        .await
        .map_err(|panic| {
            let text = panic
                .downcast_ref::<String>()
                .map(String::as_str)
                .or_else(|| panic.downcast_ref::<&str>().copied())
                .unwrap_or("no message");
            Error::Internal(format!("the agent panicked in {what}: {text}"))
        })
}

/// Message handling continues when an ACK cannot be sent, tracked or saved, but
/// the problem must be visible.
fn log_ack_problem(stage: &str, message_id: &str, result: Result<SendResult>) {
    match result {
        Ok(sent) if sent.accepted => {}
        Ok(sent) => tracing::warn!("{} ACK for {} refused: {}", stage, message_id, sent.reason),
        Err(error) => tracing::error!("{} ACK for {} failed: {}", stage, message_id, error),
    }
}

impl AgentRuntime {
    /// Create a new agent runtime
    pub fn new(config: AgentConfig) -> Self {
        Self {
            config,
            preemption: PreemptionManager::new(),
            ended_by: Vec::new(),
            registry_client: None,
            router_client: None,
            scheduler_client: None,
            activity_file: None,
            activity_capacity: DEFAULT_ACTIVITY_CAPACITY,
        }
    }

    /// Store message activity in this file. Its directory must already exist.
    pub fn with_activity_file(mut self, path: impl Into<PathBuf>) -> Self {
        self.activity_file = Some(path.into());
        self
    }

    /// Set how many activity records to keep (default 1000).
    ///
    /// Each handled message uses one. When the log is full, the oldest finished
    /// records are dropped, and with them the memory that these messages were
    /// handled. If only unfinished records remain, new messages are still handled and
    /// acknowledged but not tracked.
    pub fn with_activity_capacity(mut self, max_records: usize) -> Self {
        self.activity_capacity = max_records;
        self
    }

    /// Initialize the runtime by connecting to services.
    ///
    /// `timeout_ms` of the configuration limits every call of the runtime.
    pub async fn init(&mut self) -> Result<()> {
        let deadline = self.config.deadline();
        // Connect to registry service
        self.registry_client =
            Some(RegistryClient::with_timeout(&self.config.endpoints.registry, deadline).await?);

        // Connect to router service
        self.router_client =
            Some(RouterClient::with_timeout(&self.config.endpoints.router, deadline).await?);

        // Connect to scheduler service
        self.scheduler_client =
            Some(SchedulerClient::with_timeout(&self.config.endpoints.scheduler, deadline).await?);

        tracing::info!(
            "Agent runtime initialized for agent: {}",
            self.config.agent_id
        );
        Ok(())
    }

    fn descriptor(&self) -> crate::types::AgentDescriptor {
        crate::types::AgentDescriptor {
            agent_id: self.config.agent_id.clone(),
            name: self.config.name.clone(),
            description: self.config.description.clone().unwrap_or_default(),
            version: self.config.version.clone(),
            capabilities: self.config.capabilities.clone(),
            metadata: self.config.metadata.clone(),
            communication_class: self.config.communication_class,
            modalities_supported: self.config.modalities_supported.clone(),
            reasoning_connectors: self.config.reasoning_connectors.clone(),
            public_key: self.config.public_key.clone(),
        }
    }

    /// Register the agent with the registry
    pub async fn register(&mut self) -> Result<()> {
        let descriptor = self.descriptor();
        if let Some(client) = &mut self.registry_client {
            let answer = client.register(&descriptor).await?;
            if !answer.accepted {
                let what = format!("the registry refused agent {:?}", self.config.agent_id);
                return Err(refused(&what, &answer.reason));
            }
            tracing::info!("Agent registered: {}", self.config.agent_id);
        }
        Ok(())
    }

    /// Run the agent until it is asked to stop.
    ///
    /// Ctrl+C, SIGTERM and a preemption request end it with `Ok`: a message that is
    /// being handled gets up to 8 seconds to finish, then `on_shutdown` runs and the
    /// agent is deregistered.
    ///
    /// A lost router stream and a panic in the agent end it with an error, so that a
    /// supervisor can start the agent again. The router ends the stream when it stops
    /// or when another process connects with the same agent ID. The agent then stays
    /// registered, because the registration may belong to that other process.
    ///
    /// The runtime can run again after it stopped. What stopped one run does not stop
    /// the next, but a preemption requested in between does.
    pub async fn run<A>(&mut self, mut agent: A) -> Result<()>
    where
        A: Agent + 'static,
    {
        for (manager, changes) in self.ended_by.drain(..) {
            manager.clear_up_to(changes);
        }
        self.init().await?;
        self.register().await?;
        catch_panic("on_startup", agent.on_startup()).await??;

        let (stop_heartbeats, stopped) = oneshot::channel();
        let mut heartbeats = self.start_heartbeat_task(stopped);
        let result = self.process_messages(&mut agent).await;
        drop(stop_heartbeats);
        if result.is_err() {
            heartbeats.abort();
        } else {
            let managers = [&self.preemption, agent.preemption_manager()];
            self.ended_by = managers.map(|m| (m.clone(), m.changes())).into();
        }

        let shutdown = catch_panic("on_shutdown", agent.on_shutdown()).await;
        if let Err(error) = shutdown.and_then(|result| result) {
            tracing::error!("on_shutdown failed: {}", error);
        }
        let grace_end = result?;

        // A registration that is still on its way must not come after the end of it.
        // A registry that does not answer must not keep the agent from stopping.
        if tokio::time::timeout_at(grace_end, &mut heartbeats)
            .await
            .is_err()
        {
            tracing::warn!("The last heartbeat was not answered in time");
            heartbeats.abort();
        }

        // Deregister agent
        if let Some(client) = &mut self.registry_client {
            client
                .deregister(&self.config.agent_id, Some("Normal shutdown"))
                .await?;
        }

        tracing::info!("Agent runtime stopped");
        Ok(())
    }

    /// Start heartbeat task. It ends between two heartbeats, once `stopped` is dropped
    /// at the other end.
    fn start_heartbeat_task(
        &self,
        mut stopped: oneshot::Receiver<()>,
    ) -> tokio::task::JoinHandle<()> {
        let agent_id = self.config.agent_id.clone();
        let interval = Duration::from_millis(self.config.heartbeat_interval_ms.max(1));
        let registry_endpoint = self.config.endpoints.registry.clone();
        let deadline = self.config.deadline();
        let descriptor = self.descriptor();

        tokio::spawn(async move {
            let mut interval = tokio::time::interval(interval);

            // The connection is kept, and it reconnects by itself after a failure.
            let mut connected = None;

            loop {
                tokio::select! {
                    biased;
                    _ = &mut stopped => return,
                    _ = interval.tick() => {}
                }

                let client = match &mut connected {
                    Some(client) => client,
                    None => {
                        match RegistryClient::with_timeout(&registry_endpoint, deadline).await {
                            Ok(client) => connected.insert(client),
                            Err(e) => {
                                tracing::warn!("Heartbeat failed: {}", e);
                                continue;
                            }
                        }
                    }
                };
                let health = BTreeMap::from([
                    ("status".to_string(), "healthy".to_string()),
                    ("timestamp".to_string(), crate::types::now_hlc_stub()),
                ]);
                match client
                    .heartbeat(&agent_id, AgentState::Running, Some(health))
                    .await
                {
                    Ok(answer) if answer.ok => {}
                    Ok(_) => {
                        // The registry forgets its agents when it restarts.
                        tracing::warn!("The registry does not know {}: registering it", agent_id);
                        match client.register(&descriptor).await {
                            Ok(answer) if answer.accepted => {}
                            Ok(answer) => tracing::error!("Not registered: {}", answer.reason),
                            Err(e) => tracing::error!("Not registered: {}", e),
                        }
                    }
                    Err(e) => tracing::warn!("Heartbeat failed: {}", e),
                }
            }
        })
    }

    /// Hand messages to the agent until it should stop. Returns the end of the grace
    /// time, which starts with the stop request.
    async fn process_messages<A>(&mut self, agent: &mut A) -> Result<Instant>
    where
        A: Agent,
    {
        let Some(router_client) = &mut self.router_client else {
            return Err(Error::Internal("Router client not initialized".to_string()));
        };

        // Initialize ACK manager for automatic ACK lifecycle handling
        let persistence = match &self.activity_file {
            Some(path) => JsonFilePersistence::new(path),
            None => JsonFilePersistence::default(),
        };
        let buffer =
            PersistentActivityBuffer::new(self.activity_capacity, Some(Box::new(persistence)))?;
        let agent_id = &self.config.agent_id;
        let ack_manager = AckLifecycleManager::new(
            router_client.clone(),
            buffer,
            agent_id.clone(),
            true,
            ACK_TIMEOUT_SECONDS,
        );
        let mut deliveries = router_client.clone();
        let mut warned = false;

        let from_runtime = self.preemption.clone();
        let from_agent = agent.preemption_manager().clone();
        let mut signal = std::pin::pin!(stop_signal());
        let mut stop = std::pin::pin!(async {
            tokio::select! {
                name = &mut signal => name,
                _ = from_runtime.requested() => "a preemption request",
                _ = from_agent.requested() => "a preemption request",
            }
        });

        let mut stream = tokio::select! {
            stream = router_client.stream_incoming_with_seq(agent_id) => stream?,
            cause = &mut stop => {
                tracing::info!("Stopping: {}", cause);
                return Ok(Instant::now() + STOP_GRACE);
            }
        };

        loop {
            let incoming = tokio::select! {
                // A stop request goes before the next message.
                biased;
                cause = &mut stop => {
                    tracing::info!("Stopping: {}", cause);
                    return Ok(Instant::now() + STOP_GRACE);
                }
                received = stream.next() => match received {
                    Some(received) => received?,
                    None => {
                        return Err(Error::Connection(format!(
                            "the router ended the message stream of {agent_id:?}: it stopped, or \
                             another process connected with this agent ID"
                        )));
                    }
                },
            };
            let message_id = incoming.envelope.message_id.clone();
            let mut handling = std::pin::pin!(Self::handle_message(
                &mut *agent,
                &ack_manager,
                incoming.envelope
            ));
            let (release, stopping) = tokio::select! {
                biased;
                release = &mut handling => (release?, None),
                cause = &mut stop => {
                    tracing::info!("Stopping after message {}: {}", message_id, cause);
                    let grace_end = Instant::now() + STOP_GRACE;
                    for manager in [&self.preemption, &from_agent] {
                        // Keep the reason that a request came with.
                        if manager.preemption_reason().is_none() {
                            manager.request_preemption(Some(cause.to_string()));
                        }
                    }
                    // Also if the handler panics now, this must not stop the next run.
                    // A newer request still does.
                    self.ended_by = [&self.preemption, &from_agent]
                        .map(|m| (m.clone(), m.changes()))
                        .into();
                    match tokio::time::timeout_at(grace_end, handling).await {
                        Ok(release) => (release?, Some(grace_end)),
                        Err(_) => {
                            tracing::warn!("Message {} was not finished in time", message_id);
                            return Ok(grace_end);
                        }
                    }
                }
            };

            let released = match release {
                Release::Handled => deliveries.ack_delivered(agent_id, incoming.seq).await,
                Release::Refused => {
                    deliveries
                        .ack_permanent_failure(agent_id, incoming.seq, &message_id)
                        .await
                }
                Release::Keep => Ok(DeliveryAckResult { recorded: true }),
            };
            match released {
                Ok(_) => {}
                // Routers before 0.7.0 have no delivery ACK and keep nothing.
                Err(Error::Status(status)) if status.code() == tonic::Code::Unimplemented => {
                    if !std::mem::replace(&mut warned, true) {
                        tracing::warn!(
                            "This router does not support AckDelivery, so it is older than \
                             0.7.0: messages are not delivered again after a crash"
                        );
                    }
                }
                Err(error) => tracing::error!(
                    "Failed to acknowledge router delivery seq {}: {}",
                    incoming.seq,
                    error
                ),
            }
            if let Some(grace_end) = stopping {
                return Ok(grace_end);
            }
        }
    }

    /// Hand one message to the agent and report its progress to the sender.
    ///
    /// Fails only if the agent panics.
    async fn handle_message<A>(
        agent: &mut A,
        ack_manager: &AckLifecycleManager,
        envelope: EnvelopeData,
    ) -> Result<Release>
    where
        A: Agent,
    {
        let message_id = envelope.message_id.clone();
        let msg_type = envelope.message_type;
        // Answering an ACK with an ACK would make two agents acknowledge each other
        // forever. Messages for another agent are for that agent to acknowledge.
        let is_ack = msg_type == message_type::ACKNOWLEDGEMENT;
        if is_ack || is_for_another(&envelope, &agent.config().agent_id) {
            if is_ack {
                if let Err(e) = ack_manager.receive_ack(&envelope).await {
                    tracing::warn!("Unusable ACK {}: {}", message_id, e);
                }
            }
            return Ok(match Self::dispatch_message(agent, envelope).await? {
                Ok(()) => Release::Handled,
                Err(e) => {
                    tracing::error!("Error processing message {}: {}", message_id, e);
                    match is_permanent(&e) {
                        true => Release::Refused,
                        false => Release::Keep,
                    }
                }
            });
        }

        // Hold the guard until the final ACK is recorded.
        let _running = match ack_manager.arrive(&envelope) {
            Ok(Arrival::New(running)) => Some(running),
            Ok(repeat) => {
                tracing::info!("Message {} repeats earlier work: not handled", message_id);
                let answered = ack_manager.answer_repeat(&message_id, repeat).await;
                log_ack_problem("Repeated", &message_id, answered);
                return Ok(Release::Handled);
            }
            Err(error) => {
                tracing::error!("Cannot look up message {}: {}", message_id, error);
                None
            }
        };

        let received = ack_manager.auto_ack_received(&envelope).await;
        log_ack_problem("RECEIVED", &message_id, received);
        match Self::dispatch_message(agent, envelope).await {
            Ok(Ok(())) => {
                let note = if msg_type == message_type::CONTROL {
                    "Processed CONTROL"
                } else {
                    "Processed successfully"
                };
                let fulfilled = ack_manager
                    .auto_ack_fulfilled(message_id.clone(), Some(note.to_string()))
                    .await;
                log_ack_problem("FULFILLED", &message_id, fulfilled);
                Ok(Release::Handled)
            }
            Ok(Err(e)) if is_permanent(&e) => {
                tracing::error!("Refused message {}: {}", message_id, e);
                let code = match e {
                    Error::UnsupportedMessageType(_) => error_code::UNSUPPORTED_MESSAGE_TYPE,
                    _ => error_code::VALIDATION_ERROR,
                };
                let rejected = ack_manager
                    .auto_ack_rejected(message_id.clone(), e.to_string(), Some(code))
                    .await;
                log_ack_problem("REJECTED", &message_id, rejected);
                Ok(Release::Refused)
            }
            Ok(Err(e)) => {
                tracing::error!("Error processing message {}: {}", message_id, e);
                let failed = ack_manager.auto_ack_failed(message_id.clone(), &e).await;
                log_ack_problem("FAILED", &message_id, failed);
                Ok(Release::Keep)
            }
            Err(panic) => {
                tracing::error!("Message {}: {}", message_id, panic);
                let failed = ack_manager
                    .auto_ack_failed(message_id.clone(), &panic)
                    .await;
                log_ack_problem("FAILED", &message_id, failed);
                Err(panic)
            }
        }
    }

    /// Dispatch message to appropriate handler. The outer error is a panic.
    async fn dispatch_message<A>(agent: &mut A, envelope: EnvelopeData) -> Result<Result<()>>
    where
        A: Agent,
    {
        use crate::proto::sw4rm::common::MessageType;

        let what = format!("message {}", envelope.message_id);
        let handling = match MessageType::try_from(envelope.message_type) {
            Ok(MessageType::Unspecified) | Err(_) => {
                return Ok(Err(Error::UnsupportedMessageType(envelope.message_type)));
            }
            Ok(MessageType::Control) => agent.on_control(envelope),
            Ok(MessageType::ToolCall) => agent.on_tool_call(envelope),
            Ok(MessageType::HitlInvocation) => agent.on_hitl(envelope),
            Ok(MessageType::Negotiation) => agent.on_negotiation(envelope),
            Ok(MessageType::Acknowledgement) => agent.on_ack(envelope),
            Ok(_) => agent.on_message(envelope),
        };
        catch_panic(&what, handling).await
    }

    /// Get preemption manager
    pub fn preemption_manager(&self) -> &PreemptionManager {
        &self.preemption
    }

    /// Safe point for cooperative preemption
    pub fn safe_point(&self) -> bool {
        self.preemption.is_preemption_requested()
    }
}

/// Base implementation for simple agents
pub struct BaseAgent {
    config: AgentConfig,
    preemption: PreemptionManager,
}

impl BaseAgent {
    pub fn new(config: AgentConfig) -> Self {
        Self {
            config,
            preemption: PreemptionManager::new(),
        }
    }
}

#[async_trait]
impl Agent for BaseAgent {
    async fn on_message(&mut self, envelope: EnvelopeData) -> Result<()> {
        tracing::info!("Received message: {}", envelope.message_id);
        Ok(())
    }

    fn config(&self) -> &AgentConfig {
        &self.config
    }

    fn preemption_manager(&self) -> &PreemptionManager {
        &self.preemption
    }
}
