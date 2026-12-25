//! Connections shared by all service clients.

use crate::{Error, Result};
use std::time::Duration;
use tonic::service::interceptor::InterceptedService;
use tonic::service::Interceptor;
use tonic::transport::{Channel, Endpoint};
use tonic::{GrpcMethod, Request, Status};

/// How long a client waits for a connection and for the answer to a call.
pub(crate) const DEFAULT_DEADLINE: Duration = Duration::from_secs(30);

/// gRPC servers close a connection that pings more often than every five minutes.
const PING_INTERVAL: Duration = Duration::from_secs(310);

/// Calls whose answer is a stream. They may stay open for ever.
const STREAMING_CALLS: [&str; 2] = ["StreamIncoming", "CallStream"];

/// Largest envelope, tool call or answer: the gRPC default.
pub(crate) const MAX_MESSAGE_BYTES: usize = 4 * 1024 * 1024;

pub(crate) type Connection = InterceptedService<Channel, Deadline>;

/// Gives every call that has a single answer a time limit.
#[derive(Debug, Clone, Copy)]
pub(crate) struct Deadline(Duration);

impl Interceptor for Deadline {
    fn call(&mut self, mut request: Request<()>) -> std::result::Result<Request<()>, Status> {
        let streams = request
            .extensions()
            .get::<GrpcMethod>()
            .is_some_and(|call| STREAMING_CALLS.contains(&call.method()));
        let has_its_own = request.metadata().contains_key("grpc-timeout");
        if !streams && !has_its_own && self.0 != Duration::MAX {
            request.set_timeout(self.0);
        }
        Ok(request)
    }
}

/// Put the default time limit on a channel that the caller made.
pub(crate) fn with_default_deadline(channel: Channel) -> Connection {
    InterceptedService::new(channel, Deadline(DEFAULT_DEADLINE))
}

/// `host:port` means `http://host:port`. The SDK has no TLS support.
fn full_address(service: &str, address: &str) -> Result<String> {
    match address.split_once("://") {
        None => Ok(format!("http://{address}")),
        Some(("http", _)) => Ok(address.to_string()),
        Some(("https", _)) => Err(Error::Config(format!(
            "{address}: this SDK connects without TLS; use http:// for the {service} service, \
             and a service mesh or tunnel where the network is not trusted"
        ))),
        Some((scheme, _)) => Err(Error::Config(format!(
            "{address}: use http:// for the {service} service, not {scheme}://"
        ))),
    }
}

/// Connect to a service. `Duration::MAX` as `deadline` waits for ever.
pub(crate) async fn connect(
    service: &str,
    address: &str,
    deadline: Duration,
) -> Result<Connection> {
    let address = full_address(service, address)?;
    let endpoint = Endpoint::from_shared(address.clone())
        .map_err(|error| Error::Config(format!("{address}: invalid {service} address: {error}")))?;
    let channel = endpoint
        .connect_timeout(deadline.min(DEFAULT_DEADLINE))
        .tcp_keepalive(Some(Duration::from_secs(60)))
        .http2_keep_alive_interval(PING_INTERVAL)
        .connect()
        .await
        .map_err(|error| {
            Error::Connection(format!(
                "no connection to the {service} service at {address}: {}; check that it is \
                 running and that the address is right",
                root_cause(&error)
            ))
        })?;
    Ok(InterceptedService::new(channel, Deadline(deadline)))
}

fn root_cause(error: &dyn std::error::Error) -> String {
    match error.source() {
        Some(source) => root_cause(source),
        None => error.to_string(),
    }
}

/// Refuse a message that every gRPC server would refuse.
pub(crate) fn check_size(message: &impl prost::Message) -> Result<()> {
    match message.encoded_len() {
        size if size > MAX_MESSAGE_BYTES => Err(Error::OversizePayload {
            size,
            limit: MAX_MESSAGE_BYTES,
        }),
        _ => Ok(()),
    }
}

/// Turn a service's "no" into an error, so that it cannot pass unnoticed.
pub(crate) fn refused(what: &str, reason: &str) -> Error {
    let reason = if reason.is_empty() { "refused" } else { reason };
    Error::Protocol(format!("{what}: {reason}"))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn addresses_need_no_scheme_but_https_is_refused() {
        let address = |given| full_address("router", given);
        assert_eq!(address("localhost:1").unwrap(), "http://localhost:1");
        assert_eq!(address("http://h:1").unwrap(), "http://h:1");
        let error = address("https://h:1").unwrap_err().to_string();
        assert!(error.contains("https://h:1") && error.contains("without TLS"));
        assert!(address("ftp://h:1").is_err());
    }

    #[tokio::test]
    async fn an_unreachable_service_is_named_with_its_address() {
        let port = std::net::TcpListener::bind("127.0.0.1:0")
            .and_then(|listener| listener.local_addr())
            .unwrap()
            .port();
        let error = connect("router", &format!("127.0.0.1:{port}"), DEFAULT_DEADLINE)
            .await
            .unwrap_err()
            .to_string();
        assert!(error.contains("router service"), "{error}");
        assert!(
            error.contains(&format!("http://127.0.0.1:{port}")),
            "{error}"
        );
        assert!(error.contains("refused"), "{error}");
    }
}
