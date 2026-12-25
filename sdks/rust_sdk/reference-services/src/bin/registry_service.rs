use std::process::ExitCode;
use sw4rm_services::{listen_address, registry, shutdown};

#[tokio::main]
async fn main() -> ExitCode {
    shutdown::run_binary(serve()).await
}

async fn serve() -> anyhow::Result<()> {
    let addr = listen_address("REGISTRY_PORT", 50052)?;
    let services = shutdown::server().add_service(registry::create_service());
    shutdown::serve(services, addr, "registry", "REGISTRY_PORT").await
}
