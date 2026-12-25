use std::process::ExitCode;
use sw4rm_services::{agents::{backend, keep_running}, shutdown};

#[tokio::main]
async fn main() -> ExitCode {
    shutdown::run_binary(keep_running(backend::run)).await
}
