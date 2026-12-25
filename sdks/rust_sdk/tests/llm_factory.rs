//! Tests that need a process of their own: they set environment variables and
//! count a warning that appears once per process.

use std::io::Write;
use std::sync::{Arc, Mutex};
use sw4rm_sdk::llm::create_llm_client;

#[derive(Clone, Default)]
struct Log(Arc<Mutex<Vec<u8>>>);

impl Write for Log {
    fn write(&mut self, bytes: &[u8]) -> std::io::Result<usize> {
        self.0.lock().unwrap().write(bytes)
    }
    fn flush(&mut self) -> std::io::Result<()> {
        Ok(())
    }
}

#[test]
fn environment_settings_of_the_factory() {
    let log = Log::default();
    let writer = log.clone();
    tracing_subscriber::fmt()
        .with_max_level(tracing::Level::WARN)
        .with_writer(move || writer.clone())
        .init();
    let warnings = || {
        let log = String::from_utf8(log.0.lock().unwrap().clone()).unwrap();
        log.matches("using the mock client").count()
    };

    create_llm_client(Some("mock"), None).unwrap();
    assert_eq!(warnings(), 0);
    // An empty variable counts as missing.
    std::env::set_var("LLM_CLIENT_TYPE", "");
    create_llm_client(None, None).unwrap();
    create_llm_client(None, None).unwrap();
    assert_eq!(warnings(), 1);

    #[cfg(feature = "llm")]
    {
        let home = tempfile::tempdir().unwrap();
        std::fs::write(home.path().join(".anthropic"), "\nfirst\nsecond\n").unwrap();
        std::env::set_var("HOME", home.path());
        std::env::remove_var("ANTHROPIC_API_KEY");
        std::env::set_var("ANTHROPIC_DEFAULT_MODEL", " ");
        let client = sw4rm_sdk::llm::AnthropicClient::new(None, None, None).unwrap();
        assert!(format!("{client:?}").contains("claude-sonnet-5-6"));
    }
}
