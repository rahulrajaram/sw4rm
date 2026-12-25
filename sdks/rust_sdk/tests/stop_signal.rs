//! An idle agent that gets SIGTERM shuts down properly.
//!
//! The only test in this file, because the signal goes to the whole process.
#![cfg(unix)]

use std::time::Duration;
use sw4rm_sdk::prelude::*;
use sw4rm_sdk::proto::sw4rm::{registry, router};
use tokio::sync::mpsc::{unbounded_channel, UnboundedSender};
use tokio_stream::wrappers::TcpListenerStream;
use tonic::{Request, Response, Status};

type Answer<T> = std::result::Result<Response<T>, Status>;

#[derive(Clone)]
struct Services(UnboundedSender<&'static str>);

#[tonic::async_trait]
impl registry::registry_service_server::RegistryService for Services {
    async fn register_agent(
        &self,
        _: Request<registry::RegisterAgentRequest>,
    ) -> Answer<registry::RegisterAgentResponse> {
        Ok(Response::new(registry::RegisterAgentResponse {
            accepted: true,
            reason: String::new(),
        }))
    }

    async fn heartbeat(
        &self,
        _: Request<registry::HeartbeatRequest>,
    ) -> Answer<registry::HeartbeatResponse> {
        Ok(Response::new(registry::HeartbeatResponse { ok: true }))
    }

    async fn deregister_agent(
        &self,
        _: Request<registry::DeregisterAgentRequest>,
    ) -> Answer<registry::DeregisterAgentResponse> {
        self.0.send("deregistered").unwrap();
        Ok(Response::new(registry::DeregisterAgentResponse {
            ok: true,
        }))
    }
}

#[tonic::async_trait]
impl router::router_service_server::RouterService for Services {
    async fn send_message(
        &self,
        _: Request<router::SendMessageRequest>,
    ) -> Answer<router::SendMessageResponse> {
        Err(Status::unimplemented(""))
    }

    type StreamIncomingStream =
        tokio_stream::Pending<std::result::Result<router::StreamItem, Status>>;

    /// Like a router that sends no headers before the first message.
    async fn stream_incoming(
        &self,
        _: Request<router::StreamRequest>,
    ) -> Answer<Self::StreamIncomingStream> {
        self.0.send("subscribed").unwrap();
        std::future::pending().await
    }

    async fn ack_delivery(
        &self,
        _: Request<router::DeliveryAckRequest>,
    ) -> Answer<router::DeliveryAckResponse> {
        Err(Status::unimplemented(""))
    }
}

#[tokio::test]
async fn sigterm_ends_an_idle_agent_in_order() {
    let (tx, mut seen) = unbounded_channel();
    let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
    let address = listener.local_addr().unwrap().to_string();
    let services = Services(tx);
    tokio::spawn(
        tonic::transport::Server::builder()
            .add_service(registry::registry_service_server::RegistryServiceServer::new(
                services.clone(),
            ))
            .add_service(router::router_service_server::RouterServiceServer::new(services))
            .serve_with_incoming(TcpListenerStream::new(listener)),
    );
    let endpoints = Endpoints {
        registry: address.clone(),
        router: address.clone(),
        scheduler: address,
        ..Endpoints::default()
    };
    let config = AgentConfig::new("idle".into(), "Idle".into()).with_endpoints(endpoints);
    let dir = tempfile::tempdir().unwrap();
    let mut runtime =
        AgentRuntime::new(config.clone()).with_activity_file(dir.path().join("agent.json"));
    let run = tokio::spawn(async move { runtime.run(BaseAgent::new(config)).await });

    let limit = Duration::from_secs(120);
    let next = tokio::time::timeout(limit, seen.recv()).await.unwrap();
    assert_eq!(next, Some("subscribed"));
    let own_pid = std::process::id().to_string();
    let sent = std::process::Command::new("kill")
        .args(["-TERM", &own_pid])
        .status();
    assert!(sent.unwrap().success());
    let ended = tokio::time::timeout(limit, run).await.unwrap();
    ended.unwrap().unwrap();
    assert_eq!(seen.recv().await, Some("deregistered"));
}
