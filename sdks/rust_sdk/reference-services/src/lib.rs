pub mod proto {
    pub mod sw4rm {
        pub mod common {
            tonic::include_proto!("sw4rm.common");
        }
        pub mod registry {
            tonic::include_proto!("sw4rm.registry");
        }
        pub mod router {
            tonic::include_proto!("sw4rm.router");
        }
        pub mod scheduler {
            tonic::include_proto!("sw4rm.scheduler");
        }
        pub mod handoff {
            tonic::include_proto!("sw4rm.handoff");
        }
        pub mod workflow {
            tonic::include_proto!("sw4rm.workflow");
        }
        pub mod negotiation_room {
            tonic::include_proto!("sw4rm.negotiation_room");
        }
    }
}

pub mod registry;
pub mod router;
pub mod scheduler;
pub mod shutdown;
pub mod agents;
pub mod coordination;

/// Read a setting from the environment. An unreadable value is an error, because the
/// service would otherwise run with a value that nobody chose.
pub fn setting<T: std::str::FromStr>(name: &str, default: T) -> anyhow::Result<T> {
    match std::env::var(name) {
        Ok(text) => text
            .trim()
            .parse()
            .map_err(|_| anyhow::anyhow!("{name}={text:?} is not a valid value")),
        Err(std::env::VarError::NotPresent) => Ok(default),
        Err(error) => Err(anyhow::anyhow!("{name}: {error}")),
    }
}

/// The address to listen on: `REFERENCE_BIND_HOST`, or this machine only.
pub fn bind_host() -> anyhow::Result<std::net::IpAddr> {
    setting("REFERENCE_BIND_HOST", [127, 0, 0, 1].into())
}

/// The bind host and the port from its own setting.
pub fn listen_address(
    port_setting: &str,
    default_port: u16,
) -> anyhow::Result<std::net::SocketAddr> {
    Ok((bind_host()?, setting(port_setting, default_port)?).into())
}

#[cfg(all(test, unix))]
mod tests {
    use std::os::unix::ffi::OsStrExt;

    #[test]
    fn a_setting_that_is_not_text_is_an_error() {
        let name = "SW4RM_TEST_UNREADABLE_SETTING";
        assert_eq!(super::setting(name, 7).unwrap(), 7);
        std::env::set_var(name, std::ffi::OsStr::from_bytes(b"\xff"));
        let error = super::setting(name, 7).unwrap_err().to_string();
        assert!(error.contains(name), "{error}");
    }
}
