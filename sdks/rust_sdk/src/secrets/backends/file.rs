use std::collections::HashMap;
use std::fs;
use std::io::ErrorKind;
use std::path::{Path, PathBuf};

use serde_json::Value as Json;

use crate::persistence::replace_file;
use crate::secrets::backend::SecretsBackend;
use crate::secrets::errors::{Result, SecretError};
use crate::secrets::types::{Scope, SecretKey, SecretValue};

#[derive(Debug, Clone)]
pub struct FileBackend {
    path: PathBuf,
}

impl FileBackend {
    pub fn new(path: Option<PathBuf>) -> Result<Self> {
        let path = path.unwrap_or_else(default_path);
        if let Some(dir) = path.parent() {
            fs::create_dir_all(dir).map_err(|e| SecretError::Permission(e.to_string()))?;
        }
        if !path.exists() {
            write_atomic(&path, &Json::Object(Default::default()))?;
            enforce_file_perms(&path)?;
        } else {
            enforce_file_perms(&path)?;
        }
        Ok(Self { path })
    }
}

fn default_path() -> PathBuf {
    let base = directories::BaseDirs::new()
        .map(|b| b.config_dir().to_path_buf())
        .unwrap_or_else(dirs_fallback);
    base.join("sw4rm").join("secrets.json")
}

// Fallback for when `directories::BaseDirs::new()` returns None.
// Attempts common config locations before defaulting to current directory.
fn dirs_fallback() -> PathBuf {
    if let Some(xdg) = std::env::var_os("XDG_CONFIG_HOME") {
        return PathBuf::from(xdg);
    }
    if let Some(home) = std::env::var_os("HOME") {
        return PathBuf::from(home).join(".config");
    }
    // As a last resort, use the current working directory
    std::env::current_dir().unwrap_or_else(|_| PathBuf::from("."))
}

#[cfg(unix)]
fn enforce_file_perms(path: &PathBuf) -> Result<()> {
    use std::os::unix::fs::PermissionsExt;
    let meta = fs::metadata(path).map_err(|e| SecretError::Permission(e.to_string()))?;
    let mut perm = meta.permissions();
    let mode = perm.mode();
    if (mode & 0o077) != 0 {
        // any group/other perms
        perm.set_mode(0o600);
        fs::set_permissions(path, perm).map_err(|e| SecretError::Permission(e.to_string()))?;
    }
    Ok(())
}

#[cfg(not(unix))]
fn enforce_file_perms(_path: &PathBuf) -> Result<()> {
    Ok(())
}

fn write_atomic(path: &Path, data: &Json) -> Result<()> {
    let contents =
        serde_json::to_string_pretty(data).map_err(|e| SecretError::Backend(e.to_string()))?;
    replace_file(path, &contents, true).map_err(|e| match e.kind() {
        ErrorKind::PermissionDenied => SecretError::Permission(e.to_string()),
        _ => SecretError::Backend(e.to_string()),
    })
}

/// Read the secrets file. A missing file holds no secrets. A damaged one is an
/// error, because treating it as empty would erase it on the next write.
fn load(path: &Path) -> Result<Json> {
    let contents = match fs::read_to_string(path) {
        Ok(contents) => contents,
        Err(e) if e.kind() == ErrorKind::NotFound => {
            return Ok(Json::Object(Default::default()));
        }
        Err(e) => return Err(SecretError::Backend(e.to_string())),
    };
    match serde_json::from_str(&contents) {
        Ok(data @ Json::Object(_)) => Ok(data),
        _ => Err(SecretError::Backend(
            "secrets file is corrupted; fix or delete it".to_string(),
        )),
    }
}

impl SecretsBackend for FileBackend {
    fn set(&self, scope: &Scope, key: &SecretKey, value: &SecretValue) -> Result<()> {
        let mut data = load(&self.path)?;
        let bucket = data
            .as_object_mut()
            .unwrap()
            .entry(scope.label().to_string())
            .or_insert(Json::Object(Default::default()));
        let bucket = bucket.as_object_mut().unwrap();
        bucket.insert(key.0.clone(), Json::String(value.0.clone()));
        write_atomic(&self.path, &data)
    }

    fn get(&self, scope: &Scope, key: &SecretKey) -> Result<String> {
        let data = load(&self.path)?;
        let v = data
            .get(scope.label())
            .and_then(|b| b.get(&key.0))
            .and_then(|v| v.as_str())
            .map(|s| s.to_string());
        v.ok_or_else(|| SecretError::NotFound {
            scope: scope.label().to_string(),
            key: key.0.clone(),
        })
    }

    fn list(&self, scope: Option<&Scope>) -> Result<HashMap<(Option<String>, String), String>> {
        let data = load(&self.path)?;
        let mut out = HashMap::new();
        if let Some(scope) = scope {
            if let Some(bucket) = data.get(scope.label()).and_then(|b| b.as_object()) {
                for (k, v) in bucket.iter() {
                    if let Some(s) = v.as_str() {
                        out.insert((scope.0.clone(), k.clone()), s.to_string());
                    }
                }
            }
            return Ok(out);
        }
        if let Some(root) = data.as_object() {
            for (scope_name, bucket) in root.iter() {
                if let Some(bucket) = bucket.as_object() {
                    for (k, v) in bucket.iter() {
                        if let Some(s) = v.as_str() {
                            let sname = if scope_name == "global" {
                                None
                            } else {
                                Some(scope_name.clone())
                            };
                            out.insert((sname, k.clone()), s.to_string());
                        }
                    }
                }
            }
        }
        Ok(out)
    }
}
