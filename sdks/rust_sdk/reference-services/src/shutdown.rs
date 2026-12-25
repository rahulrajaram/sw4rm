//! Stops a service cleanly on SIGINT or SIGTERM.

use std::io;
use std::net::SocketAddr;
use std::time::Duration;
use tokio::signal::unix::{signal, SignalKind};
use tonic::transport::server::Router;
use tracing::info;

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

/// Serve until the process is asked to stop, then let open calls finish.
pub async fn serve(services: Router, addr: SocketAddr) -> anyhow::Result<()> {
    let (stop, stopped) = tokio::sync::oneshot::channel::<()>();
    let server = services.serve_with_shutdown(addr, async {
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
