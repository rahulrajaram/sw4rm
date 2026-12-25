//! The run stage shared by the reference agents.
//!
//! Any producer can send a run command, so nothing runs unless the operator
//! sets [`ALLOW_RUN_ENV`] for the agent. A command is an argv checked against
//! an allowlist, never a shell string, and an LLM failure never runs the
//! unconfirmed suggestion.

use serde_json::{json, Value};
use std::fs::{self, File};
use std::io;
use std::path::Path;
use std::process::{Command, Stdio};

/// Set to `1` in the agent's own environment to let it run commands.
pub const ALLOW_RUN_ENV: &str = "SW4RM_DEMO_ALLOW_RUN";

pub const ALLOWED_INTERPRETERS: [&str; 4] = ["python3", "python", "node", "npm"];
const MAX_ARGV_LENGTH: usize = 16;
const MAX_ARG_LENGTH: usize = 512;
const FORBIDDEN: &[char] = &[
    ';', '&', '|', '`', '$', '<', '>', '(', ')', '{', '}', '*', '"', '\'', '\n', '\r', '\\',
];

fn arg_is_safe(arg: &str) -> Result<(), String> {
    if arg.is_empty() {
        return Err("run command arguments must be non-empty strings".into());
    }
    if arg.len() > MAX_ARG_LENGTH {
        return Err(format!(
            "run command argument too long: {}…",
            arg.chars().take(32).collect::<String>()
        ));
    }
    if arg.contains(FORBIDDEN) {
        return Err(format!(
            "run command argument contains forbidden characters: {arg:?}"
        ));
    }
    // A flag can carry a path too: `--flag=value` or `-dvalue`.
    let mut chars = arg.chars();
    let short_flag = chars.next() == Some('-') && chars.next().is_some_and(|c| c != '-');
    let attached = short_flag.then(|| chars.as_str());
    for part in arg.split('=').chain(attached) {
        if part.starts_with('/') {
            return Err(format!(
                "absolute paths are not allowed in run commands: {arg:?}"
            ));
        }
        if part.split('/').any(|segment| segment == "..") {
            return Err(format!(
                "path traversal is not allowed in run commands: {arg:?}"
            ));
        }
    }
    Ok(())
}

/// npm may only run the project's own scripts: `exec` and `x` run any package.
fn npm_command_is_allowed(args: &[String]) -> bool {
    match args.first().map(String::as_str) {
        Some("start" | "test") => true,
        Some("run") => args.get(1).is_some_and(|script| !script.starts_with('-')),
        _ => false,
    }
}

/// Validate a full argv. Returns the validated argv or an explanation.
pub fn validate_run_argv(argv: &[String]) -> Result<Vec<String>, String> {
    if argv.is_empty() {
        return Err("run command must be a non-empty argv array".into());
    }
    if argv.len() > MAX_ARGV_LENGTH {
        return Err(format!("run command exceeds {MAX_ARGV_LENGTH} arguments"));
    }
    for arg in argv {
        arg_is_safe(arg)?;
    }
    let interpreter = &argv[0];
    if !ALLOWED_INTERPRETERS.contains(&interpreter.as_str()) {
        return Err(format!(
            "interpreter {interpreter:?} is not in the allowlist ({})",
            ALLOWED_INTERPRETERS.join(", ")
        ));
    }
    if interpreter == "npm" && !npm_command_is_allowed(&argv[1..]) {
        return Err(
            "npm is allowed only as \"npm start\", \"npm test\" or \"npm run <script>\"".into(),
        );
    }
    Ok(argv.to_vec())
}

/// Parse a legacy single-string command strictly. Shell compounds are
/// rejected (never re-interpreted).
pub fn parse_run_command(raw: &str) -> Result<Vec<String>, String> {
    let cmd = raw.trim();
    if cmd.is_empty() {
        return Err("run command is empty".into());
    }
    if cmd.contains(FORBIDDEN) {
        return Err(
            "run command contains forbidden characters (shell compounds are rejected)".into(),
        );
    }
    let argv: Vec<String> = cmd.split_whitespace().map(String::from).collect();
    validate_run_argv(&argv)
}

pub fn validate_run_cmd_string(raw: &str) -> Result<Vec<String>, String> {
    parse_run_command(raw)
}

/// Whether the operator lets this agent run commands.
pub fn run_allowed() -> bool {
    std::env::var(ALLOW_RUN_ENV).is_ok_and(|value| value == "1")
}

