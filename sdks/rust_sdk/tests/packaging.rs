//! The published package has what a user needs outside the repository.

/// The licence that Cargo.toml and the README name is part of the package.
#[test]
fn the_license_is_included() {
    let license = include_str!("../LICENSE");
    assert!(license.contains("Apache License"));
    assert_eq!(env!("CARGO_PKG_LICENSE"), "Apache-2.0");
}

/// A relative link that leaves the package is dead on crates.io and docs.rs.
#[test]
fn documents_link_only_to_the_package_or_the_web() {
    for text in [include_str!("../README.md"), include_str!("../EXAMPLES.md")] {
        for link in text.split("](").skip(1) {
            assert!(!link.starts_with(".."), "{}", link.lines().next().unwrap());
        }
    }
}

/// Install instructions name this version.
#[test]
fn documents_name_this_version() {
    let version = env!("CARGO_PKG_VERSION");
    for text in [include_str!("../README.md"), include_str!("../EXAMPLES.md")] {
        let pins: Vec<_> = text.lines().filter(|l| l.starts_with("sw4rm-sdk = ")).collect();
        assert!(!pins.is_empty());
        for pin in pins {
            assert!(pin.contains(&format!("\"{version}\"")), "{pin}");
        }
    }
}

/// The documentation tests see the crate's own dependencies, a user only the listed ones.
#[test]
fn documents_list_the_crates_that_their_samples_use() {
    for text in [include_str!("../README.md"), include_str!("../EXAMPLES.md")] {
        for (path, name) in [
            ("async_trait::", "async-trait"),
            ("chrono::", "chrono"),
            ("futures::", "futures"),
            ("serde_json::", "serde_json"),
            ("tokio::", "tokio"),
            ("tokio_stream::", "tokio-stream"),
            ("tracing_subscriber::", "tracing-subscriber"),
        ] {
            let listed = text.lines().any(|line| line.starts_with(&format!("{name} = ")));
            assert!(listed || !text.contains(path), "{name} is not listed");
        }
    }
}
