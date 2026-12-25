use std::process::ExitCode;
use sw4rm_services::{agents::{frontend, keep_running}, shutdown};

#[tokio::main]
async fn main() -> ExitCode {
    shutdown::run_binary(keep_running(frontend::run)).await
}
