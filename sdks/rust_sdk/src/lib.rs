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

//! SW4RM Agentic Protocol - Reference Rust SDK
//!
//! This crate provides a Rust implementation of the SW4RM Agentic Protocol,
//! offering clients, runtime helpers, and utilities for building distributed
//! agents that communicate via gRPC.
//!
//! ## Features
//!
//! - **Type-safe gRPC clients** for all SW4RM protocol services
//! - **Async/await runtime** built on Tokio for high concurrency  
//! - **Cooperative preemption** support for graceful agent shutdown
//! - **Envelope helpers** for message construction and parsing
//! - **Built-in logging and tracing** via tracing crate
//! - **Configurable endpoints** with sensible defaults
//! - **Production-ready** error handling and resource management
//!
//! ## Quick Start
//!
//! ```rust,no_run
//! use sw4rm_sdk::*;
//! use async_trait::async_trait;
//!
//! struct MyAgent {
//!     config: AgentConfig,
//!     preemption: PreemptionManager,
//! }
//!
//! #[async_trait]
//! impl Agent for MyAgent {
//!     async fn on_message(&mut self, envelope: EnvelopeData) -> Result<()> {
//!         println!("Received: {}", envelope.message_id);
//!         Ok(())
//!     }
//!
//!     fn config(&self) -> &AgentConfig { &self.config }
//!     fn preemption_manager(&self) -> &PreemptionManager { &self.preemption }
//! }
//!
//! #[tokio::main]
//! async fn main() -> Result<()> {
//!     let config = AgentConfig::new("my-agent".into(), "My Agent".into());
//!     let agent = MyAgent {
//!         config: config.clone(),
//!         preemption: PreemptionManager::new()
//!     };
//!     let mut runtime = AgentRuntime::new(config);
//!     runtime.run(agent).await
//! }
//! ```

// clippy::result_large_err: `error::Error` carries inline payload fields that
// exceed the 128-byte Err-size threshold enforced by clippy >= 1.87 (this lint
// did not fire on the toolchain the crate was originally linted with). Boxing
// the large variants is a dedicated refactor tracked as a known follow-up;
// the allow is scoped crate-wide until then.
#![allow(clippy::result_large_err)]

pub mod ack_integration;
pub mod acks;
pub mod activity_buffer;
mod activity_journal;
mod transport;
pub mod audit;
pub mod clients;
pub mod config;
pub mod constants;
pub mod control;
pub mod envelope;
pub mod error;
pub mod interceptors;
pub mod negotiation_events;
pub mod persistence;
pub mod runtime;
pub mod secrets;
pub mod types;
pub mod worktree_state;

// Phase 3: New modules for SDK parity
pub mod policy_store;
pub mod quorum;
pub mod voting;

// Phase 4: Parity modules
pub mod state_transitions;
pub mod idempotency;

// Phase 5: LLM client abstraction
pub mod llm;

// Re-export commonly used types
pub use clients::*;
pub use config::*;
pub use control::*;
pub use envelope::*;
pub use error::{Error, Result};
pub use negotiation_events::*;
pub use runtime::*;
pub use secrets::*;
pub use types::*;

// Phase 3: Re-export new modules
pub use audit::{
    AuditPolicy, AuditProof, AuditRecord, Auditor, InMemoryAuditor, NoOpAuditor,
    compute_envelope_hash, create_keyed_proof, create_simple_proof, verify_audit_proof,
    verify_keyed_proof,
};
pub use policy_store::{
    EffectivePolicy, EscalationPolicy, ExecutionPolicy, InMemoryPolicyStore,
    JsonFilePolicyStore, NegotiationPolicy, PolicyStore, ScoringConfig,
};
pub use quorum::{
    default_policy as default_quorum_policy, evaluate as evaluate_quorum, AbstainVote, CriticId,
    DecidedWithAbstains, DecidedWithAvailable, EscalateHitl, FailureAction, MinimumFraction,
    MinimumVotes, QuorumFailure, QuorumOutcome, QuorumPolicy, QuorumRule, RequireAll,
};
pub use state_transitions::{
    is_valid_transition, valid_transitions, validate_transition,
    StateTransitionError as AgentStateTransitionError, state_name,
};
pub use voting::{
    AggregationStrategy, BordaCountAggregator, ConfidenceWeightedAggregator,
    MajorityVoteAggregator, SimpleAverageAggregator, VotingAggregator,
};
pub use idempotency::{
    compute_deterministic_hash, make_idempotency_token, create_idempotency_token, compute_idempotency_token,
};

// Generated protobuf code
#[cfg(feature = "proto")]
pub mod proto {
    // Include generated protobuf files from OUT_DIR
    include!(concat!(env!("OUT_DIR"), "/mod.rs"));
}

// Fallback implementation when proto feature is not available
#[cfg(not(feature = "proto"))]
pub mod proto {
    // Include minimal stubs from OUT_DIR
    include!(concat!(env!("OUT_DIR"), "/mod.rs"));
}

/// SDK version
pub const VERSION: &str = env!("CARGO_PKG_VERSION");

/// SDK name  
pub const SDK_NAME: &str = "sw4rm-rust-sdk";

/// Prelude module for common imports
pub mod prelude {
    pub use crate::{
        constants, new_uuid, now_hlc_stub, Agent, AgentConfig, AgentRuntime, BaseAgent, Endpoints,
        EnvelopeBuilder, EnvelopeData, Error, PreemptionManager, Result,
    };
    pub use async_trait::async_trait;
}

/// Compiles the samples of the documentation. The README also shows the `llm` feature.
#[cfg(doctest)]
mod documentation {
    #[cfg(feature = "llm")]
    #[doc = include_str!("../README.md")]
    struct Readme;

    #[doc = include_str!("../EXAMPLES.md")]
    struct Examples;
}
