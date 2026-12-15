//! Extra grants are capabilities in their own right, even when unused by the shell.

use super::{TaskScope, limits::Access};
use crate::Request;
use asc_daemon_protocol::authorization::{ApprovalTarget, FileRight, OsPermissionSet, RuleEffect};
use serde::{Deserialize, Serialize};
use std::path::Path;

#[derive(Clone, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub(super) struct Check {
    index: usize,
    authorized: bool,
    necessary: bool,
}

pub(super) fn complete(checks: &[Check], count: usize) -> bool {
    checks.len() == count
        && checks
            .iter()
            .enumerate()
            .all(|(index, check)| check.index == index && check.authorized && check.necessary)
}

impl TaskScope {
    pub(crate) fn permits(&self, request: &Request<'_>) -> bool {
        let spec = &request.plan.spec;
        let cwd = Path::new(&spec.launch.cwd);
        for rule in &spec.permissions.filesystem.rules {
            if rule.effect == RuleEffect::Allow
                && self.prohibits(
                    cwd,
                    Path::new(&rule.path),
                    rule.rights.contains(&FileRight::Write),
                )
            {
                return false;
            }
        }
        for target in request.additional {
            match target {
                ApprovalTarget::Network => {}
                ApprovalTarget::Filesystem {
                    path,
                    right,
                    excluded_paths,
                    ..
                } => {
                    if !excluded_paths.is_empty()
                        || !self.permits_extra(cwd, path, *right, request.requested)
                    {
                        return false;
                    }
                }
                ApprovalTarget::Execution { .. } => return false,
            }
        }
        true
    }

    fn prohibits(&self, cwd: &Path, path: &Path, write: bool) -> bool {
        self.paths.iter().any(|resource| {
            let blocked = cwd.join(&resource.path);
            (resource.access == Access::NoRead || write && resource.access == Access::NoWrite)
                && (path.starts_with(&blocked) || blocked.starts_with(path))
        })
    }

    fn permits_extra(
        &self,
        cwd: &Path,
        path: &str,
        right: FileRight,
        original: &OsPermissionSet,
    ) -> bool {
        let target = Path::new(path);
        let write = right == FileRight::Write;
        if self.prohibits(cwd, target, write) || !target.starts_with(cwd) {
            return false;
        }
        // Even a redundant request must pass all per-target action checks.
        // Newly added files need independent, affirmative task-only evidence.
        if original.filesystem.rules.iter().any(|r| {
            r.effect == RuleEffect::Allow
                && r.path == path
                && (r.rights.contains(&right) || r.rights.contains(&FileRight::Write))
        }) && !original.filesystem.rules.iter().any(|r| {
            r.effect == RuleEffect::Deny
                && (r.covers_path(path, true) || Path::new(&r.path).starts_with(target))
        }) {
            return true;
        }
        self.paths.iter().any(|r| {
            (r.access == Access::Write || !write && r.access == Access::Read)
                && cwd.join(&r.path) == target
        })
    }
}
