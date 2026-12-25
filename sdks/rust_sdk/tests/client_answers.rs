//! Calls that fail, are refused or get no answer never look like success.

use std::time::{Duration, Instant};
use sw4rm_sdk::clients::connector::ConnectorClient;
use sw4rm_sdk::clients::tool::{ExecutionPolicyConfig, ToolCallParams};
use sw4rm_sdk::clients::*;
use sw4rm_sdk::constants::message_type::DATA;
use sw4rm_sdk::proto::sw4rm::{connector, hitl, scheduler, worktree};
use sw4rm_sdk::{EnvelopeBuilder, Error};
use tokio_stream::wrappers::TcpListenerStream;
use tonic::{Request, Response, Status};

type Answer<T> = Result<Response<T>, Status>;

/// Takes connections and never answers.
async fn silent_server() -> (String, tokio::net::TcpListener) {
    let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
    (listener.local_addr().unwrap().to_string(), listener)
}

#[tokio::test]
async fn a_call_without_an_answer_ends_with_a_timeout() {
    let (address, _listener) = silent_server().await;
    let limit = Duration::from_millis(300);
    macro_rules! times_out {
        ($client:ident, |$c:ident| $call:expr) => {
            let mut $c = $client::with_timeout(&address, limit).await.unwrap();
            let started = Instant::now();
            let error = $call.await.err().expect(stringify!($client));
            assert!(
                matches!(error, Error::Timeout(_)),
                concat!(stringify!($client), ": {:?}"),
                error
            );
            assert!(started.elapsed() >= limit);
        };
    }
    let envelope = EnvelopeBuilder::new("a".into(), DATA).build();
    let tool = |policy| ToolCallParams {
        call_id: "c",
        tool_name: "t",
        provider_id: "p",
        content_type: "text/plain",
        args: vec![],
        policy,
        stream: false,
    };
    times_out!(RouterClient, |c| c.send_message(&envelope));
    times_out!(RouterClient, |c| c.ack_delivered("a", 1));
    times_out!(RouterClient, |c| c.health_check());
    times_out!(RegistryClient, |c| c.deregister("a", None));
    times_out!(SchedulerClient, |c| c.get_activity_buffer("a"));
    times_out!(HitlClient, |c| c.decide(1, vec![], vec![], 0));
    times_out!(WorktreeClient, |c| c.worktree_status("a"));
    times_out!(ToolClient, |c| c.call_tool(tool(None)));
    times_out!(ToolClient, |c| c.cancel_tool("c"));
    times_out!(ConnectorClient, |c| c.describe_tools("p"));
    times_out!(NegotiationClient, |c| c.abort("n", "r"));
    times_out!(ReasoningClient, |c| c.check_parallelism("a", "b"));
    times_out!(LoggingClient, |c| c.log("a", "e", "info", "{}", None));
    times_out!(ActivityClient, |c| c.list_artifacts("n", None));
    times_out!(SchedulerPolicyClient, |c| c.list_policy_profiles());

    // The policy of a tool call has its own time limit.
    let mut client = ToolClient::new(&address).await.unwrap();
    let policy = ExecutionPolicyConfig {
        timeout: Some(limit),
        ..Default::default()
    };
    let error = client.call_tool(tool(Some(policy))).await.unwrap_err();
    assert!(matches!(error, Error::Timeout(_)), "{error:?}");
}

/// Answers with the deadline that the caller sent.
struct Person;

#[tonic::async_trait]
impl hitl::hitl_service_server::HitlService for Person {
    async fn decide(&self, request: Request<hitl::HitlInvocation>) -> Answer<hitl::HitlDecision> {
        let deadline = request.metadata().get("grpc-timeout");
        let deadline = deadline.map_or("none", |value| value.to_str().unwrap());
        Ok(Response::new(hitl::HitlDecision {
            rationale: deadline.to_string(),
            ..Default::default()
        }))
    }
}

#[tokio::test]
async fn a_person_has_no_deadline_unless_the_caller_sets_one() {
    let (address, listener) = silent_server().await;
    let server = hitl::hitl_service_server::HitlServiceServer::new(Person);
    tokio::spawn(
        tonic::transport::Server::builder()
            .add_service(server)
            .serve_with_incoming(TcpListenerStream::new(listener)),
    );
    let mut client = HitlClient::new(&address).await.unwrap();
    let decision = client.decide(1, vec![], vec![], 0).await.unwrap();
    assert_eq!(decision.rationale, "none");

    let hour = Duration::from_secs(3600);
    let mut client = HitlClient::with_timeout(&address, hour).await.unwrap();
    let decision = client.decide(1, vec![], vec![], 0).await.unwrap();
    assert_ne!(decision.rationale, "none");
}

#[tokio::test]
async fn an_oversized_message_is_not_sent() {
    let (address, _listener) = silent_server().await;
    let mut client = RouterClient::new(&address).await.unwrap();
    let envelope = EnvelopeBuilder::new("a".into(), DATA)
        .with_payload(vec![0; 4 * 1024 * 1024])
        .build();
    let error = client.send_message(&envelope).await.unwrap_err();
    assert!(
        matches!(error, Error::OversizePayload { limit: 4_194_304, .. }),
        "{error:?}"
    );
}

