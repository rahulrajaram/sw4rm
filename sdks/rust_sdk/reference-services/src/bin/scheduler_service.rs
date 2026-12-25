use std::process::ExitCode;
use sw4rm_services::{agents, listen_address, scheduler, shutdown};

#[tokio::main]
async fn main() -> ExitCode {
    shutdown::run_binary(serve()).await
}

/// The gRPC service, and the demo agent that turns prompts into commands.
async fn serve() -> anyhow::Result<()> {
    let addr = listen_address("SCHEDULER_PORT", 50053)?;
    let services = shutdown::server().add_service(scheduler::create_service());
    tokio::select! {
        result = shutdown::serve(services, addr, "scheduler", "SCHEDULER_PORT") => result,
        result = agents::keep_running(agents::scheduler::run_control) => result,
    }
}
