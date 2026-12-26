use thiserror::Error;

/// Result type alias for SW4RM SDK operations
pub type Result<T> = std::result::Result<T, Error>;

/// SW4RM SDK Error types
#[derive(Error, Debug)]
pub enum Error {
    #[error("gRPC transport error: {0}")]
    Transport(#[from] tonic::transport::Error),

    #[error("gRPC status error: {0}")]
    Status(#[source] tonic::Status),

    #[error("Serialization error: {0}")]
    Serialization(#[from] serde_json::Error),

    #[error("Invalid envelope: {0}")]
    InvalidEnvelope(String),

    #[error("Agent not found: {0}")]
    AgentNotFound(String),

    #[error("Not found: {0}")]
    NotFound(String),

    #[error("Validation error: {0}")]
    Validation(String),

    #[error("Connection error: {0}")]
    Connection(String),

    #[error("Timeout error: {0}")]
    Timeout(String),

    #[error("Configuration error: {0}")]
    Config(String),

    #[error("Protocol error: {0}")]
    Protocol(String),

    #[error("IO error: {0}")]
    Io(#[from] std::io::Error),

    #[error("Persistence load error: {0}")]
    Persistence(String),

    #[error("UUID error: {0}")]
    Uuid(#[from] uuid::Error),

    #[error("Internal error: {0}")]
    Internal(String),

    #[error("Message of {size} bytes is over the limit of {limit} bytes")]
    OversizePayload { size: usize, limit: usize },

    #[error("Unsupported message type: {0}")]
    UnsupportedMessageType(i32),

    #[error("Buffer full: {current}/{max} items")]
    BufferFull { current: usize, max: usize },

    #[error("Negotiation failed: {0}")]
    NegotiationFailed(String),

    #[error("Worktree error: {0}")]
    WorktreeError(String),

    #[error("Policy violation: {0}")]
    PolicyViolation(String),

    #[error("Duplicate detected: {0}")]
    DuplicateDetected(String),

    #[error("Agent {agent_id} preempted: {reason}")]
    Preemption { agent_id: String, reason: String },
}

/// An ended time limit becomes [`Error::Timeout`]. Everything else stays a
/// [`Error::Status`].
impl From<tonic::Status> for Error {
    fn from(status: tonic::Status) -> Self {
        // tonic reports its own time limit as a cancellation.
        let ended_here =
            status.code() == tonic::Code::Cancelled && status.message() == "Timeout expired";
        if ended_here || status.code() == tonic::Code::DeadlineExceeded {
            return Self::Timeout(format!("no answer in time: {}", status.message()));
        }
        Self::Status(status)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_status_error_names_the_status_as_its_source() {
        let error = Error::from(tonic::Status::not_found("no such agent"));
        let source = std::error::Error::source(&error).expect("a source");
        assert!(source.downcast_ref::<tonic::Status>().is_some());
    }
}
