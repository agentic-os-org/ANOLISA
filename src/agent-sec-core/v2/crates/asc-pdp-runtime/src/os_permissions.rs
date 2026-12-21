//! Projects finite Cedar path regions without turning a point grant into a subtree grant.

use std::collections::{BTreeMap, BTreeSet};

use asc_daemon_protocol::authorization::{
    ApprovalTarget, FileRight, FileScope, FilesystemRule, NetworkMode, OsAuthorizationRequest,
    OsPermissionSet, PermissionRemoval, RemovalReason, RuleEffect, Validate,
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
    pub removals: Vec<PermissionRemoval>,
    pub require_files: BTreeMap<String, FileRight>,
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
                return Err(file_denial(outcome, "the working directory", false));
            }
            advice.extend(outcome.advice.into_iter().map(|value| {
                (
                    ApprovalTarget::Filesystem {
                        path: path.clone(),
                        right: FileRight::Read,
                        scope: None,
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
        let mut require_files = BTreeMap::new();
        let mut removals = Vec::new();
        let mut regions = Vec::new();
        for path in boundaries {
            let mut region_advice = Vec::new();
            let access = self.access(input, path, &mut region_advice, Some(&mut removals))?;
            if path != &input.context.launch.resolved_program {
                let mut child_advice = Vec::new();
                let child =
                    self.access(input, &probe(path, boundaries), &mut child_advice, None)?;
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
                    // A read boundary also limits writes. A write-only boundary
                    // leaves recursive reads intact, but still requires a file at handoff.
                    let right = if access.read == child.read {
                        FileRight::Write
                    } else {
                        FileRight::Read
                    };
                    require_files.insert(path.clone(), right);
                }
            }
            bind_region_advice(path, boundaries, &mut region_advice);
            advice.extend(region_advice);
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
            narrowed: !removals.is_empty(),
            removals,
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
                    return file_denial(outcome, target, false);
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

    // Only a removal inside the failed grant can explain its denial. A
    // point/subtree mismatch alone does not implicate any Cedar statement.
    pub(crate) fn extra_denial(
        &self,
        input: &OsAuthorizationRequest,
        target: &ApprovalTarget,
        removals: &[PermissionRemoval],
    ) -> PdpError {
        if let ApprovalTarget::Filesystem {
            path, right, scope, ..
        } = target
            && let Some(removed) = removals.iter().find(|item| {
                (item.path == *path
                    || (*scope == Some(FileScope::Subtree) && contains(path, &item.path)))
                    && blocks_right(item.right, *right)
                    && item.reason != RemovalReason::ReadRequired
            })
        {
            let write = removed.right == FileRight::Write;
            match request::file(input, &self.schema, &removed.path, write)
                .and_then(|query| self.policy.evaluate(&query))
            {
                Ok(outcome) if !outcome.allowed => {
                    return file_denial(outcome, "the additional permission", write);
                }
                Err(error) => return error,
                Ok(_) => {}
            }
        }
        PdpError::Denied(
            Denial::UnsupportedProjection,
            "additional permission exceeds the effective policy".into(),
        )
    }

    fn access(
        &self,
        input: &OsAuthorizationRequest,
        path: &str,
        advice: &mut Vec<ScopedAdvice>,
        mut removals: Option<&mut Vec<PermissionRemoval>>,
    ) -> Result<Access, PdpError> {
        let mut read = rules_allow(&input.context.requested_permissions, path, FileRight::Read);
        let mut write = rules_allow(&input.context.requested_permissions, path, FileRight::Write);
        let mut removed = |right, reason| {
            if let Some(items) = &mut removals {
                items.push(PermissionRemoval {
                    path: path.to_owned(),
                    right,
                    reason,
                });
            }
        };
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
            if !outcome.allowed {
                removed(
                    if right {
                        FileRight::Write
                    } else {
                        FileRight::Read
                    },
                    if outcome.forbids.is_empty() {
                        RemovalReason::NoMatchingPermit
                    } else {
                        RemovalReason::ExplicitForbid
                    },
                );
            }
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
                            scope: None,
                            excluded_paths: Vec::new(),
                        },
                        value,
                    )
                }));
            }
        }
        if write && !read {
            removed(FileRight::Write, RemovalReason::ReadRequired);
        }
        write &= read;
        advice.extend(read_advice);
        if write {
            advice.extend(write_advice);
        }
        Ok(Access { read, write })
    }
}

fn file_denial(outcome: Outcome<'_>, target: &'static str, write: bool) -> PdpError {
    if outcome.forbids.is_empty() {
        let actions = if write {
            &["file.write"]
        } else {
            &["file.read"]
        };
        PdpError::Denied(
            Denial::MissingPermission { actions },
            format!("No policy permits {} for {target}.", actions[0]),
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

impl Projection {
    /// Extra requests never create permit rules. Test the final projection,
    /// including child exclusions, before creating an approval requirement.
    pub(crate) fn permits_extra(&self, target: &ApprovalTarget) -> bool {
        match target {
            ApprovalTarget::Network => self.permissions.network.mode == NetworkMode::Full,
            ApprovalTarget::Filesystem {
                path,
                right,
                excluded_paths,
                scope,
            } => {
                excluded_paths.is_empty()
                    && !self.require_files.iter().any(|(file, restricted)| {
                        // The grant cannot turn a required file into a directory.
                        if file == path {
                            return *scope != Some(FileScope::Point);
                        }
                        contains(file, path)
                            || (contains(path, file)
                                && (*scope != Some(FileScope::Subtree)
                                    || blocks_right(*restricted, *right)))
                    })
                    && rules_allow(&self.permissions, path, *right)
                    && !self.permissions.filesystem.rules.iter().any(|r| {
                        r.effect == RuleEffect::Deny
                            && contains(path, &r.path)
                            && rule_blocks(r, *right)
                    })
            }
            ApprovalTarget::Execution { .. } => false,
        }
    }
}

fn rule_blocks(rule: &FilesystemRule, right: FileRight) -> bool {
    rule.rights
        .iter()
        .any(|denied| blocks_right(*denied, right))
}

fn blocks_right(restricted: FileRight, requested: FileRight) -> bool {
    restricted == requested || restricted == FileRight::Read && requested == FileRight::Write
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
