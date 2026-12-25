use crate::persistence::{at_path, check_format, replace_file};
use crate::{Error, Result};
use chrono::Utc;
use serde::{Deserialize, Serialize};
use std::collections::HashMap;
use std::fs;
use std::path::Path;
use std::time::{Duration, Instant};

/// Actions that can be taken on worktree bindings
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum BindingAction {
    Bind,
    Unbind,
    Switch,
}

/// Represents a binding to a specific worktree
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct WorktreeBinding {
    pub repo_id: String,
    pub worktree_id: String,
    pub bound_at: i64, // timestamp when binding was created
    pub metadata: HashMap<String, String>,
}

impl WorktreeBinding {
    pub fn new(repo_id: String, worktree_id: String) -> Self {
        Self {
            repo_id,
            worktree_id,
            bound_at: Utc::now().timestamp(),
            metadata: HashMap::new(),
        }
    }

    pub fn with_metadata(mut self, metadata: HashMap<String, String>) -> Self {
        self.metadata = metadata;
        self
    }
}

/// Trait for worktree policy hooks
pub trait WorktreePolicyHook: Send + Sync {
    /// Called before binding to a worktree. Return false to reject the binding
    fn before_bind(
        &self,
        repo_id: &str,
        worktree_id: &str,
        current_binding: Option<&WorktreeBinding>,
    ) -> bool;

    /// Called after successful binding
    fn after_bind(&self, binding: &WorktreeBinding);

    /// Called before unbinding. Return false to reject the unbind
    fn before_unbind(&self, binding: &WorktreeBinding) -> bool;

    /// Called after successful unbinding
    fn after_unbind(&self, former_binding: &WorktreeBinding);

    /// Called when binding fails
    fn on_bind_error(&self, repo_id: &str, worktree_id: &str, error: &Error);
}

/// Default worktree policy with basic validation
#[derive(Debug)]
pub struct DefaultWorktreePolicy {
    pub allow_rebinding: bool,
    pub max_binding_age_hours: i64,
}

impl DefaultWorktreePolicy {
    pub fn new() -> Self {
        Self {
            allow_rebinding: true,
            max_binding_age_hours: 24,
        }
    }

    pub fn with_rebinding(mut self, allow_rebinding: bool) -> Self {
        self.allow_rebinding = allow_rebinding;
        self
    }

    pub fn with_max_age_hours(mut self, hours: i64) -> Self {
        self.max_binding_age_hours = hours;
        self
    }
}

impl Default for DefaultWorktreePolicy {
    fn default() -> Self {
        Self::new()
    }
}

impl WorktreePolicyHook for DefaultWorktreePolicy {
    fn before_bind(
        &self,
        repo_id: &str,
        worktree_id: &str,
        current_binding: Option<&WorktreeBinding>,
    ) -> bool {
        // Reject if already bound and rebinding not allowed
        if current_binding.is_some() && !self.allow_rebinding {
            return false;
        }

        // Basic validation
        if repo_id.is_empty() || worktree_id.is_empty() {
            return false;
        }

        true
    }

    fn after_bind(&self, binding: &WorktreeBinding) {
        tracing::info!(
            "Worktree bound to {}/{}",
            binding.repo_id,
            binding.worktree_id
        );
    }

    fn before_unbind(&self, _binding: &WorktreeBinding) -> bool {
        true // Always allow unbinding
    }

    fn after_unbind(&self, former_binding: &WorktreeBinding) {
        tracing::info!(
            "Worktree unbound from {}/{}",
            former_binding.repo_id,
            former_binding.worktree_id
        );
    }

    fn on_bind_error(&self, repo_id: &str, worktree_id: &str, error: &Error) {
        tracing::error!(
            "Failed to bind to worktree {}/{}: {}",
            repo_id,
            worktree_id,
            error
        );
    }
}

/// Persistence for worktree bindings
pub trait WorktreePersistence: Send + Sync {
    fn save_binding(&mut self, binding: Option<&WorktreeBinding>) -> Result<()>;
    fn load_binding(&mut self) -> Result<Option<WorktreeBinding>>;
    fn clear(&mut self) -> Result<()>;
}

/// JSON file-based persistence for worktree bindings
#[derive(Debug)]
pub struct JsonWorktreePersistence {
    file_path: std::path::PathBuf,
}

impl JsonWorktreePersistence {
    pub fn new(file_path: impl AsRef<Path>) -> Self {
        Self {
            file_path: file_path.as_ref().to_path_buf(),
        }
    }
}

