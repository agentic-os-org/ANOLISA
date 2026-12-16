//! Projects finite Cedar path regions without turning a point grant into a subtree grant.

use std::collections::BTreeSet;

use asc_daemon_protocol::authorization::{
    ApprovalTarget, FileRight, FilesystemRule, NetworkMode, OsAuthorizationRequest,
    OsPermissionSet, RuleEffect, Validate,
};
use asc_policy_types::denial::Denial;

use crate::{
    PdpError, PdpRuntime,
    cedar::{Outcome, forbidden},
    decision::ScopedAdvice,
    path_conditions::{contains, probe},
    request,
};

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
struct Access {
    read: bool,
    write: bool,
}

pub(crate) struct Projection {
    pub permissions: OsPermissionSet,
    pub narrowed: bool,
    pub require_files: Vec<String>,
}

impl PdpRuntime {
    pub(crate) fn permissions(
        &self,
        input: &OsAuthorizationRequest,
        advice: &mut Vec<ScopedAdvice>,
    ) -> Result<Projection, PdpError> {
        let requested = &input.context.requested_permissions;
        if let Some(path) = &requested.execution.cwd_entry {
            if path != &input.context.launch.cwd {
                return Err(PdpError::Denied(
                    Denial::ExecutionRestriction,
                    "The requested working directory does not match the final launch.".into(),
                ));
            }
            let outcome =
                self.policy
                    .evaluate(&request::file(input, &self.schema, path, false)?)?;
            if !outcome.allowed {
                return Err(unreadable(outcome, "the working directory"));
            }
            advice.extend(outcome.advice.into_iter().map(|value| {
                (
                    ApprovalTarget::Filesystem {
                        path: path.clone(),
                        right: FileRight::Read,
                        excluded_paths: Vec::new(),
                    },
                    value,
                )
            }));
        }
        if requested.network.mode == NetworkMode::Full {
            let query = request::network(input, &self.schema)?;
            let outcome = self.policy.evaluate(&query)?;
            if !outcome.allowed {
                return Err(if outcome.forbids.is_empty() {
                    PdpError::Denied(
                        Denial::MissingPermission {
                            actions: &["network.use"],
                        },
                        "No policy permits network.use.".into(),
                    )
                } else {
                    forbidden(outcome.forbids, None)
                });
            }
            advice.extend(
                outcome
                    .advice
                    .into_iter()
                    .map(|value| (ApprovalTarget::Network, value)),
            );
        }
        let roots: Vec<_> = requested
            .filesystem
            .rules
            .iter()
            .filter(|rule| rule.effect == RuleEffect::Allow)
            .map(|rule| &rule.path)
            .collect();
        let boundaries: BTreeSet<_> = requested
            .filesystem
            .rules
            .iter()
            .flat_map(|rule| std::iter::once(&rule.path).chain(&rule.excluded_paths))
            .chain(self.policy.boundaries.iter())
            .filter(|path| roots.iter().any(|root| contains(root, path)))
            .cloned()
            .collect();
        let noexec = requested.execution.deny_paths.iter().cloned().collect();
        if boundaries.len() > 2048 {
            return Err(PdpError::Unsupported(
                "too many filesystem policy regions".into(),
            ));
        }
        self.compile_regions(input, &boundaries, noexec, advice)
    }

    fn compile_regions(
        &self,
        input: &OsAuthorizationRequest,
        boundaries: &BTreeSet<String>,
        noexec: BTreeSet<String>,
        advice: &mut Vec<ScopedAdvice>,
    ) -> Result<Projection, PdpError> {
        let mut require_files = Vec::new();
        let mut narrowed = false;
        let mut regions = Vec::new();
        for path in boundaries {
            let mut region_advice = Vec::new();
            let access = self.access(input, path, &mut region_advice)?;
            if path != &input.context.launch.resolved_program {
                let mut child_advice = Vec::new();
                let child = self.access(input, &probe(path, boundaries), &mut child_advice)?;
                if access == child {
                    region_advice.extend(child_advice);
                } else if path == &input.context.launch.cwd {
                    if !access.read {
                        return Err(self.launch_read_denial(input, path));
                    }
                    return Err(PdpError::Denied(
                        Denial::UnsupportedProjection,
                        "The sandbox cannot enforce directory-only rights at the working directory.".into(),
                    ));
                } else {
                    // Only a file can implement point rights when its subtree would differ.
                    require_files.push(path.clone());
                }
            }
            bind_region_advice(path, boundaries, &mut region_advice);
            advice.extend(region_advice);
            narrowed |= [
                (FileRight::Read, access.read),
                (FileRight::Write, access.write),
            ]
            .iter()
            .any(|(right, allowed)| {
                !allowed && rules_allow(&input.context.requested_permissions, path, *right)
            });
            regions.push((path.clone(), access));
        }
        regions.sort_by_key(|(path, _)| path.len());
        let mut effective = input.context.requested_permissions.clone();
        effective.filesystem.rules.clear();
        for (path, access) in &regions {
            for (right, allowed) in [
                (FileRight::Read, access.read),
                (FileRight::Write, access.write),
            ] {
                let inherited_allow = rules_allow(&effective, path, right);
                if allowed && !inherited_allow {
                    for rule in &mut effective.filesystem.rules {
                        if rule.effect == RuleEffect::Deny
                            && rule.covers_path(path, true)
                            && rule_blocks(rule, right)
                        {
                            rule.excluded_paths.push(path.clone());
                        }
                    }
                    add_rule(&mut effective, path, RuleEffect::Allow, right);
                } else if !allowed && inherited_allow {
                    add_rule(&mut effective, path, RuleEffect::Deny, right);
                }
            }
        }
        // Even outside readable roots, explicit exclusions carry the backend's
        // hardlink validation and must survive permission compaction.
        for rule in &input.context.requested_permissions.filesystem.rules {
            if rule.effect == RuleEffect::Deny && !effective.filesystem.rules.contains(rule) {
                effective.filesystem.rules.push(rule.clone());
            }
        }
        // Only a separately authorized private cwd can omit its host bind.
        let host_cwd = effective
            .execution
            .cwd_entry
            .is_none()
            .then_some(&input.context.launch.cwd);
        for required in std::iter::once(&input.context.launch.resolved_program).chain(host_cwd) {
            if !rules_allow(&effective, required, FileRight::Read) {
                return Err(self.launch_read_denial(input, required));
            }
        }
        effective.execution.deny_paths = noexec.into_iter().collect();
        if effective
            .execution
            .deny_paths
            .iter()
            .any(|path| contains(path, &input.context.launch.resolved_program))
        {
            return Err(PdpError::Denied(
                Denial::ExecutionRestriction,
                "the initial executable is under a noexec restriction".into(),
            ));
        }
        effective.validate()?;
        Ok(Projection {
            permissions: effective,
            narrowed,
            require_files,
        })
    }

