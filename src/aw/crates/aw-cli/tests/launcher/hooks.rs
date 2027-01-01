//! Real service bindings and private callback files for Hook CLI tests.

use crate::support::{Fixture, Service, TIMEOUT};
use aw_service::{Binding, Capabilities, Operation};
use serde_json::{json, Value};
use std::{
    collections::BTreeMap, ffi::OsString, fs, os::unix::fs::PermissionsExt, path::PathBuf,
    process::Command, time::Instant,
};

pub struct Hooks {
    binding: Binding,
    adapter: String,
    pub path: PathBuf,
}

impl Hooks {
    // The Claude worker supplies its native capabilities and environment directly.
    #[allow(dead_code)]
    pub fn tool(
        fixture: &Fixture,
        service: &Service,
        adapter: &str,
        effects: BTreeMap<String, Vec<String>>,
        events: Value,
    ) -> Self {
        Self::bind(
            fixture,
            service,
            "agent",
            Capabilities {
                post_permission: false,
                failure_actions: Default::default(),
                adapter: adapter.into(),
                version: "fixture".into(),
                entrypoint: "fixture".into(),
                events: effects,
            },
            BTreeMap::new(),
            events,
        )
    }

    pub fn bind(
        fixture: &Fixture,
        service: &Service,
        target: &str,
        capabilities: Capabilities,
        environment: BTreeMap<OsString, OsString>,
        events: Value,
    ) -> Self {
        let adapter = capabilities.adapter.clone();
        let binding: Binding = serde_json::from_value(
            service
                .client
                .call(
                    Operation::Bind {
                        target: target.into(),
                        capabilities,
                        cwd: fixture.root.to_str().unwrap().into(),
                        environment,
                    },
                    Instant::now() + TIMEOUT,
                )
                .unwrap(),
        )
        .unwrap();
        let path = fixture.root.join("binding.json");
        let document = json!({
            "adapter": adapter, "binding": binding, "socket": fixture.root.join("state/aw.sock"),
            "cwd": fixture.root, "events": events,
        });
        fs::write(&path, document.to_string()).unwrap();
        fs::set_permissions(&path, fs::Permissions::from_mode(0o600)).unwrap();
        Self {
            binding,
            adapter,
            path,
        }
    }

    pub fn command(&self, fixture: &Fixture, event: &str, step: &str, on_error: &str) -> Command {
        let mut command = fixture.command();
        command
            .args(["hook", "--adapter", &self.adapter, "--binding"])
            .arg(&self.path)
            .args(["--event", event, "--step", step, "--on-error", on_error]);
        command
    }

    pub fn release(self, service: &Service) {
        service
            .client
            .call(
                Operation::ReleaseInstance {
                    instance_id: self.binding.instance_id,
                },
                Instant::now() + TIMEOUT,
            )
            .unwrap();
    }
}
