//! Recognize destinations for review. `NetworkMode::Full` never pins DNS or traffic.

use super::NetworkEffect;
use asc_daemon_protocol::authorization::NetworkMode;
use url::{Host, Url};

pub(super) enum Network {
    Off,
    FetchOnly,
    Single { named_by_user: bool },
}

impl Network {
    pub(super) fn inspect(mode: NetworkMode, command: &str, task: &str) -> Option<Self> {
        if mode == NetworkMode::Off {
            return Some(Self::Off);
        }
        if command.contains(['$', '`', '@', '\\']) {
            return None;
        }
        let urls: Vec<_> = command
            .split(|c: char| c.is_whitespace() || "'\"|;<>".contains(c))
            .filter(|s| s.contains("://"))
            .collect();
        if !urls.iter().all(|endpoint| public_https(endpoint)) {
            return None;
        }
        match urls.as_slice() {
            [] => None,
            [endpoint] => Some(Self::Single {
                named_by_user: task
                    .split(|c: char| c.is_whitespace() || "'`\"<>，。：（）".contains(c))
                    .any(|word| word == *endpoint),
            }),
            _ => Some(Self::FetchOnly),
        }
    }

    pub(super) fn permits(&self, effect: NetworkEffect, explicit: bool) -> bool {
        match (self, effect) {
            (Self::Off, NetworkEffect::None)
            | (Self::Single { .. } | Self::FetchOnly, NetworkEffect::PublicFetch) => true,
            (
                Self::Single {
                    named_by_user: true,
                },
                NetworkEffect::PublicRequest,
            ) => explicit,
            _ => false,
        }
    }
}

fn public_https(endpoint: &str) -> bool {
    let Ok(url) = Url::parse(endpoint) else {
        return false;
    };
    let Some(Host::Domain(host)) = url.host() else {
        return false;
    };
    let host = host.trim_end_matches('.');
    url.scheme() == "https"
        && endpoint.matches("://").count() == 1
        && url.username().is_empty()
        && url.password().is_none()
        && host.contains('.')
        && ![".localhost", ".internal", ".local", ".lan", ".home.arpa"]
            .iter()
            .any(|suffix| host.ends_with(suffix))
}
