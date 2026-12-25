//! Runs the local `claude` CLI for the reference agents.

use serde_json::Value;
use std::fs;
use std::io::{BufRead, BufReader};
use std::path::PathBuf;
use std::process::{Command, Stdio};
use tracing::{info, warn};

/// Set to `1` in an agent's own environment to let messages start LLM calls.
pub const ALLOW_LLM_ENV: &str = "SW4RM_DEMO_ALLOW_LLM";

/// Whether the operator lets messages start LLM calls. Any producer can send a command,
/// and each call may cost money and writes files.
pub fn llm_allowed() -> bool {
    std::env::var(ALLOW_LLM_ENV).is_ok_and(|value| value == "1")
}

/// Why nothing happened when [`llm_allowed`] is false.
pub fn llm_disabled() -> Value {
    serde_json::json!({
        "error": "llm_disabled",
        "detail": format!("set {ALLOW_LLM_ENV}=1 to let messages start LLM calls"),
    })
}

fn extract_first_json_object(s: &str) -> Option<Value> {
    if let Ok(v) = serde_json::from_str::<Value>(s) {
        if v.is_object() {
            return Some(v);
        }
    }
    if s.starts_with("```") {
        let mut lines: Vec<&str> = s.lines().collect();
        if !lines.is_empty() {
            lines.remove(0);
        }
        if let Some(last) = lines.last().cloned() {
            if last.trim().starts_with("```") {
                lines.pop();
            }
        }
        let inner = lines.join("\n");
        if let Ok(v) = serde_json::from_str::<Value>(&inner) {
            if v.is_object() {
                return Some(v);
            }
        }
    }
    if let Some(start) = s.find('{') {
        let mut depth = 0;
        for (i, ch) in s[start..].char_indices() {
            let idx = start + i;
            match ch {
                '{' => depth += 1,
                '}' => {
                    depth -= 1;
                    if depth == 0 {
                        if let Ok(v) = serde_json::from_str::<Value>(&s[start..=idx]) {
                            return Some(v);
                        }
                        break;
                    }
                }
                _ => {}
            }
        }
    }
    None
}

/// The local `claude` CLI, continuing one conversation across calls.
pub struct Claude {
    program: String,
    session_file: PathBuf,
    /// The conversation to continue, or `None` to start a new one.
    resume: Option<String>,
}

impl Claude {
    /// Use `$CLAUDE_CLI`, or `claude` from the PATH. The last session ID is
    /// also written to `session_file`.
    pub fn new(session_file: PathBuf) -> Self {
        Self {
            program: std::env::var("CLAUDE_CLI").unwrap_or_else(|_| "claude".to_string()),
            session_file,
            resume: None,
        }
    }

