// Copyright 2025 Rahul Rajaram
//
// Licensed under the Apache License, Version 2.0 (the "License");
// you may not use this file except in compliance with the License.
// You may obtain a copy of the License at
//
//     http://www.apache.org/licenses/LICENSE-2.0
//
// Unless required by applicable law or agreed to in writing, software
// distributed under the License is distributed on an "AS IS" BASIS,
// WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
// See the License for the specific language governing permissions and
// limitations under the License.

//! Handoff Service gRPC Server Implementation.
//!
//! This module provides the gRPC server implementation for the HandoffService,
//! enabling distributed agent-to-agent task handoffs with centralized state.

use crate::proto::sw4rm::handoff::{
    handoff_service_server::{HandoffService, HandoffServiceServer},
    CancelDelegation, CancelDelegationResponse, CompleteHandoffRequest, CompleteHandoffResponse,
    GetPendingHandoffsRequest, GetPendingHandoffsResponse, HandoffRequest, HandoffResponse, HandoffStatus,
};
use crate::proto::sw4rm::common::Empty;
use prost::Message;
use std::collections::BTreeMap;
use std::sync::{Arc, Mutex, MutexGuard};
use std::time::Duration;
use tokio::time::Instant;
use tonic::{Request, Response, Status};
use tracing::{debug, info};

/// A client refuses responses above 4 MiB, so a larger request could never be fetched.
const MAX_REQUEST_BYTES: usize = 4 * 1024 * 1024 - 64 * 1024;

/// A handoff and where it stands.
#[derive(Debug, Clone)]
struct Handoff {
    request: HandoffRequest,
    response: Option<HandoffResponse>,
    status: HandoffStatus,
    /// The position among all requests, in the order of arrival.
    number: usize,
    /// When a pending handoff expires.
    expires: Option<Instant>,
}

/// gRPC server implementation for HandoffService.
///
/// Provides centralized handoff coordination for distributed agent deployments.
/// The state is in memory and is lost when the server stops.
#[derive(Debug, Default)]
pub struct HandoffServiceImpl {
    /// By request ID.
    handoffs: Arc<Mutex<BTreeMap<String, Handoff>>>,
}

impl HandoffServiceImpl {
    /// Create a new HandoffServiceImpl with empty state.
    pub fn new() -> Self {
        info!("HandoffService initialized");
        Self::default()
    }

    /// Convert this service into a tonic service.
    pub fn into_service(self) -> HandoffServiceServer<Self> {
        HandoffServiceServer::new(self)
    }

    /// Get the current status of a handoff.
    pub fn get_status(&self, request_id: &str) -> Option<i32> {
        let handoffs = self.handoffs();
        handoffs.get(request_id).map(|h| h.status as i32)
    }

    /// Get the response for a handoff if available.
    pub fn get_response(&self, request_id: &str) -> Option<HandoffResponse> {
        self.handoffs().get(request_id)?.response.clone()
    }

    /// Clear all handoff data (for testing).
    pub fn clear_all(&self) {
        self.handoffs().clear();
        info!("HandoffService state cleared");
    }

    /// The handoffs, with those that nobody answered in time marked as expired.
    fn handoffs(&self) -> MutexGuard<'_, BTreeMap<String, Handoff>> {
        let mut handoffs = self.handoffs.lock().unwrap_or_else(|e| e.into_inner());
        let now = Instant::now();
        for (request_id, handoff) in handoffs.iter_mut() {
            let late = handoff.expires.is_some_and(|end| end <= now);
            if late && handoff.status == HandoffStatus::Pending {
                info!("Handoff {:?} expired", request_id);
                handoff.status = HandoffStatus::Expired;
            }
        }
        handoffs
    }

    /// Record the answer of the target agent to a pending handoff.
    fn answer(&self, response: HandoffResponse) -> Result<(), Status> {
        let mut handoffs = self.handoffs();
        let request_id = response.request_id.clone();
        let handoff = handoffs.get_mut(&request_id).ok_or_else(|| {
            Status::not_found(format!("Handoff request {request_id:?} not found"))
        })?;
        let target = &handoff.request.to_agent;
        // A rejection may leave the field empty: it names the agent that accepts.
        let is_target = response.accepting_agent == *target;
        if !is_target && (response.accepted || !response.accepting_agent.is_empty()) {
            return Err(Status::permission_denied(format!(
                "Handoff {request_id:?} is for {target:?}, not for {:?}",
                response.accepting_agent
            )));
        }
        if handoff.status != HandoffStatus::Pending {
            return Err(Status::failed_precondition(format!(
                "Handoff {request_id:?} is {}, not PENDING",
                handoff.status.as_str_name()
            )));
        }
        handoff.status = match response.accepted {
            true => HandoffStatus::Accepted,
            false => HandoffStatus::Rejected,
        };
        info!(
            "Handoff {:?} is {}",
            request_id,
            handoff.status.as_str_name()
        );
        handoff.response = Some(response);
        Ok(())
    }
}

