use clap::Parser;
use std::net::SocketAddr;
use std::process::ExitCode;
use sw4rm_services::{listen_address, registry, router, shutdown};

/// Run the SW4RM Registry and Router in one process
#[derive(Parser)]
#[command(name = "start-services")]
struct Args {
    /// By default REFERENCE_BIND_HOST and REGISTRY_PORT, or 127.0.0.1:50052
    #[arg(long)]
    registry_addr: Option<SocketAddr>,

    /// By default REFERENCE_BIND_HOST and ROUTER_PORT, or 127.0.0.1:50051
    #[arg(long)]
    router_addr: Option<SocketAddr>,
}

#[tokio::main]
async fn main() -> ExitCode {
    shutdown::run_binary(serve(Args::parse())).await
}

async fn serve(args: Args) -> anyhow::Result<()> {
    let address = |given: Option<SocketAddr>, setting, port| match given {
        Some(address) => Ok(address),
        None => listen_address(setting, port),
    };
    let registry_addr = address(args.registry_addr, "REGISTRY_PORT", 50052)?;
    let router_addr = address(args.router_addr, "ROUTER_PORT", 50051)?;
    let registry = shutdown::server().add_service(registry::create_service());
    let router = shutdown::server().add_service(router::configured_service()?);
    tokio::try_join!(
        shutdown::serve(registry, registry_addr, "registry", "--registry-addr"),
        shutdown::serve(router, router_addr, "router", "--router-addr"),
    )?;
    Ok(())
}
