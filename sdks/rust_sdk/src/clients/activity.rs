use crate::proto::sw4rm::activity::activity_service_client::ActivityServiceClient;
use crate::proto::sw4rm::activity::{AppendArtifactRequest, Artifact, ListArtifactsRequest};
use std::time::Duration;
use crate::transport::{self, Connection, DEFAULT_DEADLINE};
use crate::Result;

#[derive(Debug, Clone)]
pub struct ActivityClient {
    client: ActivityServiceClient<Connection>,
}

impl ActivityClient {
    /// Connect to the activity service.
    ///
    /// Each call has 30 seconds to finish and then returns [`Error::Timeout`](crate::Error::Timeout).
    pub async fn new(endpoint: &str) -> Result<Self> {
        Self::with_timeout(endpoint, DEFAULT_DEADLINE).await
    }

    /// Connect with another time limit for each call. `Duration::MAX` means none.
    pub async fn with_timeout(endpoint: &str, timeout: Duration) -> Result<Self> {
        let connection = transport::connect("activity", endpoint, timeout).await?;
        Ok(Self {
            client: ActivityServiceClient::new(connection),
        })
    }

    pub async fn append_artifact(&mut self, artifact: Artifact) -> Result<bool> {
        let req = AppendArtifactRequest {
            artifact: Some(artifact),
        };
        let res = self
            .client
            .append_artifact(tonic::Request::new(req))
            .await?
            .into_inner();
        if !res.ok {
            tracing::warn!("Refused by the activity service: {}", res.reason);
        }
        Ok(res.ok)
    }

    pub async fn list_artifacts(
        &mut self,
        negotiation_id: &str,
        kind: Option<&str>,
    ) -> Result<Vec<Artifact>> {
        let req = ListArtifactsRequest {
            negotiation_id: negotiation_id.to_string(),
            kind: kind.unwrap_or("").to_string(),
        };
        let res = self
            .client
            .list_artifacts(tonic::Request::new(req))
            .await?
            .into_inner();
        Ok(res.items)
    }
}
