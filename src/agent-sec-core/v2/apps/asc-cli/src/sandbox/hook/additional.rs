//! A host can attach explicit dependencies to a fresh command request.
//! Keep the hook wire format separate from the PEP's Cedar projection.

use super::SandboxError;
use asc_daemon_protocol::authorization::{ApprovalTarget, FileRight};
use serde::Deserialize;
use std::collections::BTreeSet;

/// Detect a required redirect that the PAP projection removed. Unknown
/// programs and optional dependencies still run under the reduced plan.
pub(super) fn missing_output(decision: &super::Decision) -> Option<String> {
    use asc_os_permission_types::{RuleEffect, path_contains};
    let permissions = decision.effective_permissions.as_ref()?;
    let [flag, command] = decision.launch.args.as_slice() else {
        return None;
    };
    if decision.permission_removals.is_empty()
        || flag != "-c"
        || decision.launch.program != "/bin/bash"
    {
        return None;
    }
    asc_intent::required_outputs(command, &decision.launch.cwd)
        .into_iter()
        .find(|path| {
            // Removals are canonical regions. An unrelated restriction says
            // nothing about a redirect to a device, alias or another subtree.
            if !decision.permission_removals.iter().any(|removed| {
                removed.right == FileRight::Write && path_contains(&removed.path, path)
            }) {
                return false;
            }
            // A more specific grant can still authorize this output.
            let mut writable = false;
            for rule in &permissions.filesystem.rules {
                if !rule.covers_path(path, true) {
                    continue;
                }
                if rule.effect == RuleEffect::Deny {
                    return true;
                }
                writable |= rule.rights.contains(&FileRight::Write);
            }
            !writable
        })
}

#[derive(Default, Deserialize)]
#[serde(default, deny_unknown_fields)]
pub(super) struct Additional {
    file_system: Files,
    network: Network,
}

#[derive(Default, Deserialize)]
#[serde(default, deny_unknown_fields)]
struct Files {
    read: Vec<String>,
    write: Vec<String>,
}

#[derive(Default, Deserialize)]
#[serde(default, deny_unknown_fields)]
struct Network {
    enabled: bool,
}

impl Additional {
    pub(super) fn into_targets(self) -> Result<Vec<ApprovalTarget>, SandboxError> {
        let mut targets = BTreeSet::new();
        let files = self.file_system;
        if files.read.len() + files.write.len() + usize::from(self.network.enabled) > 32 {
            return Err(SandboxError::TooLarge);
        }
        for (paths, right) in [
            (files.read, FileRight::Read),
            (files.write, FileRight::Write),
        ] {
            for path in paths {
                targets.insert(ApprovalTarget::Filesystem {
                    path,
                    right,
                    scope: None,
                    excluded_paths: vec![],
                });
            }
        }
        if self.network.enabled {
            targets.insert(ApprovalTarget::Network);
        }
        if targets.is_empty() {
            return Err(SandboxError::Execution(
                "empty additional permission request".into(),
            ));
        }
        Ok(targets.into_iter().collect())
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn requests_cannot_supply_policy_or_empty_grants() {
        for raw in ["{}", r#"{"network":{"enabled":false}}"#] {
            let extra: Additional = serde_json::from_str(raw).unwrap();
            assert!(extra.into_targets().is_err());
        }
        assert!(serde_json::from_str::<Additional>(r#"{"policy":"permit"}"#).is_err());
    }

    #[test]
    fn directory_requests_identify_the_exact_subtree() {
        let dir = std::env::current_dir().unwrap().canonicalize().unwrap();
        let extra: Additional =
            serde_json::from_value(serde_json::json!({"file_system":{"read":[dir]}})).unwrap();
        let targets = extra.into_targets().unwrap();
        assert_eq!(
            targets,
            [ApprovalTarget::Filesystem {
                path: dir.to_str().unwrap().to_owned(),
                right: FileRight::Read,
                scope: None,
                excluded_paths: vec![]
            }]
        );
    }
}
