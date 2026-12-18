//! Translate the pinned Linux launch into review evidence before calling a model.
//! Only this layer needs to know how the shell and its runtime are mounted.

use super::{Candidate, Network};
use crate::Request;
use asc_daemon_protocol::authorization::{
    BackendSelection, ExecutionSpec, FileRight, NetworkMode, RuleEffect, launch_baseline,
};
use std::{collections::BTreeMap, path::Path};

impl Candidate {
    pub(crate) fn from_request(request: &Request<'_>, task: &str) -> Option<Self> {
        let plan = request.plan;
        let spec = &plan.spec;
        let launch = &spec.launch;
        let [flag, command] = launch.args.as_slice() else {
            return None;
        };
        let cwd = Path::new(&launch.cwd);
        if !matches!(plan.backend, BackendSelection::LinuxSandbox(_))
            || launch.program != "/bin/bash"
            || !matches!(
                launch.resolved_program.as_str(),
                "/usr/bin/bash" | "/bin/bash"
            )
            || flag != "-c"
            || cwd.parent().is_none()
            || command.trim().is_empty()
            || command.len() > 8192
            || launch.env.keys().any(|key| overrides_execution(key))
            || sensitive(command)
            || sensitive(task)
        {
            return None;
        }

        let network = Network::inspect(spec.permissions.network.mode, command, task)?;
        let mut writes = false;
        let facts: BTreeMap<_, _> = spec
            .path_facts
            .iter()
            .map(|p| (p.path.as_str(), p))
            .collect();
        let mut directories = Vec::new();
        let mut aliases = BTreeMap::new();
        let mut workspace_write = false;
        let mut metadata_write = false;
        for rule in &spec.permissions.filesystem.rules {
            if rule.effect == RuleEffect::Deny {
                continue;
            }
            let path = rule.path.as_str();
            let fact = facts.get(path)?;
            let write = rule.rights.contains(&FileRight::Write);
            writes |= write;
            if fact.canonical_path != path || sensitive(path) {
                return None;
            }
            if !Path::new(path).starts_with(cwd)
                && (write || !runtime_read(path, spec.permissions.network.mode))
            {
                return None;
            }
            if write && protected_path(path) {
                return None;
            }
            metadata_write |= write && Path::new(path).iter().any(|part| part == ".git");
            workspace_write |= write && path == launch.cwd;
            if fact.is_directory {
                directories.push(path);
            }
        }
        let repository_metadata_writable =
            metadata_write || workspace_write && !metadata_protected(spec, cwd);
        if metadata_write && !bounded_metadata_write(spec) {
            return None;
        }
        if repository_metadata_writable
            && (spec.permissions.network.mode != NetworkMode::Off
                || launch.env.keys().any(|key| key.starts_with("GIT_")))
        {
            return None;
        }
        for alias in &spec.mount_aliases {
            let target = &facts.get(alias.as_str())?.canonical_path;
            if sensitive(alias) || sensitive(target) {
                return None;
            }
            aliases.insert(alias, target);
        }
        // Keep the complete projection or abstain. Never truncate a deny or a broader grant.
        let evidence = serde_json::json!({
            "task": task, "command": command, "cwd": launch.cwd,
            "shell": launch.resolved_program,
            "effective_permissions": spec.permissions,
            "directory_grants": directories, "aliases": aliases,
            "repository_metadata_writable": repository_metadata_writable,
        });
        Some(Self {
            input: review_input(evidence, request)?,
            network,
            writes,
            needs_explicit: workspace_write || metadata_write,
            grant_count: request.additional.len(),
        })
    }
}

fn review_input(mut evidence: serde_json::Value, request: &Request<'_>) -> Option<String> {
    if !request.additional.is_empty() {
        if request.additional.len() > 32
            || request.requested.filesystem.rules.iter().any(|rule| {
                sensitive(&rule.path) || rule.excluded_paths.iter().any(|path| sensitive(path))
            })
        {
            return None;
        }
        evidence["requested_permissions"] = serde_json::json!(request.requested);
        evidence["additional_permissions"] = serde_json::json!(request.additional);
    }
    let input = serde_json::to_string(&evidence).ok()?;
    (input.len() <= 32 * 1024).then_some(input)
}