/// Says no to everything.
#[derive(Clone)]
struct Refusing;

const REASON: &str = "not today";

#[tonic::async_trait]
impl scheduler::scheduler_service_server::SchedulerService for Refusing {
    async fn submit_task(
        &self,
        _: Request<scheduler::SubmitTaskRequest>,
    ) -> Answer<scheduler::SubmitTaskResponse> {
        Ok(Response::new(scheduler::SubmitTaskResponse {
            accepted: false,
            reason: REASON.to_string(),
        }))
    }

    async fn request_preemption(
        &self,
        _: Request<scheduler::PreemptRequest>,
    ) -> Answer<scheduler::PreemptResponse> {
        Ok(Response::new(scheduler::PreemptResponse {
            enqueued: false,
        }))
    }

    async fn shutdown_agent(
        &self,
        _: Request<scheduler::ShutdownAgentRequest>,
    ) -> Answer<scheduler::ShutdownAgentResponse> {
        Ok(Response::new(scheduler::ShutdownAgentResponse {
            ok: false,
        }))
    }

    async fn poll_activity_buffer(
        &self,
        _: Request<scheduler::PollActivityBufferRequest>,
    ) -> Answer<scheduler::PollActivityBufferResponse> {
        Err(Status::unimplemented(""))
    }

    async fn purge_activity(
        &self,
        _: Request<scheduler::PurgeActivityRequest>,
    ) -> Answer<scheduler::PurgeActivityResponse> {
        Err(Status::unimplemented(""))
    }
}

#[tonic::async_trait]
impl worktree::worktree_service_server::WorktreeService for Refusing {
    async fn bind(&self, _: Request<worktree::BindRequest>) -> Answer<worktree::BindResponse> {
        Ok(Response::new(worktree::BindResponse {
            ok: false,
            reason: REASON.to_string(),
        }))
    }

    async fn unbind(
        &self,
        _: Request<worktree::UnbindRequest>,
    ) -> Answer<worktree::UnbindResponse> {
        Ok(Response::new(worktree::UnbindResponse { ok: false }))
    }

    async fn request_switch(
        &self,
        _: Request<worktree::SwitchRequest>,
    ) -> Answer<worktree::StatusResponse> {
        Err(Status::unimplemented(""))
    }

    async fn approve_switch(
        &self,
        _: Request<worktree::SwitchApprove>,
    ) -> Answer<worktree::StatusResponse> {
        Err(Status::unimplemented(""))
    }

    async fn reject_switch(
        &self,
        _: Request<worktree::SwitchReject>,
    ) -> Answer<worktree::StatusResponse> {
        Err(Status::unimplemented(""))
    }

    async fn status(
        &self,
        _: Request<worktree::StatusRequest>,
    ) -> Answer<worktree::StatusResponse> {
        Err(Status::unimplemented(""))
    }
}

#[tonic::async_trait]
impl connector::connector_service_server::ConnectorService for Refusing {
    async fn register_provider(
        &self,
        _: Request<connector::ProviderRegisterRequest>,
    ) -> Answer<connector::ProviderRegisterResponse> {
        Ok(Response::new(connector::ProviderRegisterResponse {
            ok: false,
            reason: REASON.to_string(),
        }))
    }

    async fn describe_tools(
        &self,
        _: Request<connector::DescribeToolsRequest>,
    ) -> Answer<connector::DescribeToolsResponse> {
        Err(Status::unimplemented(""))
    }
}

#[tokio::test]
async fn a_refusal_is_an_error_with_its_reason() {
    let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
    let address = listener.local_addr().unwrap().to_string();
    tokio::spawn(
        tonic::transport::Server::builder()
            .add_service(scheduler::scheduler_service_server::SchedulerServiceServer::new(Refusing))
            .add_service(worktree::worktree_service_server::WorktreeServiceServer::new(Refusing))
            .add_service(connector::connector_service_server::ConnectorServiceServer::new(Refusing))
            .serve_with_incoming(TcpListenerStream::new(listener)),
    );

    let mut scheduler = SchedulerClient::new(&address).await.unwrap();
    let mut submit = async |priority| {
        let task = scheduler.submit_task("t", "a", priority, vec![], "text/plain", "");
        task.await.unwrap_err()
    };
    for priority in [-19, 20] {
        let error = submit(priority).await.to_string();
        assert!(error.contains(REASON), "{error}");
    }
    for priority in [-20, 21] {
        let error = submit(priority).await;
        assert!(matches!(error, Error::Validation(_)), "{error}");
    }
    assert!(scheduler.request_preemption("a", "t", "r").await.is_err());
    assert!(scheduler.shutdown_agent("a", None).await.is_err());

    let mut worktree = WorktreeClient::new(&address).await.unwrap();
    let error = worktree.bind_worktree("a", "r", "w").await.unwrap_err();
    assert!(error.to_string().contains(REASON), "{error}");
    assert!(worktree.unbind_worktree("a", "w").await.is_err());

    let mut connector = ConnectorClient::new(&address).await.unwrap();
    let error = connector.register_provider("p", vec![]).await.unwrap_err();
    assert!(error.to_string().contains(REASON), "{error}");
}
