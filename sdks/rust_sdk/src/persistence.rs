use crate::activity_journal::ActivityJournal;
use crate::{Error, Result};
use chrono::Utc;
use serde::{Deserialize, Serialize};
use std::collections::HashMap;
use std::fs::{self, OpenOptions};
use std::io::{ErrorKind, Write};
use std::path::{Path, PathBuf};

/// Name the file in an I/O error. The operating system does not.
pub(crate) fn at_path(path: &Path) -> impl Fn(std::io::Error) -> Error + '_ {
    move |error| {
        Error::Io(std::io::Error::new(
            error.kind(),
            format!("{}: {}", path.display(), error),
        ))
    }
}

/// `path` with `suffix` added to its whole name.
pub(crate) fn beside(path: &Path, suffix: &str) -> PathBuf {
    let mut name = path.as_os_str().to_owned();
    name.push(suffix);
    name.into()
}

/// Refuse a file whose format is newer than `1.x`: saving it again would drop
/// whatever this version does not know.
pub(crate) fn check_format(path: &Path, version: &str) -> Result<()> {
    if version.split('.').next() == Some("1") {
        return Ok(());
    }
    Err(Error::Persistence(format!(
        "{} has format {version}, but this SDK reads 1.x; use a newer SDK",
        path.display()
    )))
}

/// Replace `path` so that a crash leaves either the old or the new contents.
///
/// Everything is on disk before this returns, and a failure leaves no temporary
/// file behind. On Unix only the owner can read a new file, because it can hold
/// message payloads. An existing file keeps its permissions unless it is
/// `private`: then only its owner can read it afterwards.
pub(crate) fn replace_file(path: &Path, contents: &str, private: bool) -> std::io::Result<()> {
    replace_file_via(path, contents, private, || {
        format!(".sw4rm-{}.tmp", uuid::Uuid::new_v4())
    })
}

/// [`replace_file`] through the first name from `temp_name` that is unused.
fn replace_file_via(
    path: &Path,
    contents: &str,
    private: bool,
    mut temp_name: impl FnMut() -> String,
) -> std::io::Result<()> {
    let kept = match fs::metadata(path) {
        Ok(metadata) if !private => Some(metadata.permissions()),
        _ => None,
    };
    // Never open an existing file or follow a link: someone else may own it.
    let mut options = OpenOptions::new();
    options.create_new(true).write(true);
    #[cfg(unix)]
    std::os::unix::fs::OpenOptionsExt::mode(&mut options, 0o600);
    let (temp_path, mut file) = loop {
        let temp_path = path.with_file_name(temp_name());
        match options.open(&temp_path) {
            Ok(file) => break (temp_path, file),
            Err(error) if error.kind() == ErrorKind::AlreadyExists => continue,
            Err(error) => return Err(error),
        }
    };

    let result = (|| {
        if let Some(permissions) = kept {
            file.set_permissions(permissions)?;
        }
        file.write_all(contents.as_bytes())?;
        file.sync_all()?;
        drop(file);
        fs::rename(&temp_path, path)?;
        sync_directory_of(path)
    })();
    if result.is_err() {
        let _ = fs::remove_file(&temp_path);
    }
    result
}

/// The abstract socket that a process holds while it uses `file`.
///
/// Every SDK takes this name on Linux, because Node has no file locks, so it must
/// be the one in `fileLock.ts`: `..` is removed from the text of the path, and
/// links are followed for the directory only.
#[cfg(target_os = "linux")]
fn shared_lock_name(file: &Path) -> std::io::Result<String> {
    use sha2::{Digest, Sha256};
    use std::os::{linux::fs::MetadataExt, unix::ffi::OsStrExt};
    let mut full = PathBuf::new();
    for part in std::path::absolute(file)?.components() {
        match part {
            std::path::Component::ParentDir => {
                full.pop();
            }
            part => full.push(part),
        }
    }
    let (Some(directory), Some(name)) = (full.parent(), full.file_name()) else {
        return Err(ErrorKind::InvalidInput.into());
    };
    let directory = fs::metadata(directory)?;
    let mut hash = Sha256::new();
    hash.update(format!("{}:{}:", directory.st_dev(), directory.st_ino()));
    hash.update(name.as_bytes());
    Ok(format!("sw4rm-{}", hex::encode(hash.finalize())))
}