    /// Ask one question. Returns the JSON object in the answer, or an empty one.
    pub fn run(&mut self, prompt: &str) -> Value {
        info!(
            "claude prompt (first 400)\n{}",
            &prompt.chars().take(400).collect::<String>()
        );
        let mut args = vec!["-p", prompt, "--output-format", "stream-json", "--verbose"];
        // `--session-id` would name a new conversation; `--resume` continues one.
        // Taken, so that a conversation that fails is not continued.
        let resume = self.resume.take();
        if let Some(session) = &resume {
            args.extend(["--resume", session]);
        }
        let mut child = match Command::new(&self.program)
            .args(&args)
            .stdout(Stdio::piped())
            .stderr(Stdio::null())
            .spawn()
        {
            Ok(c) => c,
            Err(_) => {
                warn!("claude CLI not found on PATH.");
                return Value::Object(serde_json::Map::new());
            }
        };
        let stdout = child.stdout.take().unwrap();
        let reader = BufReader::new(stdout);
        let mut text_buf = String::new();
        let mut result_obj: Option<Value> = None;
        let mut seen_session: Option<String> = None;
        let mut last_result_text = String::new();
        let mut failed = false;
        for line in reader.lines().flatten() {
            let l = line.trim().to_string();
            if l.is_empty() {
                continue;
            }
            if let Ok(obj) = serde_json::from_str::<Value>(&l) {
                let typ = obj.get("type").and_then(|v| v.as_str()).unwrap_or("");
                if typ == "content_block_delta" {
                    if obj
                        .get("delta")
                        .and_then(|d| d.get("type"))
                        .and_then(|v| v.as_str())
                        == Some("text_delta")
                    {
                        if let Some(txt) = obj
                            .get("delta")
                            .and_then(|d| d.get("text"))
                            .and_then(|v| v.as_str())
                        {
                            text_buf.push_str(txt);
                        }
                    }
                } else if typ == "content_block_start" {
                    if obj
                        .get("content_block")
                        .and_then(|cb| cb.get("type"))
                        .and_then(|v| v.as_str())
                        == Some("text")
                    {
                        if let Some(initial) = obj
                            .get("content_block")
                            .and_then(|cb| cb.get("text"))
                            .and_then(|v| v.as_str())
                        {
                            if !initial.is_empty() {
                                text_buf.push_str(initial);
                            }
                        }
                    }
                } else if typ == "message_delta" {
                    if let Some(pj) = obj
                        .get("delta")
                        .and_then(|d| d.get("partial_json"))
                        .and_then(|v| v.as_str())
                    {
                        text_buf.push_str(pj);
                    }
                }
                if typ == "result" {
                    failed = obj
                        .get("is_error")
                        .and_then(Value::as_bool)
                        .unwrap_or(false);
                    if let Some(sid) = obj.get("session_id").and_then(|v| v.as_str()) {
                        let _ = fs::write(&self.session_file, sid);
                        seen_session = Some(sid.to_string());
                    }
                    if let Some(res) = obj.get("result") {
                        if let Some(s) = res.as_str() {
                            let mut t = s.trim().to_string();
                            if t.starts_with("```") {
                                let mut lines: Vec<&str> = t.lines().collect();
                                if !lines.is_empty() {
                                    lines.remove(0);
                                }
                                if let Some(last) = lines.last().cloned() {
                                    if last.trim().ends_with("```") {
                                        lines.pop();
                                    }
                                }
                                t = lines.join("\n");
                            }
                            last_result_text = t.clone();
                            if let Some(parsed) = extract_first_json_object(&t) {
                                result_obj = Some(parsed);
                            }
                        } else if res.is_object() {
                            result_obj = Some(res.clone());
                            last_result_text = res.to_string();
                        }
                    }
                }
            }
        }
        let finished = child.wait().is_ok_and(|status| status.success());
        let full_text = text_buf.trim().to_string();
        if result_obj.is_none() && !full_text.is_empty() {
            result_obj = extract_first_json_object(&full_text);
        }
        if (last_result_text.contains("Invalid API key")) || (full_text.contains("Invalid API key"))
        {
            warn!("Claude CLI reports Invalid API key. Run `claude login`.");
        }
        info!(
            "claude session={}, result_excerpt (first 400):\n{}",
            seen_session.clone().unwrap_or_else(|| "-".into()),
            last_result_text.chars().take(400).collect::<String>()
        );
        if finished && !failed {
            self.resume = seen_session;
        }
        result_obj.unwrap_or_else(|| Value::Object(serde_json::Map::new()))
    }
}

#[cfg(all(test, unix))]
mod tests {
    use super::*;
    use std::os::unix::fs::PermissionsExt;

    /// A fake CLI that logs its arguments and names a new session per call.
    /// Its third call reports an error and its fifth one crashes.
    const FAKE_CLI: &str = r#"#!/bin/sh
cd "$(dirname "$0")"
echo "$*" >> calls
n=$(wc -l < calls | tr -d ' ')
error=false
[ "$n" = 3 ] && error=true
echo '{"type":"result","is_error":'$error',"session_id":"s'$n'","result":"{\"call\":'$n'}"}'
[ "$n" != 5 ]
"#;

    #[test]
    fn only_a_successful_conversation_is_resumed() {
        let dir = std::env::temp_dir().join(format!("sw4rm-claude-{}", uuid::Uuid::new_v4()));
        fs::create_dir(&dir).unwrap();
        let program = dir.join("fake-claude");
        fs::write(&program, FAKE_CLI).unwrap();
        fs::set_permissions(&program, fs::Permissions::from_mode(0o755)).unwrap();
        let mut claude = Claude {
            program: program.display().to_string(),
            session_file: dir.join("session"),
            resume: None,
        };
        let answers: Vec<_> = (0..6).map(|_| claude.run("hi")["call"].clone()).collect();
        let calls = fs::read_to_string(dir.join("calls")).unwrap();
        let session = fs::read_to_string(dir.join("session")).unwrap();
        fs::remove_dir_all(&dir).unwrap();

        assert_eq!(answers, [1, 2, 3, 4, 5, 6]);
        assert_eq!(session, "s6");
        let base = "-p hi --output-format stream-json --verbose";
        let expected = ["", " --resume s1", " --resume s2", "", " --resume s4", ""];
        let expected: Vec<_> = expected.iter().map(|end| format!("{base}{end}")).collect();
        assert_eq!(calls.lines().collect::<Vec<_>>(), expected);
    }
}
