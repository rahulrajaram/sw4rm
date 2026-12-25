use anyhow::Result;
use base64::Engine;
use serde_json::{json, Value};
use std::fs;
use std::path::{Path, PathBuf};
use tokio::time::{sleep, Duration};
use tracing::{info, warn};
use std::os::unix::fs::PermissionsExt;

use super::claude_cli::{llm_allowed, llm_disabled, Claude};
use super::run_policy::{execute_run_stage, run_allowed};
use sw4rm_sdk::clients::{registry::RegistryClient, router::RouterClient};
use sw4rm_sdk::constants;
use sw4rm_sdk::envelope::EnvelopeBuilder;
use sw4rm_sdk::proto::sw4rm::common::AgentState;
use sw4rm_sdk::types::AgentDescriptor;

const CT_SCHED_CMD: &str = "application/vnd.sw4rm.scheduler.command+json;v=1";
const CT_AGENT_REPORT: &str = "application/vnd.sw4rm.agent.report+json;v=1";

fn root_dir() -> PathBuf { std::env::current_dir().unwrap_or_else(|_| PathBuf::from(".")) }
fn demo_root() -> PathBuf { root_dir().join("agents") }
fn gen_root() -> PathBuf { demo_root().join("generated_app").join("frontend") }
fn session_file() -> PathBuf { demo_root().join(".frontend_session_id") }

fn ensure_workspace() { let _ = fs::create_dir_all(gen_root()); }

fn normalize_rel(rel: &str) -> PathBuf {
    let s = rel.replace('\\', "/");
    let mut parts: Vec<&str> = s.split('/')
        .filter(|p| !p.is_empty() && *p != "." && *p != "..")
        .collect();
    if parts.first() == Some(&"generated_app") { parts.remove(0); }
    if parts.first() == Some(&"frontend") { parts.remove(0); }
    if parts.is_empty() { parts.push("unknown.txt"); }
    let mut out = PathBuf::new();
    for p in parts { out.push(p); }
    out
}

// The run policy allows no interpreter options, so not `python3 -m http.server`.
const SERVER_PY: &str = r#"#!/usr/bin/env python3
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
if __name__ == '__main__':
    handler = partial(SimpleHTTPRequestHandler, directory=Path(__file__).parent)
    ThreadingHTTPServer(('127.0.0.1', 5173), handler).serve_forever()
"#;

fn write_frontend_files(root: &Path, result_obj: &Value, fallback_prompt: &str) -> Vec<String> {
    let mut written = Vec::new();
    if let Some(files) = result_obj.get("files").and_then(|v| v.as_array()).filter(|files| !files.is_empty()) {
        for f in files {
            let rel = f.get("path").and_then(|v| v.as_str()).unwrap_or("unknown.txt");
            let out_path = root.join(normalize_rel(rel));
            if let Some(parent) = out_path.parent() { let _ = fs::create_dir_all(parent); }
            let encoding = f.get("encoding").and_then(|v| v.as_str()).unwrap_or("").to_ascii_lowercase();
            if f.get("content_b64").is_some() || encoding == "base64" {
                let b64 = f.get("content_b64").or_else(|| f.get("content")).and_then(|v| v.as_str()).unwrap_or("");
                let data = base64::engine::general_purpose::STANDARD.decode(b64).unwrap_or_default();
                let _ = fs::write(&out_path, data);
            } else {
                let text = f.get("content").and_then(|v| v.as_str()).unwrap_or("");
                let _ = fs::write(&out_path, text);
            }
            if f.get("executable").and_then(|v| v.as_bool()).unwrap_or(false) {
                let _ = fs::set_permissions(&out_path, fs::Permissions::from_mode(0o755));
            }
            if let Ok(rel) = out_path.strip_prefix(root) { written.push(rel.to_string_lossy().to_string()); }
        }
        // The model is asked for static files only.
        if !root.join("server.py").exists() {
            let _ = fs::write(root.join("server.py"), SERVER_PY);
            written.push("server.py".into());
        }
        return written;
    }
    // Fallback minimal frontend
    let index_html = r#"<!doctype html>
<html><head><meta charset=\"utf-8\"><title>Frontend</title></head>
<body>
  <h1>Frontend</h1>
  <button id=\"btn\">Call Backend</button>
  <pre id=\"out\"></pre>
  <script src=\"index.js\"></script>
</body></html>
"#;
    let index_js = r#"
const qs = new URLSearchParams(location.search);
const backend = qs.get('backend_url') || 'http://localhost:8000';
document.getElementById('btn').addEventListener('click', async () => {
  const url = backend.replace(/\/$/, '') + '/hello';
  try {
    const res = await fetch(url);
    document.getElementById('out').textContent = await res.text();
  } catch (e) {
    document.getElementById('out').textContent = String(e);
  }
});
"#;
    let _ = fs::write(root.join("server.py"), SERVER_PY);
    let _ = fs::write(root.join("index.html"), index_html);
    let _ = fs::write(root.join("index.js"), index_js);
    let _ = fs::write(root.join("PROMPT.txt"), fallback_prompt);
    vec!["index.html".into(), "index.js".into(), "server.py".into(), "PROMPT.txt".into()]
}


