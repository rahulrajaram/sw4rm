use anyhow::Result;
use serde_json::Value;
use std::path::PathBuf;
use tokio::time::{sleep, Duration};
use tracing::{info, warn};

use super::claude_cli::{llm_allowed, Claude, ALLOW_LLM_ENV};
use sw4rm_sdk::clients::{registry::RegistryClient, router::RouterClient};
use sw4rm_sdk::constants;
use sw4rm_sdk::envelope::EnvelopeBuilder;
use sw4rm_sdk::proto::sw4rm::common::AgentState;
use sw4rm_sdk::types::AgentDescriptor;

const CT_SCHED_CMD: &str = "application/vnd.sw4rm.scheduler.command+json;v=1";

fn demo_root() -> PathBuf { std::env::current_dir().unwrap_or_else(|_| PathBuf::from(".")) .join("agents") }
fn session_file() -> PathBuf { demo_root().join(".scheduler_session_id") }

pub async fn run_control() -> Result<()> {
    let router_host = std::env::var("ROUTER_HOST").unwrap_or_else(|_| "localhost".into());
    let router_port = std::env::var("ROUTER_PORT").unwrap_or_else(|_| "50051".into());
    let registry_host = std::env::var("REGISTRY_HOST").unwrap_or_else(|_| "localhost".into());
    let registry_port = std::env::var("REGISTRY_PORT").unwrap_or_else(|_| "50052".into());
    let router_ep = format!("http://{}:{}", router_host, router_port);
    let registry_ep = format!("http://{}:{}", registry_host, registry_port);

    let mut router = RouterClient::new(&router_ep).await?;
    let mut registry = RegistryClient::new(&registry_ep).await?;
    let agent_id = "scheduler".to_string();
    let agent = AgentDescriptor::new(agent_id.clone(), "Scheduler".into())
        .with_description("CONTROL orchestrator".into())
        .with_capabilities(vec!["scheduler".into()]);
    let _ = registry.register(&agent).await;

    // Heartbeats, until this function returns
    let mut hb_registry = RegistryClient::new(&registry_ep).await?;
    let mut heartbeats = tokio::task::JoinSet::new();
    heartbeats.spawn(async move { loop { let _ = hb_registry.heartbeat(&"scheduler", AgentState::Unspecified, None).await; sleep(Duration::from_secs(30)).await; } });

    info!("[scheduler] waiting for CONTROL…");
    let mut claude = Claude::new(session_file());
    let mut stream = router.stream_incoming_with_seq(&agent_id).await?;
    while let Some(item) = tokio_stream::StreamExt::next(&mut stream).await {
        let item = match item { Ok(e) => e, Err(e) => { warn!("[scheduler] stream error: {}", e); continue; } };
        // Before the work: an LLM call can take longer than the router waits.
        if let Err(e) = router.ack_delivered(&agent_id, item.seq).await { warn!("[scheduler] not acknowledged: {}", e); }
        let env = item.envelope;
        if env.content_type != CT_SCHED_CMD { continue; }
        let payload_s = String::from_utf8(env.payload.clone()).unwrap_or_default();
        let cmd: Value = serde_json::from_str(&payload_s).unwrap_or(Value::Null);
        let stage = cmd.get("stage").and_then(|v| v.as_str()).unwrap_or("");
        let params = cmd.get("params").or_else(|| cmd.get("input")).cloned().unwrap_or(Value::Object(serde_json::Map::new()));
        let corr = env.correlation_id.clone();
        // Every agent gets every message; without `to` it is for the scheduler.
        if cmd.get("to").is_some_and(|to| to != "scheduler") { continue; }
        let asks_llm = matches!(stage, "prompt" | "plan") || (stage == "run" && params.get("commands").is_none());
        if asks_llm && !llm_allowed() {
            warn!("[scheduler] {:?} refused: set {}=1 to let messages start LLM calls", stage, ALLOW_LLM_ENV);
            continue;
        }

        if stage == "prompt" || stage == "plan" {
            let user_text = params.get("prompt").and_then(|v| v.as_str()).unwrap_or("");
            let plan = claude.run(user_text);
            let backend_prompt = plan.get("backend").and_then(|v| v.as_str()).unwrap_or("");
            let frontend_prompt = plan.get("frontend").and_then(|v| v.as_str()).unwrap_or("");
            let mk = |to: &str, prompt: &str| serde_json::json!({"schema_version":1, "to": to, "stage":"generate", "params": {"prompt": prompt}});
            for (to, prompt) in [("backend", backend_prompt), ("frontend", frontend_prompt)] {
                if prompt.is_empty() { continue; }
                let env_out = EnvelopeBuilder::new(agent_id.clone(), constants::message_type::CONTROL)
                    .with_payload(serde_json::to_vec(&mk(to, prompt)).unwrap())
                    .with_content_type(CT_SCHED_CMD.to_string())
                    .with_correlation_id(corr.clone())
                    .build();
                let _ = router.send_message(&env_out).await;
            }
        } else if stage == "run" {
            // Campaign R2: every dispatched run command must survive the
            // shared allowlist; caller pass-through is validated, not trusted.
            let mut commands = params.get("commands").cloned();
            if commands.is_none() {
                let guidance = params.get("prompt").cloned().unwrap_or(serde_json::json!(""));
                let run_prompt = format!(
                    "{}{}{}\n\nGuidance: {}",
                    "Return JSON ONLY as {\\\"commands\\\": { backend: { run_cmd }, frontend: { run_cmd } } }.",
                    " Execution cwd for agents is ./generated_app.",
                    " An interpreter and a file only, without interpreter options (no shell compounds, no cd). Backend example: 'python3 backend/server.py'; Frontend example: 'python3 frontend/server.py'.",
                    guidance
                );
                let run_obj = claude.run(&run_prompt);
                commands = run_obj.get("commands").cloned();
            }
            let resolve_argv = |raw: Option<&str>| -> Result<Vec<String>, String> {
                match raw {
                    Some(cmd) if !cmd.trim().is_empty() => super::run_policy::validate_run_cmd_string(cmd),
                    _ => Err("missing run_cmd".into()),
                }
            };
            let backend_argv = resolve_argv(commands.as_ref().and_then(|c| c.get("backend").and_then(|b| b.get("run_cmd")).and_then(|v| v.as_str())));
            let frontend_argv = resolve_argv(commands.as_ref().and_then(|c| c.get("frontend").and_then(|b| b.get("run_cmd")).and_then(|v| v.as_str())));
            let (backend_argv, frontend_argv) = match (backend_argv, frontend_argv) {
                (Ok(b), Ok(f)) => (b, f),
                (b, f) => {
                    warn!("[scheduler] run command rejected by allowlist: backend={:?} frontend={:?}",
                        b.err(), f.err());
                    continue;
                }
            };
            let mk_run = |to: &str, argv: &[String]| serde_json::json!({"schema_version":1, "to": to, "stage":"run", "params": {"cmd_argv": argv, "confirm": true}});
            for (to, argv) in [("backend", backend_argv), ("frontend", frontend_argv)] {
                let env_out = EnvelopeBuilder::new(agent_id.clone(), constants::message_type::CONTROL)
                    .with_payload(serde_json::to_vec(&mk_run(to, &argv)).unwrap())
                    .with_content_type(CT_SCHED_CMD.to_string())
                    .with_correlation_id(corr.clone())
                    .build();
                let _ = router.send_message(&env_out).await;
            }
        }
    }
    Ok(())
}