/// Decide which argv a run stage may execute, or explain why none.
///
/// `params.cmd_argv` is used as given once validated. Otherwise `confirm_cmd`
/// asks the LLM about `params.cmd` and returns its `run_cmd`, if any.
fn resolve_run_stage(
    params: &Value,
    allowed: bool,
    confirm_cmd: impl FnOnce(&str) -> Option<String>,
) -> Result<Vec<String>, Value> {
    if !allowed {
        return Err(json!({
            "error": "run_disabled",
            "detail": format!("set {ALLOW_RUN_ENV}=1 in the agent's environment to allow running commands"),
        }));
    }
    if params.get("confirm") != Some(&Value::Bool(true)) {
        return Err(json!({"error": "run_not_confirmed"}));
    }
    if let Some(argv) = params.get("cmd_argv") {
        let argv: Vec<String> = serde_json::from_value(argv.clone())
            .map_err(|_| json!({"error": "run command must be an array of strings"}))?;
        return validate_run_argv(&argv).map_err(|e| json!({"error": e}));
    }
    let suggested = params.get("cmd").and_then(Value::as_str).unwrap_or("");
    if suggested.trim().is_empty() {
        return Err(json!({"error": "no_run_command"}));
    }
    let confirmed = confirm_cmd(suggested)
        .ok_or_else(|| json!({"error": "llm_confirmation_unavailable", "cmd": suggested}))?;
    validate_run_cmd_string(&confirmed).map_err(|e| json!({"error": e, "cmd": confirmed}))
}

/// Start `argv` in `app_dir`, with its log and pidfile in `service_dir`.
fn start_service(argv: &[String], app_dir: &Path, service_dir: &Path) -> io::Result<u32> {
    let log = File::options()
        .create(true)
        .append(true)
        .open(service_dir.join("service.log"))?;
    let pidfile = service_dir.join(".service.pid");
    let _ = fs::write(&pidfile, "");
    let child = Command::new(&argv[0])
        .args(&argv[1..])
        .current_dir(app_dir)
        .stdout(Stdio::from(log.try_clone()?))
        .stderr(Stdio::from(log))
        .spawn()?;
    let _ = fs::write(&pidfile, child.id().to_string());
    Ok(child.id())
}

/// Execute the run stage of `agent` and return its report.
pub fn execute_run_stage(
    agent: &str,
    params: &Value,
    allowed: bool,
    app_dir: &Path,
    service_dir: &Path,
    run_claude: impl FnOnce(&str) -> Value,
) -> Value {
    let confirm_cmd = |suggested: &str| {
        let prompt = format!(
            "You are the {agent} run orchestrator. A suggested command was provided. \
             Return JSON ONLY as {{\"run_cmd\": string}}. Execution cwd is ./generated_app. \
             The command must be a single program with arguments (no shell compounds, no cd).\n\n\
             Suggested: {}",
            json!(suggested)
        );
        let answer = run_claude(&prompt);
        answer.get("run_cmd")?.as_str().map(String::from)
    };
    let (status, info) = match resolve_run_stage(params, allowed, confirm_cmd) {
        Err(info) => ("error", info),
        Ok(argv) => {
            let mut info = json!({"cmd": argv.join(" "), "argv": argv});
            match start_service(&argv, app_dir, service_dir) {
                Ok(pid) => {
                    info["pid"] = json!(pid);
                    ("ok", info)
                }
                Err(e) => {
                    info["error"] = json!(e.to_string());
                    ("error", info)
                }
            }
        }
    };
    json!({"schema_version": 1, "stage": "run", "status": status, "info": info})
}

#[cfg(test)]
mod tests {
    use super::*;

    fn argv(args: &[&str]) -> Vec<String> {
        args.iter().map(|arg| arg.to_string()).collect()
    }

    fn no_llm(_: &str) -> Option<String> {
        panic!("the LLM must not be asked")
    }

    fn error_of(result: Result<Vec<String>, Value>) -> String {
        result.unwrap_err()["error"].as_str().unwrap().to_string()
    }

    #[test]
    fn a_long_argument_is_rejected_at_any_character_boundary() {
        let arg = format!("{}é{}", "a".repeat(31), "b".repeat(600));
        let error = validate_run_argv(&argv(&["python3", &arg])).unwrap_err();
        assert!(error.contains("too long"), "{error}");
    }

