use std::process::ExitCode;
use sw4rm_services::{listen_address, router, shutdown};

#[tokio::main]
async fn main() -> ExitCode {
    shutdown::run_binary(serve()).await
}

async fn serve() -> anyhow::Result<()> {
    let addr = listen_address("ROUTER_PORT", 50051)?;
    let services = shutdown::server().add_service(router::configured_service()?);
    shutdown::serve(services, addr, "router", "ROUTER_PORT").await
}
