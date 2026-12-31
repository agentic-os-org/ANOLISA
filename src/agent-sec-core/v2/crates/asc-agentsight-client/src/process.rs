//! Linux process identity resolution required by `AgentSight`.

use asc_policy_types::process_discovery::ProcessIdentity;
use std::fs;
use std::time::Instant;

/// Failure while resolving the PID-reuse-resistant process identity.
#[derive(Debug, Clone, Copy, PartialEq, Eq, thiserror::Error)]
pub enum ProcessIdentityError {
    /// `AgentSight` accepts only positive process IDs.
    #[error("invalid process id")]
    InvalidPid,
    /// `/proc` did not expose the process identity at request time.
    #[error("process identity unavailable")]
    Unavailable,
    /// The selected process no longer exists; replay must not select a new PID.
    #[error("process no longer exists")]
    Exited,
    /// `/proc/<pid>/stat` did not have the expected Linux format.
    #[error("malformed process identity")]
    Malformed,
}

/// Runtime resolver for `AgentSight`'s required `process_start_time` field.
pub trait ProcessIdentityResolver: Send + Sync {
    /// Reads Linux `/proc/<pid>/stat` field 22 in kernel clock ticks.
    ///
    /// # Errors
    /// Returns a stable local resolution category.
    fn process_start_time(&self, pid: i32) -> Result<u64, ProcessIdentityError>;

    /// Return parent PID and start ticks from one live stat record. Resolvers
    /// without an ancestry source cannot participate in diagnostic lookups.
    fn parent_and_start(&self, _pid: i32) -> Option<(u32, u64)> {
        None
    }

    /// Verify a live task in this thread group when Sight reports a worker's
    /// start ticks alongside the process ID. Missing evidence fails closed.
    fn has_live_thread(&self, _pid: u32, _start: u64, _deadline: Instant) -> bool {
        false
    }

    /// Host boot identity used to fence prepared requests across reboots.
    /// # Errors
    /// Returns a stable local resolution category.
    fn boot_id(&self) -> Result<String, ProcessIdentityError>;

    /// Reads the target PID namespace inode identity.
    /// # Errors
    /// Returns a stable local resolution category.
    fn pid_namespace(&self, pid: i32) -> Result<String, ProcessIdentityError>;
}

/// Linux `/proc` implementation of [`ProcessIdentityResolver`].
#[derive(Debug, Default, Clone, Copy)]
pub struct ProcProcessIdentityResolver;

impl ProcessIdentityResolver for ProcProcessIdentityResolver {
    fn process_start_time(&self, pid: i32) -> Result<u64, ProcessIdentityError> {
        if pid <= 0 {
            return Err(ProcessIdentityError::InvalidPid);
        }
        let stat = fs::read(format!("/proc/{pid}/stat")).map_err(|error| {
            if error.kind() == std::io::ErrorKind::NotFound {
                ProcessIdentityError::Exited
            } else {
                ProcessIdentityError::Unavailable
            }
        })?;
        parse_process_start_time(&stat)
    }

    fn parent_and_start(&self, pid: i32) -> Option<(u32, u64)> {
        if pid <= 0 {
            return None;
        }
        let stat = fs::read(format!("/proc/{pid}/stat")).ok()?;
        parse_parent_and_start(&stat)
    }

    fn has_live_thread(&self, pid: u32, start: u64, deadline: Instant) -> bool {
        let Ok(tasks) = fs::read_dir(format!("/proc/{pid}/task")) else {
            return false;
        };
        // A large thread pool must not exhaust the entire lookup budget.
        tasks
            .take(128)
            .take_while(|_| Instant::now() < deadline)
            .any(|entry| {
                entry
                    .ok()
                    .and_then(|task| fs::read(task.path().join("stat")).ok())
                    .and_then(|stat| parse_parent_and_start(&stat))
                    .is_some_and(|(_, ticks)| ticks == start)
            })
    }

    fn pid_namespace(&self, pid: i32) -> Result<String, ProcessIdentityError> {
        if pid <= 0 {
            return Err(ProcessIdentityError::InvalidPid);
        }
        fs::read_link(format!("/proc/{pid}/ns/pid"))
            .map(|path| path.to_string_lossy().into_owned())
            .map_err(|error| {
                if error.kind() == std::io::ErrorKind::NotFound {
                    ProcessIdentityError::Exited
                } else {
                    ProcessIdentityError::Unavailable
                }
            })
    }