#[cfg(target_os = "linux")]
fn take_shared_lock(file: &Path) -> std::io::Result<std::os::unix::net::UnixListener> {
    use std::os::{linux::net::SocketAddrExt, unix::net};
    let name = shared_lock_name(file)?;
    net::UnixListener::bind_addr(&net::SocketAddr::from_abstract_name(name)?)
}

/// Make a rename to `path` survive a power loss.
#[cfg(unix)]
pub(crate) fn sync_directory_of(path: &Path) -> std::io::Result<()> {
    // A bare file name has an empty parent, meaning the working directory.
    let directory = path
        .parent()
        .filter(|parent| !parent.as_os_str().is_empty())
        .unwrap_or_else(|| Path::new("."));
    fs::File::open(directory)?.sync_all()
}

/// Other systems cannot open a directory to sync it.
#[cfg(not(unix))]
pub(crate) fn sync_directory_of(_path: &Path) -> std::io::Result<()> {
    Ok(())
}

/// Trait for persistence backends
pub trait PersistenceBackend: Send + Sync {
    fn save_records(
        &mut self,
        records: HashMap<String, PersistentActivityRecord>,
        order: Vec<String>,
    ) -> Result<()>;

    /// Store only what changed since the last save.
    ///
    /// `removed` applies first. A changed record keeps its place in the order
    /// unless it was also removed; a new one goes last. The default returns
    /// `Ok(false)`, which makes the buffer call [`Self::save_records`] with
    /// everything instead.
    fn save_changes(
        &mut self,
        _changed: &[&PersistentActivityRecord],
        _removed: &[String],
    ) -> Result<bool> {
        Ok(false)
    }

    fn load_records(&mut self) -> Result<(HashMap<String, PersistentActivityRecord>, Vec<String>)>;
    fn clear(&mut self) -> Result<()>;

    /// Claim the storage for this buffer alone, until the backend is dropped.
    ///
    /// The buffer calls this before it loads. The default does nothing, for
    /// storage that allows several writers.
    #[doc(hidden)]
    fn lock(&mut self) -> Result<()> {
        Ok(())
    }
}

/// JSON file-based persistence backend
///
/// The file holds a full snapshot. Later changes are added to
/// `<file>.journal`, so saving an ACK writes one record rather than all of
/// them. Once that log is as large as the snapshot, the next save writes a new
/// snapshot. Move or copy the two files together.
///
/// A buffer locks `<file>.lock` while it is open, so that a second buffer, in
/// this process or another, gets an error instead of overwriting records. On
/// Linux this also keeps out the other SDKs.
#[derive(Debug)]
pub struct JsonFilePersistence {
    file_path: std::path::PathBuf,
    journal: ActivityJournal,
    /// Unlocked when it is closed.
    lock: Option<fs::File>,
    /// Keeps out the other SDKs, which lock in other ways.
    #[cfg(target_os = "linux")]
    shared_lock: Option<std::os::unix::net::UnixListener>,
}

impl JsonFilePersistence {
    pub fn new(file_path: impl AsRef<Path>) -> Self {
        Self {
            file_path: file_path.as_ref().to_path_buf(),
            journal: ActivityJournal::beside(file_path.as_ref()),
            lock: None,
            #[cfg(target_os = "linux")]
            shared_lock: None,
        }
    }
}

impl Default for JsonFilePersistence {
    fn default() -> Self {
        Self::new("sw4rm_activity.json")
    }
}

#[derive(Debug, Serialize, Deserialize)]
struct PersistedData {
    records: HashMap<String, PersistentActivityRecord>,
    order: Vec<String>,
    version: String,
    /// Names this full save; the log that extends it repeats the name.
    #[serde(default)]
    generation: Option<String>,
    /// The generation of the log that was on disk before this save.
    #[serde(default)]
    follows: Option<String>,
}