impl Default for JsonWorktreePersistence {
    fn default() -> Self {
        Self::new("sw4rm_worktree.json")
    }
}

#[derive(Serialize, Deserialize)]
struct WorktreePersistenceData {
    binding: Option<WorktreeBinding>,
    version: String,
}

impl WorktreePersistence for JsonWorktreePersistence {
    fn save_binding(&mut self, binding: Option<&WorktreeBinding>) -> Result<()> {
        let data = WorktreePersistenceData {
            binding: binding.cloned(),
            version: "1.0".to_string(),
        };

        let json_data = serde_json::to_string_pretty(&data).map_err(Error::Serialization)?;
        replace_file(&self.file_path, &json_data, false).map_err(at_path(&self.file_path))
    }

    fn load_binding(&mut self) -> Result<Option<WorktreeBinding>> {
        if !self.file_path.exists() {
            return Ok(None);
        }

        let content = fs::read_to_string(&self.file_path).map_err(at_path(&self.file_path))?;
        let data: WorktreePersistenceData = serde_json::from_str(&content).map_err(|error| {
            Error::Persistence(format!(
                "Worktree file is damaged: {}: {}",
                self.file_path.display(),
                error
            ))
        })?;
        check_format(&self.file_path, &data.version)?;

        Ok(data.binding)
    }

    fn clear(&mut self) -> Result<()> {
        if self.file_path.exists() {
            fs::remove_file(&self.file_path).map_err(Error::Io)?;
        }
        Ok(())
    }
}

/// Worktree state machine with persistent storage, policy hooks, and TTL enforcement.
///
/// Supports the full spec section 16 worktree state machine including:
/// - UNBOUND -> BOUND_HOME (via bind)
/// - BOUND_HOME -> SWITCH_PENDING (via request_switch)
/// - SWITCH_PENDING -> BOUND_NON_HOME (via approve_switch, with TTL)
/// - SWITCH_PENDING -> BOUND_HOME (via reject_switch)
/// - BOUND_NON_HOME -> BOUND_HOME (via revert_to_home or TTL expiry check)
/// - Any -> UNBOUND (via unbind)
///
/// Once the TTL of a switch has elapsed, every method treats the home worktree as the
/// current one. A restart also returns to the home worktree.
pub struct PersistentWorktreeState {
    binding: Option<WorktreeBinding>,
    persistence: Box<dyn WorktreePersistence>,
    policy: Box<dyn WorktreePolicyHook>,
    /// Current state machine state
    state: String,
    /// Home worktree binding (saved on first bind, restored on revert)
    home_binding: Option<WorktreeBinding>,
    /// Pending switch target repo_id
    pending_repo_id: Option<String>,
    /// Pending switch target worktree_id
    pending_worktree_id: Option<String>,
    /// TTL in milliseconds for BOUND_NON_HOME state
    switch_ttl_ms: Option<u64>,
    /// When BOUND_NON_HOME was entered. Changes of the system clock do not move it.
    switch_started_at: Option<Instant>,
}

impl PersistentWorktreeState {
    /// Continue with the saved home worktree.
    ///
    /// A file that cannot be read is an error and is left as it is.
    pub fn new(
        persistence: Option<Box<dyn WorktreePersistence>>,
        policy: Option<Box<dyn WorktreePolicyHook>>,
    ) -> Result<Self> {
        let mut persistence =
            persistence.unwrap_or_else(|| Box::new(JsonWorktreePersistence::default()));
        let policy = policy.unwrap_or_else(|| Box::new(DefaultWorktreePolicy::default()));

        // Load existing binding on initialization
        let binding = persistence.load_binding()?;

        let state = if binding.is_some() {
            "BOUND_HOME".to_string()
        } else {
            "UNBOUND".to_string()
        };

        if let Some(ref binding) = binding {
            tracing::info!(
                "Restored worktree binding to {}/{}",
                binding.repo_id,
                binding.worktree_id
            );
        }

        Ok(Self {
            home_binding: binding.clone(),
            binding,
            persistence,
            policy,
            state,
            pending_repo_id: None,
            pending_worktree_id: None,
            switch_ttl_ms: None,
            switch_started_at: None,
        })
    }

    /// Save the home worktree: a temporary switch must not become the home after a restart.
    fn save_to_persistence(&mut self) -> Result<()> {
        self.persistence
            .save_binding(self.home_binding.as_ref())
            .map_err(|e| {
                tracing::error!("Failed to save worktree binding to persistence: {}", e);
                e
            })
    }

