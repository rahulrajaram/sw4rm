use sw4rm_sdk::secrets::{
    backend::SecretsBackend,
    backends::file::FileBackend,
    factory::{select_backend, BackendMode},
    resolver::Resolver,
    types::*,
};

#[test]
fn precedence_resolver_cli_then_env_then_scoped_then_global() {
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("secrets.json");
    let fb = FileBackend::new(Some(path)).expect("file backend");

    let key = SecretKey::new("provider.example.api_key");
    let scoped = Scope::new("dev");
    let global = Scope::global();

    fb.set(&global, &key, &SecretValue::new("GLOB").unwrap())
        .unwrap();
    fb.set(&scoped, &key, &SecretValue::new("SCOP").unwrap())
        .unwrap();

    // explicit CLI wins
    let r = Resolver::new(&fb);
    let (v, src) = r.resolve(&key, &scoped, Some("CLI"), None).unwrap();
    assert_eq!(v, "CLI");
    assert_eq!(src, SecretSource::Cli);

    // env wins over stored
    std::env::set_var("EX_API_KEY", "ENV");
    let (v, src) = r.resolve(&key, &scoped, None, Some("EX_API_KEY")).unwrap();
    assert_eq!(v, "ENV");
    assert_eq!(src, SecretSource::Env);
    std::env::remove_var("EX_API_KEY");

    // scoped over global
    let (v, src) = r.resolve(&key, &scoped, None, None).unwrap();
    assert_eq!(v, "SCOP");
    assert_eq!(src, SecretSource::Scoped);

    // global when scope missing
    let (v, src) = r.resolve(&key, &Scope::new("missing"), None, None).unwrap();
    assert_eq!(v, "GLOB");
    assert_eq!(src, SecretSource::Global);
}

#[test]
#[cfg(unix)]
fn file_backend_enforces_0600() {
    use std::os::unix::fs::PermissionsExt;
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("secrets.json");
    let fb = FileBackend::new(Some(path.clone())).expect("file backend");
    let meta = std::fs::metadata(&path).unwrap();
    let mode = meta.permissions().mode() & 0o777;
    assert_eq!(mode, 0o600);
    // write one secret and ensure perms remain strict
    let key = SecretKey::new("provider.example.api_key");
    fb.set(&Scope::global(), &key, &SecretValue::new("abc").unwrap())
        .unwrap();
    let mode2 = std::fs::metadata(&path).unwrap().permissions().mode() & 0o777;
    assert_eq!(mode2, 0o600);
    // a successful write must not leave the plaintext temp behind
    assert_eq!(
        std::fs::metadata(&path.with_extension("tmp")).is_ok(),
        false,
        "a successful write must not leave the plaintext temp behind"
    );
}

#[test]
#[cfg(unix)]
fn rename_failure_does_not_leak_secret_tmp_file() {
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("secrets.json");
    let fb = FileBackend::new(Some(path.clone())).expect("file backend");
    // Replace the target with a directory: renaming a file over it fails
    // (EISDIR), which must surface the error and not leave the plaintext
    // secrets.json.tmp behind (R33).
    std::fs::remove_file(&path).unwrap();
    std::fs::create_dir(&path).unwrap();
    let key = SecretKey::new("provider.example.api_key");
    let result = fb.set(&Scope::global(), &key, &SecretValue::new("secret").unwrap());
    assert!(
        result.is_err(),
        "renaming a file over a directory must fail"
    );
    assert_eq!(
        std::fs::metadata(&path.with_extension("tmp")).is_ok(),
        false,
        "plaintext temp file must be cleaned up on rename failure"
    );
}

#[test]
fn backend_selection_prefers_file_in_ci() {
    std::env::set_var("CI", "1");
    let (_b, name) = select_backend(Some(BackendMode::Auto)).expect("select backend");
    assert_eq!(name, "file");
    std::env::remove_var("CI");
}

#[test]
fn damaged_file_is_refused_and_left_alone() {
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("secrets.json");
    let damaged = r#"{"global": {"api_key": "se"#;
    std::fs::write(&path, damaged).unwrap();

    let backend = FileBackend::new(Some(path.clone())).unwrap();
    let key = SecretKey::new("other");
    let value = SecretValue::new("v").unwrap();
    assert!(backend.set(&Scope::global(), &key, &value).is_err());
    assert!(backend.get(&Scope::global(), &key).is_err());
    assert!(backend.list(None).is_err());
    assert_eq!(std::fs::read_to_string(&path).unwrap(), damaged);
}

#[cfg(unix)]
#[test]
fn replaced_file_is_private_even_after_an_interrupted_write() {
    use std::os::unix::fs::PermissionsExt;

    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("secrets.json");
    // Left behind by a crash, with permissions that others can read.
    std::fs::write(dir.path().join("secrets.tmp"), "old").unwrap();

    FileBackend::new(Some(path.clone())).unwrap();
    let mode = std::fs::metadata(&path).unwrap().permissions().mode();
    assert_eq!(mode & 0o777, 0o600);
    assert_eq!(std::fs::read_dir(dir.path()).unwrap().count(), 1);
}