impl PersistenceBackend for JsonFilePersistence {
    fn save_records(
        &mut self,
        records: HashMap<String, PersistentActivityRecord>,
        order: Vec<String>,
    ) -> Result<()> {
        let generation = uuid::Uuid::new_v4().to_string();
        let data = PersistedData {
            records,
            order,
            version: "1.0".to_string(),
            generation: Some(generation.clone()),
            follows: self
                .journal
                .generation_on_disk()
                .map_err(at_path(self.journal.path()))?,
        };

        // Payloads are arrays of numbers, so indenting would write a line per byte.
        let json_data = serde_json::to_string(&data).map_err(Error::Serialization)?;
        self.journal.stop();
        replace_file(&self.file_path, &json_data, false).map_err(at_path(&self.file_path))?;
        self.journal.clear().map_err(at_path(self.journal.path()))?;
        self.journal.start(generation, json_data.len());
        Ok(())
    }

    fn save_changes(
        &mut self,
        changed: &[&PersistentActivityRecord],
        removed: &[String],
    ) -> Result<bool> {
        if !self.file_path.exists() {
            return Ok(false);
        }
        self.journal
            .append(changed, removed)
            .map_err(|error| at_path(self.journal.path())(error))
    }

    fn load_records(&mut self) -> Result<(HashMap<String, PersistentActivityRecord>, Vec<String>)> {
        // Until a load succeeds, changes have no snapshot they can extend.
        self.journal.stop();
        let content = match fs::read_to_string(&self.file_path) {
            Ok(content) => content,
            Err(error) if error.kind() == ErrorKind::NotFound => {
                if self.journal.path().exists() {
                    return Err(Error::Persistence(format!(
                        "{} is missing, but its log {} still holds records; restore the file, \
                         or delete the log to start empty",
                        self.file_path.display(),
                        self.journal.path().display()
                    )));
                }
                return Ok((HashMap::new(), Vec::new()));
            }
            Err(error) => return Err(at_path(&self.file_path)(error)),
        };

        if content.trim().is_empty() {
            return Err(Error::Persistence(format!(
                "Activity buffer persistence file is empty: {}",
                self.file_path.display()
            )));
        }

        let mut data: PersistedData = serde_json::from_str(&content).map_err(|error| {
            Error::Persistence(format!(
                "Activity buffer persistence file is corrupted: {}: {}",
                self.file_path.display(),
                error
            ))
        })?;

        check_format(&self.file_path, &data.version)?;

        let entries = self
            .journal
            .replay(data.generation.take(), data.follows.take(), content.len())
            .map_err(|error| {
                Error::Persistence(format!(
                    "Activity buffer log cannot be used: {}.journal: {}",
                    self.file_path.display(),
                    error
                ))
            })?;
        for entry in entries {
            if !entry.remove.is_empty() {
                data.order.retain(|id| !entry.remove.contains(id));
                for id in &entry.remove {
                    data.records.remove(id);
                }
            }
            for record in entry.put {
                let id = record.message_id.clone();
                if data.records.insert(id.clone(), record).is_none() {
                    data.order.push(id);
                }
            }
        }

        // Validate data consistency
        let valid_order: Vec<String> = data
            .order
            .into_iter()
            .filter(|id| data.records.contains_key(id))
            .collect();

        Ok((data.records, valid_order))
    }

    fn clear(&mut self) -> Result<()> {
        if self.file_path.exists() {
            fs::remove_file(&self.file_path).map_err(at_path(&self.file_path))?;
        }
        self.journal.clear().map_err(at_path(self.journal.path()))
    }

    fn lock(&mut self) -> Result<()> {
        if self.lock.is_some() {
            return Ok(());
        }
        let in_use = || {
            Error::Persistence(format!(
                "{} is already open in this or another process; give each agent its own \
                 activity file, for example with AgentRuntime::with_activity_file",
                self.file_path.display()
            ))
        };
        let path = beside(&self.file_path, ".lock");
        let mut options = OpenOptions::new();
        options.create(true).truncate(false).write(true);
        #[cfg(unix)]
        std::os::unix::fs::OpenOptionsExt::mode(&mut options, 0o600);
        let file = options.open(&path).map_err(at_path(&path))?;
        match file.try_lock() {
            Ok(()) => {}
            Err(fs::TryLockError::WouldBlock) => return Err(in_use()),
            Err(fs::TryLockError::Error(error)) if error.kind() == ErrorKind::Unsupported => {
                tracing::warn!(
                    "{} cannot be locked on this file system; make sure that only one process \
                     uses it",
                    self.file_path.display()
                );
            }
            Err(fs::TryLockError::Error(error)) => return Err(at_path(&path)(error)),
        }
        #[cfg(target_os = "linux")]
        match take_shared_lock(&self.file_path) {
            Ok(listener) => self.shared_lock = Some(listener),
            Err(error) if error.kind() == ErrorKind::AddrInUse => return Err(in_use()),
            Err(error) => tracing::warn!(
                "{} is not protected from agents of the other SDKs: {}",
                self.file_path.display(),
                error
            ),
        }
        self.lock = Some(file);
        Ok(())
    }
}

