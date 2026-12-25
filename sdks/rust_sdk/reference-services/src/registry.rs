use crate::proto::sw4rm::registry::{
    registry_service_server::{RegistryService, RegistryServiceServer},
    RegisterAgentRequest, RegisterAgentResponse,
    HeartbeatRequest, HeartbeatResponse,
    DeregisterAgentRequest, DeregisterAgentResponse,
};
use crate::proto::sw4rm::common::{AgentState, CommunicationClass};
use dashmap::DashMap;
use std::sync::Arc;
use std::time::{SystemTime, UNIX_EPOCH};
use tonic::{Request, Response, Status};
use tracing::{info, warn, debug};

#[derive(Debug, Clone)]
pub struct AgentInfo {
    pub agent_id: String,
    pub name: String,
    pub description: String,
    pub capabilities: Vec<String>,
    pub communication_class: CommunicationClass,
    pub modalities_supported: Vec<String>,
    pub reasoning_connectors: Vec<String>,
    pub registered_at: u64,
    pub last_heartbeat: u64,
    pub state: Option<AgentState>,
    pub health: std::collections::HashMap<String, String>,
}

/// Keeps registrations in memory until the agent deregisters. A missed heartbeat does
/// not remove an agent (spec section 14).
#[derive(Debug)]
pub struct RegistryServiceImpl {
    agents: Arc<DashMap<String, AgentInfo>>,
}

impl RegistryServiceImpl {
    pub fn new() -> Self {
        Self {
            agents: Arc::new(DashMap::new()),
        }
    }

    pub fn get_registered_agents(&self) -> Vec<AgentInfo> {
        self.agents.iter().map(|entry| entry.value().clone()).collect()
    }
}

#[tonic::async_trait]
impl RegistryService for RegistryServiceImpl {
    async fn register_agent(
        &self,
        request: Request<RegisterAgentRequest>,
    ) -> Result<Response<RegisterAgentResponse>, Status> {
        let req = request.into_inner();
        let agent = req.agent.unwrap_or_default();
        
        let agent_id = agent.agent_id.clone();
        
        if agent_id.is_empty() {
            warn!("Refused to register an agent without an ID");
            return Ok(Response::new(RegisterAgentResponse {
                accepted: false,
                reason: "VALIDATION_ERROR: agent_id is empty".to_string(),
            }));
        }

        let current_time = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .unwrap()
            .as_secs();

        let agent_info = AgentInfo {
            agent_id: agent_id.clone(),
            name: agent.name.clone(),
            description: agent.description.clone(),
            capabilities: agent.capabilities.clone(),
            communication_class: agent.communication_class(),
            modalities_supported: agent.modalities_supported.clone(),
            reasoning_connectors: agent.reasoning_connectors.clone(),
            registered_at: current_time,
            last_heartbeat: current_time,
            state: None,
            health: std::collections::HashMap::new(),
        };

        if self.agents.contains_key(&agent_id) {
            warn!("Agent {:?} already registered, updating", agent_id);
        }

        self.agents.insert(agent_id.clone(), agent_info);
        info!("Registered agent: {:?} ({:?})", agent_id, agent.name);

        Ok(Response::new(RegisterAgentResponse {
            accepted: true,
            reason: format!("Agent {} registered successfully", agent_id),
        }))
    }

    async fn heartbeat(
        &self,
        request: Request<HeartbeatRequest>,
    ) -> Result<Response<HeartbeatResponse>, Status> {
        let req = request.into_inner();
        let agent_id = req.agent_id.clone();
        let state = req.state();

        if let Some(mut agent_info) = self.agents.get_mut(&agent_id) {
            let current_time = SystemTime::now()
                .duration_since(UNIX_EPOCH)
                .unwrap()
                .as_secs();

            agent_info.last_heartbeat = current_time;
            agent_info.state = Some(state);
            agent_info.health = req.health;

            debug!("Heartbeat from {:?}, state: {:?}", agent_id, state);

            Ok(Response::new(HeartbeatResponse { ok: true }))
        } else {
            warn!("Heartbeat from unregistered agent: {:?}", agent_id);
            Ok(Response::new(HeartbeatResponse { ok: false }))
        }
    }

    async fn deregister_agent(
        &self,
        request: Request<DeregisterAgentRequest>,
    ) -> Result<Response<DeregisterAgentResponse>, Status> {
        let req = request.into_inner();
        let agent_id = req.agent_id;

        if self.agents.remove(&agent_id).is_some() {
            info!("Deregistered agent: {:?}, reason: {:?}", agent_id, req.reason);
            Ok(Response::new(DeregisterAgentResponse { ok: true }))
        } else {
            warn!("Attempted to deregister unknown agent: {:?}", agent_id);
            Ok(Response::new(DeregisterAgentResponse { ok: false }))
        }
    }
}

pub fn create_service() -> RegistryServiceServer<RegistryServiceImpl> {
    RegistryServiceServer::new(RegistryServiceImpl::new())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[tokio::test]
    async fn an_agent_needs_an_id() {
        let request = Request::new(RegisterAgentRequest::default());
        let answer = RegistryServiceImpl::new().register_agent(request).await;
        let answer = answer.unwrap().into_inner();
        assert!(!answer.accepted && answer.reason.starts_with("VALIDATION_ERROR"));
    }
}
