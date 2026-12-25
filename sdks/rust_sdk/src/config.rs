use serde::{Deserialize, Serialize};
use std::collections::HashMap;

/// Configuration for SW4RM service endpoints
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct Endpoints {
    #[serde(default)]
    pub registry: String,
    #[serde(default)]
    pub router: String,
    #[serde(default)]
    pub scheduler: String,
    #[serde(default)]
    pub hitl: String,
    #[serde(default)]
    pub worktree: String,
    #[serde(default)]
    pub tool: String,
    #[serde(default)]
    pub connector: String,
    #[serde(default)]
    pub negotiation: String,
    #[serde(default)]
    pub reasoning: String,
    #[serde(default)]
    pub logging: String,
}

impl Default for Endpoints {
    fn default() -> Self {
        Self {
            registry: "http://localhost:50052".to_string(),
            router: "http://localhost:50051".to_string(),
            scheduler: "http://localhost:50053".to_string(),
            hitl: "http://localhost:50054".to_string(),
            worktree: "http://localhost:50055".to_string(),
            tool: "http://localhost:50056".to_string(),
            connector: "http://localhost:50057".to_string(),
            negotiation: "http://localhost:50058".to_string(),
            reasoning: "http://localhost:50059".to_string(),
            logging: "http://localhost:50060".to_string(),
        }
    }
}

/// Agent configuration
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct AgentConfig {
    pub agent_id: String,
    pub name: String,
    pub description: Option<String>,
    pub version: String,
    pub capabilities: Vec<String>,
    pub endpoints: Endpoints,
    pub metadata: HashMap<String, String>,
    /// Time limit for each call that the runtime makes to a service, 0 for none.
    pub timeout_ms: u64,
    /// For the application's own use: the SDK never repeats a call by itself.
    pub retry_attempts: u32,
    pub heartbeat_interval_ms: u64,
    // Spec registration fields (optional overrides)
    pub communication_class: i32,
    pub modalities_supported: Vec<String>,
    pub reasoning_connectors: Vec<String>,
    pub public_key: Vec<u8>,
}

impl AgentConfig {
    pub fn new(agent_id: String, name: String) -> Self {
        Self {
            agent_id,
            name,
            description: None,
            version: "0.1.0".to_string(),
            capabilities: Vec::new(),
            endpoints: Endpoints::default(),
            metadata: HashMap::new(),
            timeout_ms: 30000,
            retry_attempts: 3,
            heartbeat_interval_ms: 30000,
            communication_class: crate::constants::communication_class::STANDARD,
            modalities_supported: vec!["application/json".to_string()],
            reasoning_connectors: Vec::new(),
            public_key: Vec::new(),
        }
    }

    /// `timeout_ms` as a time limit; 0 means none.
    pub(crate) fn deadline(&self) -> std::time::Duration {
        match self.timeout_ms {
            0 => std::time::Duration::MAX,
            ms => std::time::Duration::from_millis(ms),
        }
    }

    pub fn with_description(mut self, description: String) -> Self {
        self.description = Some(description);
        self
    }

    pub fn with_capabilities(mut self, capabilities: Vec<String>) -> Self {
        self.capabilities = capabilities;
        self
    }

    pub fn with_endpoints(mut self, endpoints: Endpoints) -> Self {
        self.endpoints = endpoints;
        self
    }

    pub fn with_metadata(mut self, metadata: HashMap<String, String>) -> Self {
        self.metadata = metadata;
        self
    }

    pub fn with_communication_class(mut self, cls: i32) -> Self {
        self.communication_class = cls;
        self
    }

    pub fn with_modalities(mut self, modalities: Vec<String>) -> Self {
        self.modalities_supported = modalities;
        self
    }

    pub fn with_reasoning_connectors(mut self, connectors: Vec<String>) -> Self {
        self.reasoning_connectors = connectors;
        self
    }

    pub fn with_public_key(mut self, pk: Vec<u8>) -> Self {
        self.public_key = pk;
        self
    }
}