    // Region probes may represent many paths. Attribute only a failed required
    // read to its concrete path, and never to a permission the caller excluded.
    fn launch_read_denial(&self, input: &OsAuthorizationRequest, path: &str) -> PdpError {
        if rules_allow(&input.context.requested_permissions, path, FileRight::Read) {
            match request::file(input, &self.schema, path, false)
                .and_then(|query| self.policy.evaluate(&query))
            {
                Ok(outcome) if !outcome.allowed => {
                    let target = if path == input.context.launch.cwd {
                        "the working directory"
                    } else {
                        "the executable"
                    };
                    return unreadable(outcome, target);
                }
                Err(error) => return error,
                Ok(_) => {}
            }
        }
        PdpError::Denied(
            Denial::ExecutionRestriction,
            "The launch permissions exclude a required file.read.".into(),
        )
    }

    fn access(
        &self,
        input: &OsAuthorizationRequest,
        path: &str,
        advice: &mut Vec<ScopedAdvice>,
    ) -> Result<Access, PdpError> {
        let mut read = rules_allow(&input.context.requested_permissions, path, FileRight::Read);
        let mut write = rules_allow(&input.context.requested_permissions, path, FileRight::Write);
        let mut read_advice = Vec::new();
        let mut write_advice = Vec::new();
        for (right, allowed, applicable) in [
            (false, &mut read, &mut read_advice),
            (true, &mut write, &mut write_advice),
        ] {
            if !*allowed {
                continue;
            }
            let query = request::file(input, &self.schema, path, right)?;
            let outcome = self.policy.evaluate(&query)?;
            *allowed = outcome.allowed;
            if outcome.allowed {
                applicable.extend(outcome.advice.into_iter().map(|value| {
                    (
                        ApprovalTarget::Filesystem {
                            path: path.into(),
                            right: if right {
                                FileRight::Write
                            } else {
                                FileRight::Read
                            },
                            excluded_paths: Vec::new(),
                        },
                        value,
                    )
                }));
            }
        }
        write &= read;
        advice.extend(read_advice);
        if write {
            advice.extend(write_advice);
        }
        Ok(Access { read, write })
    }
}

fn unreadable(outcome: Outcome<'_>, target: &'static str) -> PdpError {
    if outcome.forbids.is_empty() {
        PdpError::Denied(
            Denial::MissingPermission {
                actions: &["file.read"],
            },
            format!("No policy permits file.read for {target}."),
        )
    } else {
        forbidden(outcome.forbids, Some(target))
    }
}

fn bind_region_advice(path: &str, boundaries: &BTreeSet<String>, advice: &mut [ScopedAdvice]) {
    let mut excluded_paths: Vec<String> = Vec::new();
    for child in boundaries
        .iter()
        .filter(|child| child.as_str() != path && contains(path, child))
    {
        if !excluded_paths.iter().any(|parent| contains(parent, child)) {
            excluded_paths.push(child.clone());
        }
    }
    // A representative child is an evaluation probe, never a user-visible resource.
    for (target, _) in advice {
        if let ApprovalTarget::Filesystem {
            path: root,
            excluded_paths: excluded,
            ..
        } = target
        {
            path.clone_into(root);
            excluded.clone_from(&excluded_paths);
        }
    }
}

fn rule_blocks(rule: &FilesystemRule, right: FileRight) -> bool {
    rule.rights.contains(&right)
        || right == FileRight::Write && rule.rights.contains(&FileRight::Read)
}

fn rules_allow(permissions: &OsPermissionSet, path: &str, right: FileRight) -> bool {
    let mut allowed = false;
    for rule in permissions
        .filesystem
        .rules
        .iter()
        .filter(|rule| rule.covers_path(path, true))
    {
        if rule.effect == RuleEffect::Deny && rule_blocks(rule, right) {
            return false;
        }
        if rule.effect == RuleEffect::Allow
            && (rule.rights.contains(&right)
                || right == FileRight::Read && rule.rights.contains(&FileRight::Write))
        {
            allowed = true;
        }
    }
    allowed
}

fn add_rule(permissions: &mut OsPermissionSet, path: &str, effect: RuleEffect, right: FileRight) {
    if let Some(rule) = permissions
        .filesystem
        .rules
        .iter_mut()
        .find(|rule| rule.path == path && rule.effect == effect)
    {
        if !rule.rights.contains(&right) {
            rule.rights.push(right);
        }
    } else {
        permissions.filesystem.rules.push(FilesystemRule {
            effect,
            path: path.to_owned(),
            rights: vec![right],
            excluded_paths: Vec::new(),
        });
    }
}
