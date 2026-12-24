use crate::ack_integration::{AckLifecycleManager, SendResult};
use crate::activity_buffer::PersistentActivityBuffer;
use crate::clients::*;
use crate::config::AgentConfig;
use crate::envelope::EnvelopeData;
use crate::persistence::JsonFilePersistence;
use crate::proto::sw4rm::common::AgentState;
use crate::runtime::preemption::PreemptionManager;
use crate::{Error, Result};
use async_trait::async_trait;
use std::collections::{BTreeMap, HashMap};
use std::path::PathBuf;
use tokio::sync::mpsc;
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

    /// Handle incoming messages
    async fn on_message(&mut self, envelope: EnvelopeData) -> Result<()>;

    /// Handle control messages (preemption, shutdown, etc.)
    async fn on_control(&mut self, envelope: EnvelopeData) -> Result<()> {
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

    /// Handle tool call messages
    async fn on_tool_call(&mut self, envelope: EnvelopeData) -> Result<()> {
        let _ = envelope; // Default: ignore tool calls
        Ok(())
    }

    /// Handle HITL messages
    async fn on_hitl(&mut self, envelope: EnvelopeData) -> Result<()> {
        let _ = envelope; // Default: ignore HITL
        Ok(())
    }

    /// Handle negotiation messages
    async fn on_negotiation(&mut self, envelope: EnvelopeData) -> Result<()> {
        let _ = envelope; // Default: ignore negotiation
        Ok(())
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

/// Runtime for executing SW4RM agents
///
/// The runtime tracks messages in an activity file, by default
/// `sw4rm_activity.json` in the working directory. The file supports a single
/// writer: give each agent its own with [`AgentRuntime::with_activity_file`].
pub struct AgentRuntime {
    config: AgentConfig,
    preemption: PreemptionManager,
    registry_client: Option<RegistryClient>,
    router_client: Option<RouterClient>,
    scheduler_client: Option<SchedulerClient>,
    activity_file: Option<PathBuf>,
    activity_capacity: usize,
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
    /// Each handled message uses three: itself and two ACKs. When the log is
    /// full, the oldest finished records are dropped. If only unfinished records
    /// remain, new messages are still handled and acknowledged but not tracked.
    pub fn with_activity_capacity(mut self, max_records: usize) -> Self {
        self.activity_capacity = max_records;
        self
    }

    /// Initialize the runtime by connecting to services
    pub async fn init(&mut self) -> Result<()> {
        // Connect to registry service
        self.registry_client = Some(RegistryClient::new(&self.config.endpoints.registry).await?);

        // Connect to router service
        self.router_client = Some(RouterClient::new(&self.config.endpoints.router).await?);

        // Connect to scheduler service
        self.scheduler_client = Some(SchedulerClient::new(&self.config.endpoints.scheduler).await?);

        tracing::info!(
            "Agent runtime initialized for agent: {}",
            self.config.agent_id
        );
        Ok(())
    }

    /// Register the agent with the registry
    pub async fn register(&mut self) -> Result<()> {
        if let Some(client) = &mut self.registry_client {
            let descriptor = crate::types::AgentDescriptor {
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
            };
            client.register(&descriptor).await?;
            tracing::info!("Agent registered: {}", self.config.agent_id);
        }
        Ok(())
    }

    /// Start the agent with message processing
    pub async fn run<A>(&mut self, mut agent: A) -> Result<()>
    where
        A: Agent + 'static,
    {
        // Initialize runtime
        self.init().await?;

        // Register agent
        self.register().await?;

        // Call startup hook
        agent.on_startup().await?;

        // Start message processing
        let (shutdown_tx, mut shutdown_rx) = mpsc::channel::<()>(1);

        // Start heartbeat task
        let heartbeat_handle = self.start_heartbeat_task();

        // Start message streaming
        let message_handle = self.start_message_processing(agent, shutdown_tx).await?;

        // Wait for shutdown signal
        tokio::select! {
            _ = shutdown_rx.recv() => {
                tracing::info!("Shutdown signal received");
            }
            _ = tokio::signal::ctrl_c() => {
                tracing::info!("Ctrl+C received, shutting down");
            }
        }

        // Cleanup
        heartbeat_handle.abort();
        message_handle.abort();

        // Deregister agent
        if let Some(client) = &mut self.registry_client {
            client
                .deregister(&self.config.agent_id, Some("Normal shutdown"))
                .await?;
        }

        tracing::info!("Agent runtime stopped");
        Ok(())
    }

    /// Start heartbeat task
    fn start_heartbeat_task(&self) -> tokio::task::JoinHandle<()> {
        let agent_id = self.config.agent_id.clone();
        let interval_ms = self.config.heartbeat_interval_ms;
        let registry_endpoint = self.config.endpoints.registry.clone();

        tokio::spawn(async move {
            let mut interval = tokio::time::interval(std::time::Duration::from_millis(interval_ms));

            loop {
                interval.tick().await;

                if let Ok(mut client) = RegistryClient::new(&registry_endpoint).await {
                    let health = BTreeMap::from([
                        ("status".to_string(), "healthy".to_string()),
                        ("timestamp".to_string(), crate::types::now_hlc_stub()),
                    ]);

                    if let Err(e) = client
                        .heartbeat(&agent_id, AgentState::Running, Some(health))
                        .await
                    {
                        tracing::warn!("Heartbeat failed: {}", e);
                    }
                }
            }
        })
    }

    /// Start message processing task
    async fn start_message_processing<A>(
        &mut self,
        mut agent: A,
        shutdown_tx: mpsc::Sender<()>,
    ) -> Result<tokio::task::JoinHandle<()>>
    where
        A: Agent + Send + 'static,
    {
        if let Some(router_client) = &mut self.router_client {
            // Initialize ACK manager for automatic ACK lifecycle handling
            let persistence = match &self.activity_file {
                Some(path) => JsonFilePersistence::new(path),
                None => JsonFilePersistence::default(),
            };
            let buffer =
                PersistentActivityBuffer::new(self.activity_capacity, Some(Box::new(persistence)))?;
            let ack_manager = AckLifecycleManager::new(
                router_client.clone(),
                buffer,
                self.config.agent_id.clone(),
                true,
                10,
            );

            let mut stream = router_client
                .stream_incoming_with_seq(&self.config.agent_id)
                .await?;
            let mut delivery_ack_client = router_client.clone();
            let delivery_agent_id = self.config.agent_id.clone();

            let handle = tokio::spawn(async move {
                while let Some(envelope_result) = stream.next().await {
                    match envelope_result {
                        Ok(incoming) => {
                            let envelope = incoming.envelope;
                            let delivery_seq = incoming.seq;
                            let message_id = envelope.message_id.clone();
                            let msg_type = envelope.message_type;
                            // Answering an ACK with an ACK would make two agents
                            // acknowledge each other forever.
                            let is_ack =
                                msg_type == crate::constants::message_type::ACKNOWLEDGEMENT;
                            if is_ack {
                                if let Err(e) = ack_manager.process_incoming_ack(&envelope) {
                                    tracing::warn!("Unusable ACK {}: {}", message_id, e);
                                }
                            } else {
                                let received = ack_manager.auto_ack_received(&envelope).await;
                                log_ack_problem("RECEIVED", &message_id, received);
                            }

                            if let Err(e) = Self::dispatch_message(&mut agent, envelope).await {
                                tracing::error!("Error processing message: {}", e);
                                if !is_ack {
                                    let failed =
                                        ack_manager.auto_ack_failed(message_id.clone(), &e).await;
                                    log_ack_problem("FAILED", &message_id, failed);
                                }
                            } else {
                                let note = if msg_type == crate::constants::message_type::CONTROL {
                                    "Processed CONTROL"
                                } else {
                                    "Processed successfully"
                                };
                                if !is_ack {
                                    let fulfilled = ack_manager
                                        .auto_ack_fulfilled(
                                            message_id.clone(),
                                            Some(note.to_string()),
                                        )
                                        .await;
                                    log_ack_problem("FULFILLED", &message_id, fulfilled);
                                }
                                if let Err(error) = delivery_ack_client
                                    .ack_delivered(&delivery_agent_id, delivery_seq)
                                    .await
                                {
                                    tracing::error!(
                                        "Failed to acknowledge router delivery seq {}: {}",
                                        delivery_seq,
                                        error
                                    );
                                }
                            }

                            // Check for preemption
                            if agent.preemption_manager().is_preemption_requested() {
                                tracing::info!("Preemption requested, shutting down");
                                let _ = shutdown_tx.send(()).await;
                                break;
                            }
                        }
                        Err(e) => {
                            tracing::error!("Stream error: {}", e);
                            break;
                        }
                    }
                }

                // Shutdown hook
                let _ = agent.on_shutdown().await;
            });

            Ok(handle)
        } else {
            Err(Error::Internal("Router client not initialized".to_string()))
        }
    }

    /// Dispatch message to appropriate handler
    async fn dispatch_message<A>(agent: &mut A, envelope: EnvelopeData) -> Result<()>
    where
        A: Agent,
    {
        use crate::proto::sw4rm::common::MessageType;

        match envelope.message_type {
            x if x == MessageType::Control as i32 => agent.on_control(envelope).await,
            x if x == MessageType::Data as i32 => agent.on_message(envelope).await,
            x if x == MessageType::ToolCall as i32 => agent.on_tool_call(envelope).await,
            x if x == MessageType::HitlInvocation as i32 => agent.on_hitl(envelope).await,
            x if x == MessageType::Negotiation as i32 => agent.on_negotiation(envelope).await,
            x if x == MessageType::Acknowledgement as i32 => agent.on_ack(envelope).await,
            _ => {
                tracing::warn!("Unknown message type: {}", envelope.message_type);
                agent.on_message(envelope).await
            }
        }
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