    fn boot_id(&self) -> Result<String, ProcessIdentityError> {
        let value = fs::read_to_string("/proc/sys/kernel/random/boot_id")
            .map_err(|_| ProcessIdentityError::Unavailable)?;
        let id =
            uuid::Uuid::parse_str(value.trim()).map_err(|_| ProcessIdentityError::Malformed)?;
        if id.is_nil() {
            return Err(ProcessIdentityError::Malformed);
        }
        Ok(id.to_string())
    }
}

/// Read a bounded, live prefix from the supplied process toward PID 1.
/// Never cross a namespace boundary or treat an unreadable parent as a match.
#[must_use]
pub(crate) fn process_lineage(
    resolver: &dyn ProcessIdentityResolver,
    expected: &ProcessIdentity,
) -> Option<Vec<ProcessIdentity>> {
    let current = i32::try_from(std::process::id()).ok()?;
    if resolver.pid_namespace(current).ok()? != expected.pid_namespace
        || resolver.boot_id().ok()? != expected.boot_id
    {
        return None;
    }
    let mut chain = Vec::new();
    let mut pid = expected.pid;
    while pid != 0 && chain.len() < 128 {
        let Ok(id) = i32::try_from(pid) else {
            return None;
        };
        if resolver.pid_namespace(id).ok().as_ref() != Some(&expected.pid_namespace) {
            break;
        }
        let Some((parent, start_time)) = resolver.parent_and_start(id) else {
            break;
        };
        if chain.iter().any(|p: &ProcessIdentity| p.pid == pid) {
            return None;
        }
        chain.push(ProcessIdentity {
            pid,
            start_time,
            ..expected.clone()
        });
        pid = parent;
    }
    (chain.first() == Some(expected)).then_some(chain)
}

fn parse_parent_and_start(stat: &[u8]) -> Option<(u32, u64)> {
    let mut fields = stat_fields(stat).ok()?.split_ascii_whitespace();
    if matches!(fields.next()?, "Z" | "X" | "x") {
        return None;
    }
    Some((
        fields.next()?.parse().ok()?,
        parse_process_start_time(stat).ok()?,
    ))
}

fn stat_fields(stat: &[u8]) -> Result<&str, ProcessIdentityError> {
    // Linux comm may contain ')' and arbitrary bytes, including truncated UTF-8.
    // Only the fields following the last ')' are text we need to decode.
    let command_end = stat
        .iter()
        .rposition(|&b| b == b')')
        .ok_or(ProcessIdentityError::Malformed)?;
    if !stat[..command_end].contains(&b'(') {
        return Err(ProcessIdentityError::Malformed);
    }
    std::str::from_utf8(&stat[command_end + 1..]).map_err(|_| ProcessIdentityError::Malformed)
}

fn parse_process_start_time(stat: &[u8]) -> Result<u64, ProcessIdentityError> {
    let start_time = stat_fields(stat)?
        .split_ascii_whitespace()
        .nth(19)
        .ok_or(ProcessIdentityError::Malformed)?
        .parse::<u64>()
        .map_err(|_| ProcessIdentityError::Malformed)?;
    if start_time == 0 {
        return Err(ProcessIdentityError::Malformed);
    }
    Ok(start_time)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[cfg(target_os = "linux")]
    #[test]
    fn production_resolver_reads_current_process_and_boot_identity() {
        let pid = i32::try_from(std::process::id()).unwrap();
        assert!(ProcProcessIdentityResolver.process_start_time(pid).unwrap() > 0);
        let boot = ProcProcessIdentityResolver.boot_id().unwrap();
        assert!(!uuid::Uuid::parse_str(&boot).unwrap().is_nil());
    }

    #[test]
    fn parser_uses_field_22_after_a_command_containing_spaces_and_parentheses() {
        let stat =
            "42 (agent worker (one)) S 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15 16 17 18 987654 20";
        assert_eq!(parse_parent_and_start(stat.as_bytes()), Some((1, 987_654)));
        assert_eq!(
            parse_parent_and_start(stat.replace(" S ", " Z ").as_bytes()),
            None
        );
    }

    #[test]
    fn parser_rejects_missing_and_zero_start_times() {
        assert_eq!(
            parse_process_start_time(b"42 agent S 1 2").unwrap_err(),
            ProcessIdentityError::Malformed
        );
        let stat = b"42 (agent) S 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15 16 17 18 0";
        assert_eq!(
            parse_process_start_time(stat).unwrap_err(),
            ProcessIdentityError::Malformed
        );
    }
}