    /// Bind to a worktree with policy validation (UNBOUND -> BOUND_HOME).
    pub fn bind(
        &mut self,
        repo_id: String,
        worktree_id: String,
        metadata: Option<HashMap<String, String>>,
    ) -> Result<bool> {
        self.check_ttl_expiry();
        if matches!(self.state.as_str(), "SWITCH_PENDING" | "BOUND_NON_HOME") {
            return Err(Error::WorktreeError(format!(
                "bind is not allowed in state {}",
                self.state
            )));
        }

        // Call before_bind hook
        if !self
            .policy
            .before_bind(&repo_id, &worktree_id, self.binding.as_ref())
        {
            return Ok(false);
        }

        // Create new binding
        let new_binding = WorktreeBinding::new(repo_id.clone(), worktree_id.clone())
            .with_metadata(metadata.unwrap_or_default());

        // Update state
        self.binding = Some(new_binding.clone());
        self.home_binding = Some(new_binding.clone());
        self.state = "BOUND_HOME".to_string();

        match self.save_to_persistence() {
            Ok(()) => {
                // Call after_bind hook
                self.policy.after_bind(&new_binding);
                Ok(true)
            }
            Err(e) => {
                self.state = "BIND_FAILED".to_string();
                self.policy.on_bind_error(&repo_id, &worktree_id, &e);
                Err(e)
            }
        }
    }

    /// Unbind from current worktree with policy validation (Any -> UNBOUND).
    pub fn unbind(&mut self) -> Result<bool> {
        self.check_ttl_expiry();
        let binding = match &self.binding {
            Some(binding) => binding.clone(),
            None => return Ok(true), // Already unbound
        };

        // Call before_unbind hook
        if !self.policy.before_unbind(&binding) {
            return Ok(false);
        }

        // Update state
        self.binding = None;
        self.home_binding = None;
        self.state = "UNBOUND".to_string();
        self.switch_ttl_ms = None;
        self.switch_started_at = None;
        self.pending_repo_id = None;
        self.pending_worktree_id = None;
        self.save_to_persistence()?;

        // Call after_unbind hook
        self.policy.after_unbind(&binding);

        Ok(true)
    }

    /// Switch to a different worktree (unbind then bind).
    pub fn switch(
        &mut self,
        repo_id: String,
        worktree_id: String,
        metadata: Option<HashMap<String, String>>,
    ) -> Result<bool> {
        // Unbind first if bound
        if self.binding.is_some() && !self.unbind()? {
            return Ok(false);
        }

        // Then bind to new worktree
        self.bind(repo_id, worktree_id, metadata)
    }

    /// Request switch to a non-home worktree (BOUND_HOME -> SWITCH_PENDING).
    ///
    /// Requires approval via `approve_switch()` or rejection via `reject_switch()`
    /// before taking effect.
    pub fn request_switch(&mut self, target_repo_id: String, target_worktree_id: String) -> bool {
        self.check_ttl_expiry();
        if self.state != "BOUND_HOME" {
            return false;
        }
        self.pending_repo_id = Some(target_repo_id);
        self.pending_worktree_id = Some(target_worktree_id);
        self.state = "SWITCH_PENDING".to_string();
        true
    }

    /// Approve a pending switch (SWITCH_PENDING -> BOUND_NON_HOME).
    ///
    /// The binding returns to the home worktree when the TTL elapses.
    ///
    /// # Arguments
    ///
    /// * `ttl_ms` - Time-to-live in milliseconds before auto-reverting to BOUND_HOME.
    ///   Defaults to 300000 (5 minutes) if 0 is passed.
    pub fn approve_switch(&mut self, ttl_ms: u64) -> bool {
        if self.state != "SWITCH_PENDING" {
            return false;
        }

        let repo_id = match self.pending_repo_id.take() {
            Some(r) => r,
            None => return false,
        };
        let worktree_id = match self.pending_worktree_id.take() {
            Some(w) => w,
            None => return false,
        };

        let new_binding = WorktreeBinding::new(repo_id, worktree_id);
        self.binding = Some(new_binding);
        self.state = "BOUND_NON_HOME".to_string();
        self.switch_ttl_ms = Some(if ttl_ms == 0 { 300_000 } else { ttl_ms });
        self.switch_started_at = Some(Instant::now());

        let _ = self.save_to_persistence();
        true
    }

