use clap::Parser;
use std::net::SocketAddr;
use std::process::ExitCode;
use sw4rm_services::{registry, router, shutdown};

/// Run the SW4RM Registry and Router in one process
#[derive(Parser)]
#[command(name = "start-services")]
struct Args {
    #[arg(long, default_value = "127.0.0.1:50052")]
    registry_addr: SocketAddr,

    #[arg(long, default_value = "127.0.0.1:50051")]
    router_addr: SocketAddr,
}

#[tokio::main]
async fn main() -> ExitCode {
    shutdown::run_binary(serve(Args::parse())).await
}

async fn serve(args: Args) -> anyhow::Result<()> {
    let registry = shutdown::server().add_service(registry::create_service());
    let router = shutdown::server().add_service(router::configured_service()?);
    tokio::try_join!(
        shutdown::serve(registry, args.registry_addr, "registry", "--registry-addr"),
        shutdown::serve(router, args.router_addr, "router", "--router-addr"),
    )?;
    Ok(())
}
