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

//! SW4RM Coordination Services Server Binary.
//!
//! This binary runs a unified gRPC server that hosts all three coordination
//! services:
//! - HandoffService
//! - WorkflowService
//! - NegotiationRoomService
//!
//! Usage:
//!   # Run with default port (50060)
//!   cargo run --bin coordination-service
//!
//!   # Run with custom port
//!   cargo run --bin coordination-service -- --port 50061
//!
//! It listens on this machine only. Set REFERENCE_BIND_HOST to change that. All state is
//! in memory: a restart loses it.

use clap::Parser;
use std::process::ExitCode;
use tracing::Level;

use sw4rm_services::coordination::{
    HandoffServiceImpl, NegotiationRoomServiceImpl, WorkflowServiceImpl,
};
use sw4rm_services::{bind_host, shutdown};

/// SW4RM Coordination Services Server
#[derive(Parser, Debug)]
#[command(author, version, about, long_about = None)]
struct Args {
    /// Port to listen on
    #[arg(short, long, default_value = "50060", env = "COORDINATION_PORT")]
    port: u16,

    /// Enable verbose logging
    #[arg(short, long)]
    verbose: bool,
}

#[tokio::main]
async fn main() -> ExitCode {
    let args = Args::parse();
    let level = if args.verbose {
        Level::DEBUG
    } else {
        Level::INFO
    };
    tracing_subscriber::fmt().with_max_level(level).init();
    shutdown::exit_code(serve(args.port).await)
}

async fn serve(port: u16) -> anyhow::Result<()> {
    let services = shutdown::server()
        .add_service(HandoffServiceImpl::new().into_service())
        .add_service(WorkflowServiceImpl::new().into_service())
        .add_service(NegotiationRoomServiceImpl::new().into_service());
    let addr = (bind_host()?, port).into();
    shutdown::serve(services, addr, "coordination", "COORDINATION_PORT").await
}
