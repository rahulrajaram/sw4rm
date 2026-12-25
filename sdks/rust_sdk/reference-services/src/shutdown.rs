//! Runs a service, and stops it cleanly on SIGINT or SIGTERM.

use std::future::Future;
use std::io;
use std::net::SocketAddr;
use std::process::ExitCode;
use std::time::Duration;
use tokio::signal::unix::{signal, SignalKind};
use tonic::transport::server::{Router, TcpIncoming};
use tonic::transport::Server;
use tracing::{error, info};
use tracing_subscriber::EnvFilter;

/// How long open calls may take to finish. Agents keep their message streams
/// open, so the service cannot wait for all of them.
const GRACE: Duration = Duration::from_secs(1);

/// Wait until the process is asked to stop.
pub async fn stop_requested() -> io::Result<()> {
    let mut interrupt = signal(SignalKind::interrupt())?;
    let mut terminate = signal(SignalKind::terminate())?;
    tokio::select! {
        _ = interrupt.recv() => {}
        _ = terminate.recv() => {}
    }
    Ok(())
}

/// Run a service binary: log to stdout, and report a failure in the exit code.
/// `RUST_LOG` sets the log level, by default `info`.
pub async fn run_binary(service: impl Future<Output = anyhow::Result<()>>) -> ExitCode {
    let level = EnvFilter::try_from_default_env().unwrap_or_else(|_| EnvFilter::new("info"));
    tracing_subscriber::fmt().with_env_filter(level).init();
    exit_code(service.await)
}

/// The exit code of a service. A failure is logged.
pub fn exit_code(result: anyhow::Result<()>) -> ExitCode {
    match result {
        Ok(()) => ExitCode::SUCCESS,
        Err(error) => {
            error!("{error:#}");
            ExitCode::FAILURE
        }
    }
}

/// A server that answers the gRPC health check for the whole process.
pub fn server() -> Router {
    let (_, health) = tonic_health::server::health_reporter();
    Server::builder().add_service(health)
}

/// Serve until the process is asked to stop, then let open calls finish.
///
/// `name` and `port_setting` tell a reader of the log what listens where, and which
/// environment variable changes it.
pub async fn serve(
    services: Router,
    addr: SocketAddr,
    name: &str,
    port_setting: &str,
) -> anyhow::Result<()> {
    let listener = tokio::net::TcpListener::bind(addr).await.map_err(|error| {
        anyhow::anyhow!(
            "the {name} service cannot listen on {addr}: {error}. Set {port_setting} to use \
             another port."
        )
    })?;
    let addr = listener.local_addr()?;
    let incoming = TcpIncoming::from_listener(listener, true, None)
        .map_err(|error| anyhow::anyhow!("the {name} service cannot listen on {addr}: {error}"))?;
    info!("{} service listening on {}", name, addr);

    let (stop, stopped) = tokio::sync::oneshot::channel::<()>();
    let server = services.serve_with_incoming_shutdown(incoming, async {
        let _ = stopped.await;
    });
    tokio::pin!(server);
    tokio::select! {
        result = &mut server => return Ok(result?),
        result = stop_requested() => result?,
    }
    info!("Stopping");
    let _ = stop.send(());
    match tokio::time::timeout(GRACE, server).await {
        Ok(result) => Ok(result?),
        Err(_) => Ok(()),
    }
}