#[tonic::async_trait]
impl HandoffService for HandoffServiceImpl {
    /// Request a handoff to another agent.
    async fn request_handoff(
        &self,
        request: Request<HandoffRequest>,
    ) -> Result<Response<Empty>, Status> {
        let request = request.into_inner();
        for (name, value) in [
            ("request_id", &request.request_id),
            ("from_agent", &request.from_agent),
            ("to_agent", &request.to_agent),
        ] {
            if value.is_empty() {
                return Err(Status::invalid_argument(format!("{name} is required")));
            }
        }
        if request.encoded_len() > MAX_REQUEST_BYTES {
            return Err(Status::invalid_argument(format!(
                "OVERSIZE_PAYLOAD: the request has {} bytes, the limit is {MAX_REQUEST_BYTES}",
                request.encoded_len()
            )));
        }
        let request_id = request.request_id.clone();
        let mut handoffs = self.handoffs();
        if handoffs.contains_key(&request_id) {
            return Err(Status::already_exists(format!(
                "Handoff request {request_id:?} already exists"
            )));
        }
        info!(
            "Handoff requested: {:?} from {:?} to {:?}",
            request_id, request.from_agent, request.to_agent
        );
        let timeout = request.timeout.as_ref();
        let timeout = timeout.and_then(|timeout| Duration::try_from(*timeout).ok());
        let expires = timeout
            .filter(|timeout| !timeout.is_zero())
            .and_then(|timeout| Instant::now().checked_add(timeout));
        let handoff = Handoff {
            request,
            response: None,
            status: HandoffStatus::Pending,
            number: handoffs.len(),
            expires,
        };
        handoffs.insert(request_id, handoff);
        Ok(Response::new(Empty {}))
    }

    /// Accept a pending handoff request.
    async fn accept_handoff(
        &self,
        request: Request<HandoffResponse>,
    ) -> Result<Response<Empty>, Status> {
        let answer = request.into_inner();
        self.answer(HandoffResponse {
            request_id: answer.request_id,
            accepted: true,
            accepting_agent: answer.accepting_agent,
            ..Default::default()
        })?;
        Ok(Response::new(Empty {}))
    }

    /// Reject a pending handoff request.
    async fn reject_handoff(
        &self,
        request: Request<HandoffResponse>,
    ) -> Result<Response<Empty>, Status> {
        self.answer(HandoffResponse {
            accepted: false,
            ..request.into_inner()
        })?;
        Ok(Response::new(Empty {}))
    }

    /// Get the pending handoff requests for an agent, oldest first.
    async fn get_pending_handoffs(
        &self,
        request: Request<GetPendingHandoffsRequest>,
    ) -> Result<Response<GetPendingHandoffsResponse>, Status> {
        let agent_id = request.into_inner().agent_id;
        let handoffs = self.handoffs();
        let mut pending: Vec<_> = handoffs
            .values()
            .filter(|h| h.status == HandoffStatus::Pending && h.request.to_agent == agent_id)
            .collect();
        pending.sort_by_key(|h| h.number);
        // What does not fit follows once the first ones are answered.
        let mut size = 0;
        let fitting = pending.iter().enumerate().take_while(|(i, h)| {
            size += h.request.encoded_len() + 8;
            *i == 0 || size <= MAX_REQUEST_BYTES
        });
        let pending_requests: Vec<_> = fitting.map(|(_, h)| h.request.clone()).collect();
        debug!(
            "GetPendingHandoffs for {:?}: {} pending",
            agent_id,
            pending_requests.len()
        );
        Ok(Response::new(GetPendingHandoffsResponse {
            pending_requests,
        }))
    }

    /// Complete an accepted handoff, or expire a pending one.
    async fn complete_handoff(
        &self,
        request: Request<CompleteHandoffRequest>,
    ) -> Result<Response<CompleteHandoffResponse>, Status> {
        let request = request.into_inner();
        let (request_id, status) = (&request.request_id, request.status());
        let mut handoffs = self.handoffs();
        let (success, message) = match (handoffs.get_mut(request_id), status) {
            (None, _) => (false, format!("Handoff request {request_id:?} not found")),
            (Some(handoff), HandoffStatus::Completed | HandoffStatus::Expired) => {
                let before = handoff.status;
                let allowed = match status {
                    HandoffStatus::Completed => before == HandoffStatus::Accepted,
                    // It can have expired by itself already, or in an earlier call.
                    _ => matches!(before, HandoffStatus::Pending | HandoffStatus::Expired),
                };
                if allowed {
                    handoff.status = status;
                    let name = status.as_str_name();
                    (true, format!("Handoff '{request_id}' marked as {name}"))
                } else {
                    let (before, status) = (before.as_str_name(), status.as_str_name());
                    let message =
                        format!("Handoff {request_id:?} is {before} and cannot become {status}");
                    (false, message)
                }
            }
            _ => (
                false,
                "status must be COMPLETED or EXPIRED".to_string(),
            ),
        };
        info!("{:?}", message);
        Ok(Response::new(CompleteHandoffResponse { success, message }))
    }