/// Serializable activity record for persistence
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct PersistentActivityRecord {
    pub message_id: String,
    pub direction: String,
    pub envelope: serde_json::Value,
    pub ts_ms: i64,
    pub ack_stage: i32,
    pub error_code: i32,
    pub ack_note: String,
}

impl PersistentActivityRecord {
    pub fn new(message_id: String, direction: String, envelope: serde_json::Value) -> Self {
        Self {
            message_id,
            direction,
            envelope,
            ts_ms: Utc::now().timestamp_millis(),
            ack_stage: crate::constants::ack_stage::ACK_STAGE_UNSPECIFIED,
            error_code: crate::constants::error_code::ERROR_CODE_UNSPECIFIED,
            ack_note: String::new(),
        }
    }

    pub fn ack(&mut self, stage: i32, error_code: i32, note: String) {
        self.ack_stage = stage;
        self.error_code = error_code;
        self.ack_note = note;
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use tempfile::NamedTempFile;

    #[test]
    fn test_json_persistence_round_trip() {
        let temp_file = NamedTempFile::new().unwrap();
        let mut persistence = JsonFilePersistence::new(temp_file.path());

        let mut records = HashMap::new();
        let record = PersistentActivityRecord::new(
            "test-id".to_string(),
            "in".to_string(),
            serde_json::json!({"test": "data"}),
        );
        records.insert("test-id".to_string(), record);
        let order = vec!["test-id".to_string()];

        // Save
        persistence
            .save_records(records.clone(), order.clone())
            .unwrap();

        // Load
        let (loaded_records, loaded_order) = persistence.load_records().unwrap();

        assert_eq!(loaded_records.len(), 1);
        assert_eq!(loaded_order, order);
        assert!(loaded_records.contains_key("test-id"));
    }

    #[test]
    fn test_json_persistence_empty_file_fails_loudly() {
        let temp_file = NamedTempFile::new().unwrap();
        temp_file.as_file().set_len(0).unwrap(); // Empty file

        let mut persistence = JsonFilePersistence::new(temp_file.path());
        assert!(matches!(
            persistence.load_records(),
            Err(Error::Persistence(message)) if message.contains("empty")
        ));
    }

    #[test]
    fn a_tmp_destination_survives_a_failed_replacement() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("activity.tmp");
        replace_file(&path, "old", false).unwrap();
        // The temporary file cannot be created in a missing directory.
        let failed = replace_file_via(&path, "new", false, || "missing/x.tmp".to_string());
        assert!(failed.is_err());
        assert_eq!(fs::read_to_string(&path).unwrap(), "old");
    }

    #[cfg(unix)]
    #[test]
    fn files_and_links_at_a_temporary_name_are_left_alone() {
        for private in [false, true] {
            let dir = tempfile::tempdir().unwrap();
            let at = |name: &str| dir.path().join(name);
            fs::write(at("victim"), "victim").unwrap();
            fs::write(at("planted"), "planted").unwrap();
            std::os::unix::fs::symlink(at("victim"), at("link")).unwrap();
            std::os::unix::fs::symlink(at("nowhere"), at("dangling")).unwrap();

            let mut names = ["planted", "link", "dangling", "free"].into_iter();
            let path = at("state.json");
            replace_file_via(&path, "new", private, || names.next().unwrap().into()).unwrap();

            assert_eq!(fs::read_to_string(&path).unwrap(), "new");
            assert!(!fs::symlink_metadata(&path).unwrap().is_symlink());
            assert_eq!(fs::read_to_string(at("planted")).unwrap(), "planted");
            assert_eq!(fs::read_to_string(at("victim")).unwrap(), "victim");
            assert!(!at("nowhere").exists() && !at("free").exists());
        }
    }