    /// Reject a pending switch (SWITCH_PENDING -> BOUND_HOME).
    pub fn reject_switch(&mut self) -> bool {
        if self.state != "SWITCH_PENDING" {
            return false;
        }

        self.pending_repo_id = None;
        self.pending_worktree_id = None;

        // Restore home binding
        if let Some(ref home) = self.home_binding {
            self.binding = Some(home.clone());
        }
        self.state = "BOUND_HOME".to_string();
        let _ = self.save_to_persistence();
        true
    }

    /// Check if the BOUND_NON_HOME TTL has expired and auto-revert if so.
    ///
    /// Calling this is optional: the other methods already treat the switch as over.
    ///
    /// Returns `true` if the state was reverted due to TTL expiry.
    pub fn check_ttl_expiry(&mut self) -> bool {
        let expired = self.expired();
        if expired {
            self.revert_to_home();
        }
        expired
    }

    fn expired(&self) -> bool {
        match (self.switch_ttl_ms, self.switch_started_at) {
            (Some(ttl_ms), Some(started_at)) => {
                started_at.elapsed() >= Duration::from_millis(ttl_ms)
            }
            _ => false,
        }
    }

    /// Revert from non-home to home worktree (BOUND_NON_HOME -> BOUND_HOME).
    ///
    /// Called on TTL expiry or explicit revoke.
    pub fn revert_to_home(&mut self) {
        if self.state != "BOUND_NON_HOME" {
            return;
        }

        if let Some(ref home) = self.home_binding {
            self.binding = Some(home.clone());
        }
        self.state = "BOUND_HOME".to_string();
        self.switch_ttl_ms = None;
        self.switch_started_at = None;
        let _ = self.save_to_persistence();
    }

    /// Get the current state machine state.
    pub fn worktree_state(&self) -> &str {
        if self.expired() {
            return "BOUND_HOME";
        }
        &self.state
    }

    /// Get current binding.
    pub fn current(&self) -> Option<&WorktreeBinding> {
        if self.expired() {
            return self.home_binding.as_ref();
        }
        self.binding.as_ref()
    }

    /// Check if currently bound to a worktree.
    pub fn is_bound(&self) -> bool {
        self.binding.is_some()
    }

    /// Get detailed status information.
    pub fn status(&self) -> serde_json::Value {
        match self.current() {
            Some(binding) => {
                let mut val = serde_json::json!({
                    "bound": true,
                    "state": self.worktree_state(),
                    "repo_id": binding.repo_id,
                    "worktree_id": binding.worktree_id,
                    "bound_at": binding.bound_at,
                    "metadata": binding.metadata
                });
                if let Some(ref home) = self.home_binding {
                    val["home_repo_id"] = serde_json::json!(home.repo_id);
                    val["home_worktree_id"] = serde_json::json!(home.worktree_id);
                }
                if let Some(ttl) = self.switch_ttl_ms.filter(|_| !self.expired()) {
                    val["switch_ttl_ms"] = serde_json::json!(ttl);
                }
                val
            }
            None => serde_json::json!({
                "bound": false,
                "state": self.state
            }),
        }
    }

    /// Clear binding and persistent storage.
    pub fn clear(&mut self) -> Result<()> {
        self.binding = None;
        self.home_binding = None;
        self.state = "UNBOUND".to_string();
        self.switch_ttl_ms = None;
        self.switch_started_at = None;
        self.pending_repo_id = None;
        self.pending_worktree_id = None;
        self.persistence.clear()
    }
}

/// Legacy in-memory worktree state for backwards compatibility
#[derive(Debug, Default)]
pub struct WorktreeState {
    binding: Option<(String, String)>, // (repo_id, worktree_id)
}

impl WorktreeState {
    pub fn new() -> Self {
        Self::default()
    }

    pub fn bind(&mut self, repo_id: String, worktree_id: String) {
        self.binding = Some((repo_id, worktree_id));
    }

    pub fn unbind(&mut self) {
        self.binding = None;
    }