    /// Cascading cancellation (SW4-004) is not provided by this reference service.
    /// UNIMPLEMENTED tells callers to fall back to deadline-based expiry.
    async fn cancel_delegation(
        &self,
        _request: Request<CancelDelegation>,
    ) -> Result<Response<CancelDelegationResponse>, Status> {
        Err(Status::unimplemented(
            "CancelDelegation is not supported by this reference service",
        ))
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[tokio::test]
    async fn rejection_keeps_retry_and_redirect_details() {
        let service = HandoffServiceImpl::new();
        service
            .request_handoff(Request::new(HandoffRequest {
                request_id: "h1".into(),
                from_agent: "a".into(),
                to_agent: "b".into(),
                ..Default::default()
            }))
            .await
            .unwrap();
        let rejection = HandoffResponse {
            request_id: "h1".into(),
            rejection_reason: "overloaded".into(),
            rejection_code: 1,
            retry_after_ms: 250,
            redirect_to_agent_id: "c".into(),
            ..Default::default()
        };
        service
            .reject_handoff(Request::new(rejection.clone()))
            .await
            .unwrap();
        assert_eq!(service.get_response("h1"), Some(rejection));
        assert_eq!(service.get_status("h1"), Some(HandoffStatus::Rejected as i32));
    }

    async fn request(service: &HandoffServiceImpl, id: &str, timeout_ms: u64) {
        let timeout = Duration::from_millis(timeout_ms);
        let request = HandoffRequest {
            request_id: id.into(),
            from_agent: "a".into(),
            to_agent: "b".into(),
            timeout: (timeout_ms > 0).then(|| timeout.try_into().unwrap()),
            ..Default::default()
        };
        service.request_handoff(Request::new(request)).await.unwrap();
    }

    async fn accept(service: &HandoffServiceImpl, id: &str, agent: &str) -> tonic::Code {
        let response = HandoffResponse {
            request_id: id.into(),
            accepting_agent: agent.into(),
            ..Default::default()
        };
        let result = service.accept_handoff(Request::new(response)).await;
        result.map_or_else(|status| status.code(), |_| tonic::Code::Ok)
    }

    async fn finish(service: &HandoffServiceImpl, id: &str, status: HandoffStatus) -> bool {
        complete(service, id, status).await.success
    }

    async fn complete(
        service: &HandoffServiceImpl,
        id: &str,
        status: HandoffStatus,
    ) -> CompleteHandoffResponse {
        let request = CompleteHandoffRequest {
            request_id: id.into(),
            status: status as i32,
        };
        let answer = service.complete_handoff(Request::new(request)).await;
        answer.unwrap().into_inner()
    }

    #[tokio::test]
    async fn only_the_target_can_accept() {
        let service = HandoffServiceImpl::new();
        request(&service, "h", 0).await;
        assert_eq!(accept(&service, "h", "c").await, tonic::Code::PermissionDenied);
        assert_eq!(accept(&service, "h", "").await, tonic::Code::PermissionDenied);
        assert_eq!(accept(&service, "h", "b").await, tonic::Code::Ok);
        let again = accept(&service, "h", "b").await;
        assert_eq!(again, tonic::Code::FailedPrecondition);
    }

    #[tokio::test]
    async fn only_an_accepted_handoff_can_be_completed() {
        let service = HandoffServiceImpl::new();
        request(&service, "h", 0).await;
        assert!(!finish(&service, "h", HandoffStatus::Completed).await);
        assert!(!finish(&service, "h", HandoffStatus::Rejected).await);
        accept(&service, "h", "b").await;
        assert!(finish(&service, "h", HandoffStatus::Completed).await);
        assert!(!finish(&service, "h", HandoffStatus::Expired).await);
    }

    #[tokio::test]
    async fn an_unanswered_handoff_expires() {
        let service = HandoffServiceImpl::new();
        request(&service, "h", 1).await;
        tokio::time::sleep(Duration::from_millis(10)).await;
        assert_eq!(accept(&service, "h", "b").await, tonic::Code::FailedPrecondition);
        assert_eq!(service.get_status("h"), Some(HandoffStatus::Expired as i32));
        let query = GetPendingHandoffsRequest {
            agent_id: "b".into(),
        };
        let pending = service.get_pending_handoffs(Request::new(query)).await;
        assert!(pending.unwrap().into_inner().pending_requests.is_empty());
    }

    #[tokio::test]
    async fn an_expired_handoff_can_be_marked_as_expired() {
        let service = HandoffServiceImpl::new();
        request(&service, "late", 1).await;
        request(&service, "pending", 0).await;
        tokio::time::sleep(Duration::from_millis(10)).await;
        for id in ["late", "late", "pending", "pending"] {
            let answer = complete(&service, id, HandoffStatus::Expired).await;
            assert!(answer.success, "{answer:?}");
            assert_eq!(answer.message, format!("Handoff '{id}' marked as EXPIRED"));
            assert_eq!(service.get_status(id), Some(HandoffStatus::Expired as i32));
        }
        assert!(!finish(&service, "late", HandoffStatus::Completed).await);
    }

    #[tokio::test]
    async fn cancel_delegation_reports_unimplemented() {
        let status = HandoffServiceImpl::new()
            .cancel_delegation(Request::new(CancelDelegation::default()))
            .await
            .unwrap_err();
        assert_eq!(status.code(), tonic::Code::Unimplemented);
    }
}