pub async fn run() -> Result<()> {
    ensure_workspace();

    let router_host = std::env::var("ROUTER_HOST").unwrap_or_else(|_| "localhost".into());
    let router_port = std::env::var("ROUTER_PORT").unwrap_or_else(|_| "50051".into());
    let registry_host = std::env::var("REGISTRY_HOST").unwrap_or_else(|_| "localhost".into());
    let registry_port = std::env::var("REGISTRY_PORT").unwrap_or_else(|_| "50052".into());

    let router_ep = format!("http://{}:{}", router_host, router_port);
    let registry_ep = format!("http://{}:{}", registry_host, registry_port);

    let mut router = RouterClient::new(&router_ep).await?;
    let mut registry = RegistryClient::new(&registry_ep).await?;

    let agent_id = "frontend".to_string();
    let agent = AgentDescriptor::new(agent_id.clone(), "Frontend Agent".into())
        .with_description("Generates frontend client".into())
        .with_capabilities(vec!["frontend".into()]);
    let _ = registry.register(&agent).await;

    // Heartbeats, until this function returns
    let mut hb_registry = RegistryClient::new(&registry_ep).await?;
    let aid = agent_id.clone();
    let mut heartbeats = tokio::task::JoinSet::new();
    heartbeats.spawn(async move {
        loop {
            let _ = hb_registry.heartbeat(&aid, AgentState::Unspecified, None).await;
            sleep(Duration::from_secs(30)).await;
        }
    });

    info!("waiting for commands…");
    let mut claude = Claude::new(session_file());
    let mut stream = router.stream_incoming_with_seq(&agent_id).await?;
    let mut processed: std::collections::HashSet<String> = std::collections::HashSet::new();
    while let Some(item) = tokio_stream::StreamExt::next(&mut stream).await {
        let item = match item { Ok(e) => e, Err(e) => { warn!("stream error: {}", e); continue; } };
        // Before the work: an LLM call can take longer than the router waits.
        if let Err(e) = router.ack_delivered(&agent_id, item.seq).await { warn!("not acknowledged: {}", e); }
        let env = item.envelope;
        if env.content_type != CT_SCHED_CMD { continue; }
        let payload_s = String::from_utf8(env.payload.clone()).unwrap_or_default();
        let cmd: Value = serde_json::from_str(&payload_s).unwrap_or(Value::Null);
        let to = cmd.get("to").and_then(|v| v.as_str());
        if to != Some(agent_id.as_str()) { warn!("command rejected: missing or mismatched target {:?}", to); continue; }
        let stage = cmd.get("stage").and_then(|v| v.as_str()).unwrap_or("");
        let params = cmd.get("params").or_else(|| cmd.get("input")).cloned().unwrap_or(Value::Object(serde_json::Map::new()));
        let corr = env.correlation_id.clone();
        let key = format!("{}:{}:{}", corr, stage, params);
        if processed.contains(&key) { info!("duplicate command ignored {}", key); continue; }

        match stage {
            "generate" => {
                let prompt = params.get("prompt").and_then(|v| v.as_str()).unwrap_or("");
                let (files_written, report) = if llm_allowed() {
                    info!("generate: invoking claude…");
                    let result_obj = claude.run(prompt);
                    let files = write_frontend_files(&gen_root(), &result_obj, prompt);
                    let report = json!({"schema_version": 1, "stage": "generate", "status": "ok", "files": files});
                    (files, report)
                } else {
                    (vec![], json!({"schema_version": 1, "stage": "generate", "status": "error", "info": llm_disabled()}))
                };
                let env_out = EnvelopeBuilder::new(agent_id.clone(), constants::message_type::NOTIFICATION)
                    .with_payload(serde_json::to_vec(&report).unwrap())
                    .with_content_type(CT_AGENT_REPORT.to_string())
                    .with_correlation_id(corr.clone())
                    .build();
                let _ = router.send_message(&env_out).await;
                let preview = if files_written.len() > 5 { format!("{}…", files_written[..5].join(", ")) } else { files_written.join(", ") };
                info!("completed generate: status={} files={} [{}]", report["status"], files_written.len(), preview);
                processed.insert(key);
            }
            "run" => {
                let report = execute_run_stage(
                    &agent_id,
                    &params,
                    run_allowed(),
                    llm_allowed(),
                    &demo_root().join("generated_app"),
                    &gen_root(),
                    |prompt| {
                        info!("run: invoking claude to confirm command…");
                        claude.run(prompt)
                    },
                );
                let env_out = EnvelopeBuilder::new(agent_id.clone(), constants::message_type::NOTIFICATION)
                    .with_payload(serde_json::to_vec(&report).unwrap())
                    .with_content_type(CT_AGENT_REPORT.to_string())
                    .with_correlation_id(corr.clone())
                    .build();
                let _ = router.send_message(&env_out).await;
                processed.insert(key);
            }
            _ => {}
        }
    }

    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn the_frontend_always_has_a_server_to_run() {
        let own = json!({"files": [{"path": "server.py", "content": "own"}]});
        for (answer, expected) in [
            (json!({"files": [{"path": "index.html", "content": "x"}]}), SERVER_PY),
            (json!({"files": []}), SERVER_PY),
            (json!({}), SERVER_PY),
            (own, "own"),
        ] {
            let root = std::env::temp_dir().join(format!("sw4rm-front-{}", uuid::Uuid::new_v4()));
            fs::create_dir(&root).unwrap();
            let written = write_frontend_files(&root, &answer, "prompt");
            let server = fs::read_to_string(root.join("server.py"));
            fs::remove_dir_all(&root).unwrap();
            assert_eq!(server.unwrap(), expected, "{answer}");
            assert!(written.contains(&"server.py".to_string()));
        }
    }
}