// A workspace grant includes its descendants. Only a complete denial of
// reads or writes protects the subtree, including any nested exceptions.
fn metadata_protected(spec: &ExecutionSpec, cwd: &Path) -> bool {
    let metadata = cwd.join(".git");
    spec.permissions.filesystem.rules.iter().any(|rule| {
        rule.effect == RuleEffect::Deny
            && metadata.starts_with(&rule.path)
            && rule
                .excluded_paths
                .iter()
                .all(|path| !metadata.starts_with(path) && !Path::new(path).starts_with(&metadata))
    })
}

fn bounded_metadata_write(spec: &ExecutionSpec) -> bool {
    let cwd = Path::new(&spec.launch.cwd);
    let metadata = cwd.join(".git");
    spec.permissions
        .filesystem
        .rules
        .iter()
        .filter(|r| r.effect == RuleEffect::Allow && r.rights.contains(&FileRight::Write))
        .all(|r| {
            let path = Path::new(&r.path);
            path == metadata
                || path == metadata.join("index")
                || path == metadata.join("index.lock")
        })
}

fn overrides_execution(key: &str) -> bool {
    matches!(
        key,
        "BASH_ENV"
            | "ENV"
            | "SHELLOPTS"
            | "BASHOPTS"
            | "BASH_XTRACEFD"
            | "PS4"
            | "GCONV_PATH"
            | "LOCPATH"
    ) || key.starts_with("BASH_FUNC_")
        || key.starts_with("LD_")
}

fn sensitive(value: &str) -> bool {
    // The public CA bundle is a read-only TLS dependency on RPM-based distributions.
    if value == "/etc/pki/ca-trust/extracted/pem/tls-ca-bundle.pem" {
        return false;
    }
    let lower = value.to_ascii_lowercase();
    [
        ".ssh/",
        ".aws/",
        ".netrc",
        ".npmrc",
        ".env",
        "id_rsa",
        "id_ed25519",
        "-----begin ",
        "authorization:",
        "bearer ",
        "password=",
        "token=",
        "api_key=",
        "/etc/shadow",
    ]
    .iter()
    .any(|s| lower.contains(s))
        || lower
            .split(|c: char| c.is_whitespace() || "/'\"|;<>".contains(c))
            .any(|s| {
                matches!(s, ".ssh" | ".aws" | ".gnupg" | "credentials" | "secrets")
                    || s.starts_with("secret.")
                    || matches!(
                        Path::new(s).extension().and_then(|ext| ext.to_str()),
                        Some("pem" | "key")
                    )
            })
}

fn protected_path(path: &str) -> bool {
    let path = Path::new(path);
    [
        "/etc", "/proc", "/dev", "/sys", "/usr", "/boot", "/bin", "/lib", "/sbin",
    ]
    .iter()
    .any(|root| path.starts_with(root))
        || path
            .iter()
            .any(|part| matches!(part.to_str(), Some(".ssh" | ".aws" | ".gnupg")))
}

fn runtime_read(path: &str, network: NetworkMode) -> bool {
    launch_baseline::SYSTEM_DIRS.contains(&path)
        || path == launch_baseline::LOADER_CACHE
        || matches!(path, "/bin/bash" | "/usr/bin/bash")
        || network == NetworkMode::Full
            && (launch_baseline::RESOLVER_FILES.contains(&path)
                || matches!(
                    path,
                    // Canonical resolver aliases and read-only TLS dependencies.
                    "/etc/authselect/nsswitch.conf"
                        | "/run/systemd/resolve/resolv.conf"
                        | "/run/systemd/resolve/stub-resolv.conf"
                        | "/etc/ssl/certs"
                        | "/etc/ssl/certs/ca-certificates.crt"
                        | "/etc/pki/tls/certs/ca-bundle.crt"
                        | "/etc/pki/ca-trust/extracted/pem/tls-ca-bundle.pem"
                ))
}