    pub fn current(&self) -> Option<(String, String)> {
        self.binding.clone()
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use tempfile::NamedTempFile;

    #[test]
    fn test_worktree_binding() {
        let binding = WorktreeBinding::new("repo1".to_string(), "tree1".to_string())
            .with_metadata(HashMap::from([("key1".to_string(), "value1".to_string())]));

        assert_eq!(binding.repo_id, "repo1");
        assert_eq!(binding.worktree_id, "tree1");
        assert_eq!(binding.metadata.get("key1"), Some(&"value1".to_string()));
    }

    #[test]
    fn test_json_persistence() {
        let temp_file = NamedTempFile::new().unwrap();
        let mut persistence = JsonWorktreePersistence::new(temp_file.path());

        let binding = WorktreeBinding::new("repo1".to_string(), "tree1".to_string());

        // Save
        persistence.save_binding(Some(&binding)).unwrap();

        // Load
        let loaded = persistence.load_binding().unwrap().unwrap();
        assert_eq!(loaded.repo_id, "repo1");
        assert_eq!(loaded.worktree_id, "tree1");

        // Clear
        persistence.clear().unwrap();
        let after_clear = persistence.load_binding().unwrap();
        assert!(after_clear.is_none());
    }

    #[test]
    fn test_default_policy() {
        let policy = DefaultWorktreePolicy::new();

        // Should allow initial binding
        assert!(policy.before_bind("repo1", "tree1", None));

        // Should reject empty repo/tree
        assert!(!policy.before_bind("", "tree1", None));
        assert!(!policy.before_bind("repo1", "", None));

        let binding = WorktreeBinding::new("repo1".to_string(), "tree1".to_string());

        // Should allow rebinding by default
        assert!(policy.before_bind("repo2", "tree2", Some(&binding)));

        // Should always allow unbinding
        assert!(policy.before_unbind(&binding));
    }

    fn open(path: &Path) -> Result<PersistentWorktreeState> {
        PersistentWorktreeState::new(Some(Box::new(JsonWorktreePersistence::new(path))), None)
    }

    fn place(state: &PersistentWorktreeState) -> (&str, Option<&str>) {
        let tree = state.current().map(|b| b.worktree_id.as_str());
        (state.worktree_state(), tree)
    }

    #[test]
    fn a_damaged_file_is_refused_and_left_alone() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("worktree.json");
        let newer = r#"{"binding":null,"version":"2.0"}"#.as_bytes();
        for damaged in [&b""[..], b"{\"binding\": {\"rep", b"\xff\x00", newer] {
            fs::write(&path, damaged).unwrap();
            let error = open(&path).err().unwrap().to_string();
            assert!(error.contains("worktree.json"), "{error}");
            assert_eq!(fs::read(&path).unwrap(), damaged);
        }
    }

    #[test]
    fn a_switch_ends_by_itself_and_never_becomes_the_home() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("worktree.json");
        let mut state = open(&path).unwrap();
        state.bind("r".into(), "home".into(), None).unwrap();
        assert!(state.request_switch("r".into(), "other".into()));
        assert!(state.bind("r".into(), "x".into(), None).is_err());
        assert!(state.approve_switch(600_000));
        assert_eq!(place(&state), ("BOUND_NON_HOME", Some("other")));
        assert!(state.bind("r".into(), "x".into(), None).is_err());
        assert_eq!(place(&open(&path).unwrap()), ("BOUND_HOME", Some("home")));

        state.switch_ttl_ms = Some(0);
        assert_eq!(place(&state), ("BOUND_HOME", Some("home")));
        assert_eq!(state.status()["worktree_id"], "home");
        assert!(state.check_ttl_expiry() && !state.check_ttl_expiry());
    }

    /// Lets go of the home worktree only.
    struct OnlyHome;

    impl WorktreePolicyHook for OnlyHome {
        fn before_bind(&self, _: &str, _: &str, _: Option<&WorktreeBinding>) -> bool {
            true
        }
        fn after_bind(&self, _: &WorktreeBinding) {}
        fn before_unbind(&self, binding: &WorktreeBinding) -> bool {
            binding.worktree_id == "home"
        }
        fn after_unbind(&self, _: &WorktreeBinding) {}
        fn on_bind_error(&self, _: &str, _: &str, _: &Error) {}
    }

    #[test]
    fn unbinding_after_a_switch_has_ended_lets_go_of_the_home() {
        let dir = tempfile::tempdir().unwrap();
        let file = JsonWorktreePersistence::new(dir.path().join("worktree.json"));
        let policy = Box::new(OnlyHome);
        let mut state = PersistentWorktreeState::new(Some(Box::new(file)), Some(policy)).unwrap();
        state.bind("r".into(), "home".into(), None).unwrap();
        assert!(state.request_switch("r".into(), "other".into()));
        assert!(state.approve_switch(600_000));
        assert!(!state.unbind().unwrap());
        state.switch_ttl_ms = Some(0);
        assert!(state.unbind().unwrap());
    }
}