    #[test]
    fn only_local_paths_and_known_programs_are_accepted() {
        for accepted in ["server.py", "--directory=frontend", "a..b", "x=1"] {
            validate_run_argv(&argv(&["python3", accepted])).unwrap();
        }
        for rejected in [
            "/etc/passwd",
            "..",
            "a/../b",
            "--directory=/etc",
            "--directory=..",
            "--directory=a/../../b",
            "--a=b=/etc",
        ] {
            assert!(
                validate_run_argv(&argv(&["python3", rejected])).is_err(),
                "{rejected}"
            );
        }
        for program in ["npx", "bash", "./python3"] {
            assert!(
                validate_run_argv(&argv(&[program, "x"])).is_err(),
                "{program}"
            );
        }
    }

    #[test]
    fn flags_cannot_carry_outside_paths() {
        for rejected in [
            "-d/etc",
            "-d../x",
            "-d..",
            "-da/../../x",
            "--directory=/etc",
            "--directory=../x",
        ] {
            let command = argv(&["python3", "-m", "http.server", rejected]);
            assert!(validate_run_argv(&command).is_err(), "{rejected}");
        }
        for accepted in [
            "python3 -m http.server 5173",
            "python3 -m http.server -dfrontend/dist",
            "python3 -m http.server --directory frontend/dist",
            "python3 -m http.server --directory=frontend/dist",
        ] {
            validate_run_cmd_string(accepted).unwrap();
        }
    }

    #[test]
    fn npm_only_runs_project_scripts() {
        for accepted in [
            "npm start",
            "npm test",
            "npm run dev",
            "npm run dev -- --port 5173",
        ] {
            validate_run_cmd_string(accepted).unwrap();
        }
        for rejected in [
            "npm",
            "npm exec cowsay",
            "npm x cowsay",
            "npm install",
            "npm run",
            "npm run --silent dev",
            "npm --yes exec cowsay",
            "npm --silent start",
        ] {
            assert!(validate_run_cmd_string(rejected).is_err(), "{rejected}");
        }
    }

    #[test]
    fn a_disabled_agent_neither_asks_nor_starts_anything() {
        let missing = Path::new("/nonexistent");
        for params in [
            json!({"confirm": true, "cmd": "python3 server.py"}),
            json!({"confirm": true, "cmd_argv": ["python3", "server.py"]}),
        ] {
            let report = execute_run_stage("backend", &params, false, missing, missing, |_| {
                panic!("the LLM must not be asked")
            });
            assert_eq!(report["status"], "error");
            assert_eq!(report["info"]["error"], "run_disabled");
        }
    }

    #[test]
    fn a_run_without_confirmation_or_command_is_rejected() {
        for (params, error) in [
            (json!({"cmd": "python3 a.py"}), "run_not_confirmed"),
            (
                json!({"cmd": "python3 a.py", "confirm": "true"}),
                "run_not_confirmed",
            ),
            (json!({"confirm": true}), "no_run_command"),
            (json!({"confirm": true, "cmd": "  "}), "no_run_command"),
        ] {
            assert_eq!(error_of(resolve_run_stage(&params, true, no_llm)), error);
        }
    }

    #[test]
    fn only_the_confirmed_command_is_used_and_it_is_validated() {
        let params = json!({"confirm": true, "cmd": "python3 suggested.py"});
        let resolve =
            |answer: Option<&str>| resolve_run_stage(&params, true, |_| answer.map(String::from));
        assert_eq!(
            resolve(Some("python3 b.py")).unwrap(),
            argv(&["python3", "b.py"])
        );
        assert_eq!(error_of(resolve(None)), "llm_confirmation_unavailable");
        assert!(resolve(Some("bash b.sh")).is_err());
    }

    #[test]
    fn a_started_service_gets_a_log_and_a_pidfile() {
        let dir = std::env::temp_dir().join(format!("sw4rm-run-{}", uuid::Uuid::new_v4()));
        fs::create_dir(&dir).unwrap();
        let pid = start_service(&argv(&["true"]), &dir, &dir).unwrap();
        let saved = fs::read_to_string(dir.join(".service.pid")).unwrap();
        let logged = dir.join("service.log").exists();
        fs::remove_dir_all(&dir).unwrap();
        assert_eq!(saved, pid.to_string());
        assert!(logged);
    }
}
