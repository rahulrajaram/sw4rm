use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};
use tokio::sync::Notify;

/// A deadline has passed only after its instant.
const TICK: Duration = Duration::from_millis(1);

/// Preemption state for cooperative agent shutdown
#[derive(Debug, Clone, Default)]
pub struct PreemptionState {
    pub requested: bool,
    pub reason: Option<String>,
    pub deadline: Option<Instant>,
}

impl PreemptionState {
    pub fn new() -> Self {
        Self::default()
    }

    pub fn request_preemption(&mut self, reason: Option<String>) {
        self.requested = true;
        self.reason = reason;
    }

    pub fn with_deadline(&mut self, deadline_ms: u64) {
        self.deadline = Some(Instant::now() + Duration::from_millis(deadline_ms));
    }

    pub fn is_requested(&self) -> bool {
        self.requested
    }

    pub fn is_deadline_exceeded(&self) -> bool {
        if let Some(deadline) = self.deadline {
            Instant::now() > deadline
        } else {
            false
        }
    }

    pub fn clear(&mut self) {
        self.requested = false;
        self.reason = None;
        self.deadline = None;
    }
}

/// Cooperative preemption manager
#[derive(Debug, Clone)]
pub struct PreemptionManager {
    state: Arc<Mutex<PreemptionState>>,
    /// Open non-preemptible sections, across every clone of this manager.
    open_guards: Arc<AtomicUsize>,
    /// Told when a request, a deadline or the end of a section changes the answer.
    changed: Arc<Notify>,
    /// How many requests and deadlines there have been.
    changes: Arc<AtomicUsize>,
}

impl PreemptionManager {
    pub fn new() -> Self {
        Self {
            state: Arc::new(Mutex::new(PreemptionState::new())),
            open_guards: Arc::new(AtomicUsize::new(0)),
            changed: Arc::new(Notify::new()),
            changes: Arc::new(AtomicUsize::new(0)),
        }
    }

    /// Check whether the agent should stop now.
    ///
    /// A request waits while a [`Self::non_preemptible`] guard is held. A passed
    /// deadline does not wait.
    pub fn is_preemption_requested(&self) -> bool {
        if let Ok(state) = self.state.lock() {
            let guarded = self.open_guards.load(Ordering::SeqCst) > 0;
            (state.is_requested() && !guarded) || state.is_deadline_exceeded()
        } else {
            false
        }
    }

    /// Wait until [`Self::is_preemption_requested`] is true.
    pub(crate) async fn requested(&self) {
        loop {
            let mut changed = std::pin::pin!(self.changed.notified());
            changed.as_mut().enable();
            if self.is_preemption_requested() {
                return;
            }
            let deadline = self.state.lock().ok().and_then(|state| state.deadline);
            match deadline {
                Some(deadline) => {
                    let _ = tokio::time::timeout_at((deadline + TICK).into(), changed).await;
                }
                None => changed.await,
            }
        }
    }

    /// Request preemption with an optional reason
    pub fn request_preemption(&self, reason: Option<String>) {
        if let Ok(mut state) = self.state.lock() {
            state.request_preemption(reason);
            self.changes.fetch_add(1, Ordering::SeqCst);
        }
        self.changed.notify_waiters();
    }

    /// Set a deadline for preemption
    pub fn set_deadline(&self, deadline_ms: u64) {
        if let Ok(mut state) = self.state.lock() {
            state.with_deadline(deadline_ms);
            self.changes.fetch_add(1, Ordering::SeqCst);
        }
        self.changed.notify_waiters();
    }

    /// Clear preemption state
    pub fn clear_preemption(&self) {
        if let Ok(mut state) = self.state.lock() {
            state.clear();
        }
    }

    /// A number that every new request or deadline changes.
    pub(crate) fn changes(&self) -> usize {
        self.changes.load(Ordering::SeqCst)
    }

    /// Clear what was requested before [`Self::changes`] returned `changes`, unless
    /// something was requested since.
    pub(crate) fn clear_up_to(&self, changes: usize) {
        if let Ok(mut state) = self.state.lock() {
            if self.changes() == changes {
                state.clear();
            }
        }
    }

    /// Get the preemption reason if available
    pub fn preemption_reason(&self) -> Option<String> {
        if let Ok(state) = self.state.lock() {
            state.reason.clone()
        } else {
            None
        }
    }

    /// Start a non-preemptible section that lasts until the guard is dropped.
    ///
    /// A request made before or during the section takes effect when the last
    /// open guard ends.
    pub fn non_preemptible(&self) -> NonPreemptibleGuard {
        NonPreemptibleGuard::new(self.clone())
    }
}

impl Default for PreemptionManager {
    fn default() -> Self {
        Self::new()
    }
}

/// RAII guard for non-preemptible code sections
#[must_use = "the section ends as soon as the guard is dropped"]
pub struct NonPreemptibleGuard {
    manager: PreemptionManager,
}

impl NonPreemptibleGuard {
    fn new(manager: PreemptionManager) -> Self {
        manager.open_guards.fetch_add(1, Ordering::SeqCst);
        Self { manager }
    }
}

impl Drop for NonPreemptibleGuard {
    fn drop(&mut self) {
        self.manager.open_guards.fetch_sub(1, Ordering::SeqCst);
        self.manager.changed.notify_waiters();
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_request_during_a_guard_takes_effect_when_it_ends() {
        let manager = PreemptionManager::new();
        let guard = manager.non_preemptible();
        manager.request_preemption(Some("maintenance".to_string()));
        assert!(!manager.is_preemption_requested());
        drop(guard);
        assert!(manager.is_preemption_requested());
        assert_eq!(manager.preemption_reason().as_deref(), Some("maintenance"));
    }

    #[test]
    fn a_request_waits_for_every_guard_in_any_order() {
        let manager = PreemptionManager::new();
        manager.request_preemption(None);
        let first = manager.non_preemptible();
        let second = manager.clone().non_preemptible();
        // Ends on another thread, before the guard opened after it.
        std::thread::spawn(move || drop(first)).join().unwrap();
        assert!(!manager.is_preemption_requested());
        drop(second);
        assert!(manager.is_preemption_requested());
    }

    #[test]
    fn a_panic_ends_the_guard() {
        let manager = PreemptionManager::new();
        let inside = manager.clone();
        let result = std::panic::catch_unwind(std::panic::AssertUnwindSafe(move || {
            let _guard = inside.non_preemptible();
            inside.request_preemption(None);
            panic!("stop");
        }));
        assert!(result.is_err());
        assert!(manager.is_preemption_requested());
    }

    #[test]
    fn a_passed_deadline_overrides_a_guard() {
        let manager = PreemptionManager::new();
        let _guard = manager.non_preemptible();
        manager.set_deadline(0);
        std::thread::sleep(Duration::from_millis(2));
        assert!(manager.is_preemption_requested());
    }
}