    #[test]
    fn concurrent_writers_leave_one_complete_version() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("state.json");
        // Different lengths, so that mixed writes would show.
        let versions: Vec<String> = (1..=8)
            .map(|n: usize| n.to_string().repeat(n * 20_000))
            .collect();
        std::thread::scope(|scope| {
            for version in &versions {
                let path = &path;
                scope.spawn(move || {
                    for _ in 0..10 {
                        replace_file(path, version, false).unwrap();
                        let seen = fs::read_to_string(path).unwrap();
                        assert!(seen.len() == 20_000 * seen[..1].parse::<usize>().unwrap());
                    }
                });
            }
        });
        assert!(versions.contains(&fs::read_to_string(&path).unwrap()));
        assert_eq!(fs::read_dir(dir.path()).unwrap().count(), 1);
    }

    #[cfg(unix)]
    #[test]
    fn replacing_keeps_permissions_unless_private() {
        use std::os::unix::fs::PermissionsExt;
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("state.json");
        fs::write(&path, "old").unwrap();
        for (before, private, after) in [
            (0o600, false, 0o600),
            (0o664, false, 0o664),
            (0o644, true, 0o600),
        ] {
            fs::set_permissions(&path, fs::Permissions::from_mode(before)).unwrap();
            replace_file(&path, "new", private).unwrap();
            let mode = fs::metadata(&path).unwrap().permissions().mode() & 0o777;
            assert_eq!(mode, after, "{mode:o}");
        }
    }

    #[test]
    fn a_failed_rename_leaves_no_temporary_file() {
        for private in [false, true] {
            let dir = tempfile::tempdir().unwrap();
            // The new file is written, but it cannot be renamed over a directory.
            let path = dir.path().join("secrets.json");
            fs::create_dir(&path).unwrap();
            assert!(replace_file(&path, "secret", private).is_err());
            assert_eq!(fs::read_dir(dir.path()).unwrap().count(), 1);
        }
    }

    #[test]
    fn a_failed_load_stops_logging_changes() {
        for damaged in ["", "{"] {
            let dir = tempfile::tempdir().unwrap();
            let path = dir.path().join("activity.json");
            let mut store = JsonFilePersistence::new(&path);
            store.save_records(HashMap::new(), Vec::new()).unwrap();
            fs::write(&path, damaged).unwrap();
            assert!(store.load_records().is_err());

            let record =
                PersistentActivityRecord::new("a".into(), "in".into(), serde_json::json!({}));
            assert!(!store.save_changes(&[&record], &[]).unwrap());
        }
    }

    #[test]
    fn test_json_persistence_nonexistent_file() {
        let mut persistence = JsonFilePersistence::new("/nonexistent/path/file.json");
        let (records, order) = persistence.load_records().unwrap();

        assert!(records.is_empty());
        assert!(order.is_empty());
    }

    #[test]
    fn test_json_persistence_error_handling() {
        // Test with invalid file path
        let invalid_path = Path::new("/invalid/path/that/does/not/exist");
        let mut persistence = JsonFilePersistence::new(invalid_path);

        // Should create empty records when file doesn't exist but path is valid
        let (records, order) = persistence.load_records().unwrap();
        assert!(records.is_empty());
        assert!(order.is_empty());

        // Try to save to invalid path (should fail)
        let mut test_records = HashMap::new();
        test_records.insert(
            "test".to_string(),
            PersistentActivityRecord {
                message_id: "test".to_string(),
                direction: "in".to_string(),
                envelope: serde_json::json!({"producer_id": "test"}),
                ts_ms: Utc::now().timestamp_millis(),
                ack_stage: 1,
                error_code: 0,
                ack_note: "".to_string(),
            },
        );

        let result = persistence.save_records(test_records, vec!["test".to_string()]);
        assert!(result.is_err());
    }

    #[test]
    fn test_json_persistence_concurrent_access() {
        use std::sync::Arc;
        use std::sync::Mutex;
        use std::thread;

        let temp_file = tempfile::NamedTempFile::new().unwrap();
        let file_path = temp_file.path().to_path_buf();

        let persistence = Arc::new(Mutex::new(JsonFilePersistence::new(&file_path)));
        let mut handles = Vec::new();

        // Spawn multiple threads to write different records
        for i in 0..5 {
            let persistence_clone = Arc::clone(&persistence);
            let handle = thread::spawn(move || {
                let mut records = HashMap::new();
                let id = format!("msg-{}", i);
                let env = serde_json::json!({
                    "message_id": id,
                    "producer_id": format!("agent-{}", i),
                    "thread": i
                });
                let mut rec = PersistentActivityRecord::new(id.clone(), "in".to_string(), env);
                rec.ack(1, 0, "concurrent test".to_string());
                records.insert(id.clone(), rec);

                let mut p = persistence_clone.lock().unwrap();
                p.save_records(records, vec![id]).unwrap();
            });
            handles.push(handle);
        }

        // Wait for all threads
        for handle in handles {
            handle.join().unwrap();
        }

        // The last write wins, so we should have one record
        let mut p = persistence.lock().unwrap();
        let (records, order) = p.load_records().unwrap();
        assert_eq!(records.len(), 1);
        assert_eq!(order.len(), 1);
    }

    #[test]
    fn test_persistent_activity_record_serialization() {
        let mut record = PersistentActivityRecord::new(
            "serialize-test".to_string(),
            "in".to_string(),
            serde_json::json!({
                "message_id": "serialize-test",
                "producer_id": "test-agent",
                "test": "data",
                "number": 42,
                "array": [1,2,3]
            }),
        );
        record.ack(2, 0, "serialization test".to_string());

        // Test JSON serialization
        let json_str = serde_json::to_string(&record).unwrap();
        assert!(json_str.contains("serialize-test"));
        assert!(json_str.contains("test-agent"));
        assert!(json_str.contains("serialization test"));

        // Test JSON deserialization
        let deserialized: PersistentActivityRecord = serde_json::from_str(&json_str).unwrap();
        assert_eq!(deserialized.message_id, record.message_id);
        assert_eq!(deserialized.envelope["producer_id"], "test-agent");
        assert_eq!(deserialized.direction, record.direction);
        assert_eq!(deserialized.ack_stage, record.ack_stage);
        assert_eq!(deserialized.error_code, record.error_code);
        assert_eq!(deserialized.ack_note, record.ack_note);
        assert_eq!(deserialized.envelope["number"], 42);
    }

    #[test]
    fn test_json_persistence_large_data() {
        let temp_file = tempfile::NamedTempFile::new().unwrap();
        let mut persistence = JsonFilePersistence::new(temp_file.path());

        // Create a large dataset
        let mut records = HashMap::new();
        let mut order = Vec::new();

        for i in 0..100 {
            let id = format!("large-msg-{:03}", i);
            let mut rec = PersistentActivityRecord::new(
                id.clone(),
                if i % 2 == 0 { "in" } else { "out" }.to_string(),
                serde_json::json!({
                    "message_id": id,
                    "producer_id": "large-data-agent",
                    "index": i,
                    "data": "x".repeat(100),
                    "metadata": {
                        "created": format!("2024-01-{:02}T00:00:00Z", (i % 28) + 1),
                        "tags": [format!("tag-{}", i % 10), "large-test"]
                    }
                }),
            );
            rec.ack(i % 5, 0, format!("Large data test message {}", i));
            records.insert(id.clone(), rec);
            order.push(id);
        }

        // Save large dataset
        persistence
            .save_records(records.clone(), order.clone())
            .unwrap();

        // Load and verify
        let (loaded_records, loaded_order) = persistence.load_records().unwrap();

        assert_eq!(loaded_records.len(), 100);
        assert_eq!(loaded_order.len(), 100);

        // Verify some specific records
        assert!(loaded_records.contains_key("large-msg-000"));
        assert!(loaded_records.contains_key("large-msg-050"));
        assert!(loaded_records.contains_key("large-msg-099"));

        let first_record = &loaded_records["large-msg-000"];
        assert_eq!(first_record.envelope["producer_id"], "large-data-agent");
        assert_eq!(first_record.direction, "in");
        assert_eq!(first_record.envelope["index"], 0);
    }

    #[test]
    fn test_json_persistence_special_characters() {
        let temp_file = tempfile::NamedTempFile::new().unwrap();
        let mut persistence = JsonFilePersistence::new(temp_file.path());

        let mut records = HashMap::new();

        // Test record with special characters
        let record = PersistentActivityRecord {
            message_id: "special-chars-test".to_string(),
            direction: "in".to_string(),
            envelope: serde_json::json!({
                "message_id": "special-chars-test",
                "producer_id": "special-agent",
                "unicode": "Hello 世界 🌍",
                "quotes": "He said \"hello\" to me",
                "backslashes": "C:\\Windows\\System32",
                "newlines": "Line 1\nLine 2\rLine 3",
                "emoji": "🎉🎊🚀💖"
            }),
            ts_ms: Utc::now().timestamp_millis(),
            ack_stage: 1,
            error_code: 0,
            ack_note: "Special chars: åäöüñ 中文 🚀 \"quotes\" 'single' \\backslash".to_string(),
        };

        records.insert("special-chars-test".to_string(), record);

        // Save and load
        persistence
            .save_records(records, vec!["special-chars-test".to_string()])
            .unwrap();
        let (loaded_records, _) = persistence.load_records().unwrap();

        let loaded_record = &loaded_records["special-chars-test"];
        assert!(loaded_record.ack_note.contains("åäöüñ"));
        assert!(loaded_record.ack_note.contains("中文"));
        assert!(loaded_record.ack_note.contains("🚀"));
        assert_eq!(loaded_record.envelope["unicode"], "Hello 世界 🌍");
        assert_eq!(loaded_record.envelope["emoji"], "🎉🎊🚀💖");
    }

    #[test]
    fn test_json_persistence_file_corruption_recovery() {
        let temp_file = tempfile::NamedTempFile::new().unwrap();
        let file_path = temp_file.path().to_path_buf();

        // Write invalid JSON to file
        std::fs::write(&file_path, "invalid json content {").unwrap();

        let mut persistence = JsonFilePersistence::new(&file_path);

        // Loading corrupted file must fail loudly so callers cannot mistake
        // data loss for a fresh start.
        assert!(matches!(
            persistence.load_records(),
            Err(Error::Persistence(message)) if message.contains("corrupted")
        ));

        // Should be able to write new data after corruption
        let mut new_records = HashMap::new();
        let mut rec = PersistentActivityRecord::new(
            "recovery-test".to_string(),
            "in".to_string(),
            serde_json::json!({"message_id": "recovery-test", "producer_id": "recovery-agent", "recovered": true}),
        );
        rec.ack(1, 0, "recovery test".to_string());
        new_records.insert("recovery-test".to_string(), rec);

        persistence
            .save_records(new_records, vec!["recovery-test".to_string()])
            .unwrap();

        // Verify recovery worked
        let (recovered_records, _) = persistence.load_records().unwrap();
        assert_eq!(recovered_records.len(), 1);
        assert!(recovered_records.contains_key("recovery-test"));
    }

    #[test]
    fn test_persistence_backend_trait() {
        let temp_file = tempfile::NamedTempFile::new().unwrap();
        let mut persistence: Box<dyn PersistenceBackend> =
            Box::new(JsonFilePersistence::new(temp_file.path()));

        let mut records = HashMap::new();
        let mut rec = PersistentActivityRecord::new(
            "trait-test".to_string(),
            "in".to_string(),
            serde_json::json!({"message_id": "trait-test", "producer_id": "trait-agent", "trait": "test"}),
        );
        rec.ack(1, 0, "testing trait".to_string());
        records.insert("trait-test".to_string(), rec);

        // Test through trait interface
        persistence
            .save_records(records, vec!["trait-test".to_string()])
            .unwrap();
        let (loaded_records, loaded_order) = persistence.load_records().unwrap();

        assert_eq!(loaded_records.len(), 1);
        assert_eq!(loaded_order.len(), 1);
        assert!(loaded_records.contains_key("trait-test"));

        // Test clear
        persistence.clear().unwrap();
        let (empty_records, empty_order) = persistence.load_records().unwrap();
        assert!(empty_records.is_empty());
        assert!(empty_order.is_empty());
    }

    #[test]
    fn test_json_persistence_corrupt_file_fails_loudly() {
        let temp_file = NamedTempFile::new().unwrap();
        fs::write(temp_file.path(), b"{corrupted").unwrap();

        let mut persistence = JsonFilePersistence::new(temp_file.path());
        assert!(matches!(
            persistence.load_records(),
            Err(Error::Persistence(message)) if message.contains("corrupted")
        ));
    }
}
