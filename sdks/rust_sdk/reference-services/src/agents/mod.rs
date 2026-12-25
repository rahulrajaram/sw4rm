pub mod backend;
pub mod claude_cli;
pub mod frontend;
pub mod run_policy;
pub mod scheduler;

/// Run an agent again whenever its message stream ends, for example because the router
/// restarted. A failure of the first start is returned.
pub async fn keep_running<F>(run: impl Fn() -> F) -> anyhow::Result<()>
where
    F: std::future::Future<Output = anyhow::Result<()>>,
{
    run().await?;
    loop {
        tracing::warn!("the message stream ended; connecting again");
        tokio::time::sleep(std::time::Duration::from_secs(1)).await;
        if let Err(error) = run().await {
            tracing::warn!("{error:#}");
        }
    }
}
