//! Launch a program with a static Landlock file access policy.

mod descriptors;
mod probe;

#[cfg(test)]
mod tests;

use std::collections::{BTreeMap, BTreeSet};
use std::convert::Infallible;
use std::ffi::{OsStr, OsString};
use std::fs::File;
use std::io::{self, IsTerminal as _, Read as _};
use std::os::fd::{AsFd, OwnedFd};
use std::os::unix::fs::PermissionsExt as _;
use std::os::unix::process::CommandExt as _;
use std::path::{Path, PathBuf};
use std::process::Command;

use asc_policy_types::authoring::PolicySource;
use asc_policy_types::cedar::CedarPolicySource;
use landlock::{
    ABI, AccessFs, BitFlags, CompatLevel, Compatible as _, LandlockStatus, PathBeneath,
    RestrictSelf, Ruleset, RulesetAttr as _, RulesetCreated, RulesetCreatedAttr as _,
    RulesetStatus,
};
use rustix::fs::{self, FileType, Mode, OFlags, ResolveFlags};

use crate::report::access_names;
use crate::{
    Decision, Diagnostic, DiagnosticKind, FailureStage, Installation, KernelLimitation,
    LandlockError, Mode as ProjectionMode, Operation, ProjectedRule, Report, invalid, projection,
};
pub use descriptors::open_status_pipe;
pub use probe::{ProbeReport, probe};

const MAX_POLICY_BYTES: u64 = 4 * 1024 * 1024;

/// Install a file access policy and replace the current process with the target.
///
/// The input accepts Cedar text or a Cedar source envelope. The launcher
/// projects it onto static filesystem rules. Call from a single-threaded
/// launcher with the target's inherited standard I/O and an executable path.
///
/// # Errors
/// Rejects invalid input, unenforced file restrictions, invalid grant paths,
/// and incomplete kernel enforcement. If exec fails after enforcement, the
/// calling thread remains restricted and should exit.
pub fn exec(
    policy_path: &Path,
    executable: &Path,
    argv0: &OsStr,
    args: &[OsString],
) -> Result<Infallible, LandlockError> {
    Launch {
        policy_path,
        program: argv0,
        args,
        mode: ProjectionMode::Strict,
    }
    .exec_impl(Some(executable), |_| Ok(()))
}

/// Install the usable file rules and report unenforced restrictions on stderr.
///
/// Ordinary read grants can survive a conflicting descendant deny. Write and
/// approval-related conflicts still narrow the corresponding grants. Use this
/// only when the caller accepts incomplete file policy enforcement. Grants
/// through symbolic links and unsupported character device grants are skipped.
///
/// # Errors
/// Rejects invalid input, a policy without applicable file rules, invalid
/// grant paths, and incomplete kernel enforcement. If exec fails after
/// enforcement, the calling thread remains restricted and should exit.
pub fn exec_best_effort(
    policy_path: &Path,
    executable: &Path,
    argv0: &OsStr,
    args: &[OsString],
) -> Result<Infallible, LandlockError> {
    Launch {
        policy_path,
        program: argv0,
        args,
        mode: ProjectionMode::BestEffort,
    }
    .exec_impl(Some(executable), |_| Ok(()))
}

/// Standalone Landlock invocation prepared in a short-lived launcher process.
pub struct Launch<'a> {
    /// File path, inline Cedar policy text or inline source envelope.
    pub policy_path: &'a Path,
    /// Executable path or name to resolve on PATH.
    pub program: &'a OsStr,
    /// Arguments passed verbatim after `argv[0]`.
    pub args: &'a [OsString],
    /// Whether incomplete Cedar file projection is acceptable.
    pub mode: ProjectionMode,
}

type SetupError = (FailureStage, LandlockError);

impl Launch<'_> {
    /// Rehearse preparation and rule installation without executing the target.
    ///
    /// Call only in a short-lived launcher. A successful check irreversibly
    /// restricts the calling thread. Target stdio is validated at real exec time
    /// so the check's JSON can be redirected to a regular file.
    pub fn check(&self) -> Report {
        let mut report = Report::new(Operation::Check, self.mode);
        if let Err((stage, error)) = self.install(None, &mut report) {
            self.reject_setup(&mut report, stage, &error);
        }
        report
    }

    /// Install and report the selected rules before replacing this process.
    ///
    /// The callback runs in the launcher. It receives either a rejection or
    /// the installed state before exec, followed by an additional rejection
    /// if exec itself fails. It should write to an already opened status pipe
    /// without creating inheritable descriptors.
    ///
    /// # Errors
    /// Returns errors from preparation, installation, reporting, or exec.
    /// The calling thread remains restricted after successful installation.
    pub fn exec(
        &self,
        report: impl FnMut(&Report) -> io::Result<()>,
    ) -> Result<Infallible, LandlockError> {
        self.exec_impl(None, report)
    }

    fn exec_impl(
        &self,
        executable: Option<&Path>,
        mut emit: impl FnMut(&Report) -> io::Result<()>,
    ) -> Result<Infallible, LandlockError> {
        let mut report = Report::new(Operation::Launch, self.mode);
        let (executable, forbid) = match self.install(executable, &mut report) {
            Ok(executable) => executable,
            Err((stage, error)) => {
                self.reject_setup(&mut report, stage, &error);
                emit(&report)?;
                return Err(error);
            }
        };
        for diagnostic in &report.diagnostics {
            if !matches!(
                diagnostic.kind,
                DiagnosticKind::Mapped | DiagnosticKind::NotApplicable
            ) {
                eprintln!("Landlock file projection: {diagnostic}");
            }
        }
        for limitation in &report.kernel_limitations {
            if *limitation != KernelLimitation::DeviceIoctlUnrestricted {
                eprintln!("Landlock kernel limitation: {limitation}");
            }
        }
        emit(&report)?;
        let error = Command::new(&executable)
            .args(self.args)
            .arg0(self.program)
            .exec();
        let message = exec_message(&executable, &error, &report, forbid.as_deref());
        report.reject(FailureStage::Exec, &message);
        emit(&report)?;
        Err(error.into())
    }

    fn reject_setup(&self, report: &mut Report, stage: FailureStage, error: &LandlockError) {
        let context = match stage {
            FailureStage::Target | FailureStage::Exec => format!(
                "Cannot start {}. Check the path and permissions",
                self.program.to_string_lossy().escape_debug()
            ),
            FailureStage::Policy => {
                let policy = if self.policy_path.to_str().is_some_and(inline_policy) {
                    "inline Cedar policy".to_owned()
                } else {
                    format!(
                        "policy {}",
                        self.policy_path.to_string_lossy().escape_debug()
                    )
                };
                format!("Cannot apply {policy}. Check the Cedar rules and grant paths")
            }
            FailureStage::AbiProbe => "Cannot use the kernel ABI. Check Landlock support".into(),
            FailureStage::Descriptors => "Cannot secure inherited file descriptors".into(),
            FailureStage::Installation => {
                "Cannot install the filesystem rules. Check kernel support".into()
            }
        };
        report.reject(stage, &format_args!("[Landlock] {context}: {error}"));
    }

    fn install(
        &self,
        executable: Option<&Path>,
        report: &mut Report,
    ) -> Result<(PathBuf, Option<String>), SetupError> {
        let abi = probe_abi();
        report.kernel_abi = abi.as_ref().ok().copied();
        let handled = file_access_for_abi(report.kernel_abi.unwrap_or(3));
        if let Some(abi) = report.kernel_abi {
            report.handled_access = access_names(handled & !AccessFs::Execute);
            report.kernel_limitations = kernel_limitations(abi);
        }
        let executable = executable
            .map_or_else(|| resolve_executable(self.program), Path::canonicalize)
            .map_err(|error| (FailureStage::Target, error.into()))?;
        let source = read_policy(self.policy_path)
            .and_then(cedar_source)
            .map_err(|error| (FailureStage::Policy, error))?;
        let plan = projection::compile(
            &source,
            &executable,
            rustix::process::geteuid().as_raw(),
            handled,
        )
        .map_err(|error| (FailureStage::Policy, error))?;
        // Only policies without applicable execution statements retain ambient execution.
        let handled = if plan.handles_execution {
            if report.kernel_abi.is_some() {
                report.handled_access = access_names(handled);
            }
            handled
        } else {
            handled & !AccessFs::Execute
        };
        report.projected = plan
            .access
            .iter()
            .map(|(scope, access)| ProjectedRule {
                path: scope.path.clone(),
                recursive: scope.tree,
                access: access_names(*access),
            })
            .collect();
        report.diagnostics = plan.diagnostics;
        validate_projection(plan.has_applicable_rules, report)
            .map_err(|error| (FailureStage::Policy, error))?;

        require_abi(
            abi.map_err(|error| (FailureStage::AbiProbe, error))?,
            report.minimum_abi,
        )
        .map_err(|error| (FailureStage::AbiProbe, error))?;

        verify_descriptors(report.operation).map_err(|error| (FailureStage::Descriptors, error))?;
        install_rules(handled, plan.access, &plan.grant_ids, report).inspect_err(|error| {
            if error.0 == FailureStage::Installation {
                report.installation = Installation::Failed;
            }
        })?;
        report.installation = Installation::Installed;
        report.decision = Decision::Allow;
        Ok((executable, plan.exec_forbid))
    }
}

fn exec_message(
    executable: &Path,
    error: &io::Error,
    report: &Report,
    forbid: Option<&str>,
) -> String {
    let target = executable.to_string_lossy();
    let mut message = format!(
        "[Landlock] Cannot execute {}: {error}.",
        target.escape_debug()
    );
    // An interpreter, mount or ordinary file permissions can also cause EACCES.
    if error.kind() == io::ErrorKind::PermissionDenied
        && report.handled_access.contains(&"execute")
        && !report.projected.iter().any(|grant| {
            grant.access.contains(&"execute")
                && (executable == Path::new(&grant.path)
                    || (grant.recursive && executable.starts_with(&grant.path)))
        })
    {
        if let Some(reason) = forbid {
            message.push_str(" Cedar explicitly forbids file.exec.");
            if !reason.is_empty() {
                message.push(' ');
                message.push_str(reason);
            }
        } else {
            message.push_str(
                " No effective file.exec grant covers this path. Use an authorized executable.",
            );
        }
    } else {
        message.push_str(" Check the executable, interpreter and file permissions.");
    }
    message
}

fn validate_projection(has_applicable_rules: bool, report: &Report) -> Result<(), LandlockError> {
    if !has_applicable_rules {
        let mut message = String::from("the policy has no applicable Landlock file rules");
        for diagnostic in &report.diagnostics {
            message.push('\n');
            message.push_str(&diagnostic.to_string());
        }
        return Err(invalid(message));
    }
    if report.mode == ProjectionMode::Strict {
        let missing = report
            .diagnostics
            .iter()
            .filter(|diagnostic| diagnostic.kind == DiagnosticKind::Unenforced)
            .map(ToString::to_string)
            .collect::<Vec<_>>();
        if !missing.is_empty() {
            return Err(LandlockError::UnenforcedRestrictions(missing.join("\n")));
        }
    }
    Ok(())
}

fn resolve_executable(program: &OsStr) -> io::Result<PathBuf> {
    let path = Path::new(program);
    if program.as_encoded_bytes().contains(&b'/') {
        let path = path.canonicalize()?;
        if !is_executable(&path) {
            return Err(io::Error::other("launch target is not an executable file"));
        }
        return Ok(path);
    }
    let search_path = std::env::var_os("PATH").unwrap_or_default();
    std::env::split_paths(&search_path)
        .map(|directory| directory.join(path))
        .find(|candidate| is_executable(candidate))
        .ok_or_else(|| io::Error::new(io::ErrorKind::NotFound, "launch executable is not on PATH"))?
        .canonicalize()
}

fn is_executable(path: &Path) -> bool {
    path.metadata()
        .is_ok_and(|metadata| metadata.is_file() && metadata.permissions().mode() & 0o111 != 0)
}

fn probe_abi() -> Result<i32, LandlockError> {
    // The constructor queries the ABI. Keep errno from that call because
    // landlock maps errors other than EOPNOTSUPP to NotImplemented.
    let query = RestrictSelf::default();
    let query_error = io::Error::last_os_error();
    // With no flags and no_new_privs disabled, apply only returns that status.
    let status = query.no_new_privs(false).apply()?;
    match status.landlock {
        LandlockStatus::Available {
            effective_abi,
            kernel_abi,
        } => Ok(kernel_abi.unwrap_or(effective_abi as i32)),
        LandlockStatus::NotEnabled => Err(LandlockError::AbiQuery {
            message: "Landlock LSM is disabled",
            source: query_error,
        }),
        LandlockStatus::NotImplemented => Err(LandlockError::AbiQuery {
            message: "Landlock ABI query is unavailable",
            source: query_error,
        }),
    }
}

fn require_abi(abi: i32, minimum_abi: i32) -> Result<(), LandlockError> {
    if abi < minimum_abi {
        return Err(kernel_error(format!(
            "kernel ABI {abi} is older than required ABI {minimum_abi}"
        )));
    }
    Ok(())
}

pub(super) fn file_access_for_abi(abi: i32) -> BitFlags<AccessFs> {
    let filesystem_abi = match abi {
        ..=0 => return BitFlags::empty(),
        1 => ABI::V1,
        2 => ABI::V2,
        // ABI 4 adds only TCP port controls, so its filesystem rights match ABI 3.
        3 | 4 => ABI::V3,
        // ABI 5 adds device ioctl. Later rights such as pathname Unix socket
        // controls are outside this PEP's file access policy.
        _ => ABI::V5,
    };
    AccessFs::Execute
        | AccessFs::ReadFile
        | AccessFs::ReadDir
        | AccessFs::from_write(filesystem_abi)
}

fn kernel_limitations(abi: i32) -> Vec<KernelLimitation> {
    [
        (2, KernelLimitation::CrossDirectoryReparentingDenied),
        (3, KernelLimitation::TruncateUnrestricted),
        (5, KernelLimitation::DeviceIoctlUnrestricted),
    ]
    .into_iter()
    .filter_map(|(minimum, limitation)| (abi < minimum).then_some(limitation))
    .collect()
}

fn verify_descriptors(operation: Operation) -> Result<(), LandlockError> {
    if operation == Operation::Launch {
        validate_stdio(io::stdin().as_fd(), io::stdin().is_terminal())?;
        validate_stdio(io::stdout().as_fd(), io::stdout().is_terminal())?;
        validate_stdio(io::stderr().as_fd(), io::stderr().is_terminal())?;
    }
    descriptors::verify_close_on_exec()
        .map_err(|error| invalid(format!("cannot secure inherited file descriptors: {error}")))
}

fn install_rules(
    handled: BitFlags<AccessFs>,
    access: BTreeMap<crate::policy::Scope, BitFlags<AccessFs>>,
    grant_ids: &BTreeMap<crate::policy::Scope, BTreeSet<String>>,
    report: &mut Report,
) -> Result<(), SetupError> {
    let mut rules = create_ruleset(handled).map_err(|error| (FailureStage::Installation, error))?;
    for (scope, access) in access {
        let grant =
            open_grant(&scope.path, report.mode).map_err(|error| (FailureStage::Policy, error))?;
        let (descriptor, kind) = match grant {
            Grant::Pinned(descriptor, kind) => (descriptor, kind),
            Grant::Skipped(reason) => {
                report
                    .projected
                    .retain(|rule| rule.path != scope.path || rule.recursive != scope.tree);
                for label in grant_ids.get(&scope).into_iter().flatten() {
                    report.diagnostics.push(Diagnostic::new(
                        DiagnosticKind::SkippedGrant,
                        label,
                        format!("skipped grant at {}: {reason}", scope.path),
                    ));
                }
                continue;
            }
        };
        let access = match (scope.tree, kind) {
            (true, FileType::Directory) | (false, FileType::RegularFile) => access,
            (false, FileType::CharacterDevice) if scope.path == "/dev/null" => {
                let access =
                    access & (AccessFs::ReadFile | AccessFs::WriteFile | AccessFs::IoctlDev);
                if let Some(rule) = report
                    .projected
                    .iter_mut()
                    .find(|rule| rule.path == scope.path && !rule.recursive)
                {
                    rule.access = access_names(access);
                }
                access
            }
            _ => {
                return Err((
                    FailureStage::Policy,
                    invalid(format!("unexpected object type: {}", scope.path)),
                ));
            }
        };
        rules = rules
            .add_rule(PathBeneath::new(descriptor, access))
            .map_err(|error| (FailureStage::Installation, error.into()))?;
    }
    apply_ruleset(rules).map_err(|error| (FailureStage::Installation, error))
}

fn create_ruleset(handled: BitFlags<AccessFs>) -> Result<RulesetCreated, LandlockError> {
    Ok(Ruleset::default()
        .set_compatibility(CompatLevel::HardRequirement)
        .handle_access(handled)?
        .create()?)
}

fn apply_ruleset(rules: RulesetCreated) -> Result<(), LandlockError> {
    if rules.restrict_self()?.ruleset != RulesetStatus::FullyEnforced {
        return Err(kernel_error("partial Landlock ruleset"));
    }
    Ok(())
}

// Decide before opening anything: a file in the working directory named
// after an inline statement must never override the caller's policy.
fn inline_policy(input: &str) -> bool {
    let mut start = input.trim_start();
    while let Some(comment) = start.strip_prefix("//") {
        let Some((_, rest)) = comment.split_once('\n') else {
            return false;
        };
        start = rest.trim_start();
    }
    start.starts_with('{')
        || (start.starts_with('@') && start.contains('('))
        || ["permit", "forbid"].iter().any(|keyword| {
            start.strip_prefix(keyword).is_some_and(|tail| {
                let tail = tail.trim_start();
                tail.starts_with('(') || tail.starts_with("//")
            })
        })
}

fn read_policy(path: &Path) -> Result<String, LandlockError> {
    if let Some(input) = path.to_str().filter(|text| inline_policy(text)) {
        if input.len() as u64 > MAX_POLICY_BYTES {
            return Err(invalid("the inline policy exceeds 4 MiB"));
        }
        return Ok(input.to_owned());
    }
    let mut text = String::new();
    let size = File::open(path)?
        .take(MAX_POLICY_BYTES + 1)
        .read_to_string(&mut text)?;
    if u64::try_from(size).unwrap_or(u64::MAX) > MAX_POLICY_BYTES {
        return Err(invalid("the policy file exceeds 4 MiB"));
    }
    Ok(text)
}

fn cedar_source(text: String) -> Result<CedarPolicySource, LandlockError> {
    if text.trim_start().starts_with('{') {
        match serde_json::from_str(&text)? {
            PolicySource::Cedar(source) => return Ok(source),
            PolicySource::SecCore(_) => return Err(invalid("expected a Cedar policy envelope")),
        }
    }
    Ok(CedarPolicySource {
        schema: asc_policy_cedar::schema::embedded_reference(),
        text,
    })
}

enum Grant {
    Pinned(OwnedFd, FileType),
    Skipped(&'static str),
}

fn open_grant(path: &str, mode: ProjectionMode) -> Result<Grant, LandlockError> {
    let descriptor = match fs::openat2(
        fs::CWD,
        path,
        OFlags::PATH | OFlags::CLOEXEC,
        Mode::empty(),
        ResolveFlags::NO_SYMLINKS,
    ) {
        Ok(descriptor) => descriptor,
        // Never retry with a weaker resolver. Withholding this allowance
        // leaves the handled rights under the ruleset's default denial.
        Err(rustix::io::Errno::LOOP) if mode == ProjectionMode::BestEffort => {
            return Ok(Grant::Skipped("path contains a symbolic link"));
        }
        Err(error) => return Err(invalid(format!("cannot pin Landlock path {path}: {error}"))),
    };
    let stat = fs::fstat(&descriptor)?;
    let kind = FileType::from_raw_mode(stat.st_mode);
    match kind {
        FileType::Directory | FileType::RegularFile => {}
        FileType::CharacterDevice if path == "/dev/null" => {}
        FileType::CharacterDevice if mode == ProjectionMode::BestEffort && stat.st_nlink == 1 => {
            return Ok(Grant::Skipped("unsupported character device"));
        }
        _ => return Err(invalid(format!("unexpected object type: {path}"))),
    }
    if kind != FileType::Directory && stat.st_nlink != 1 {
        return Err(invalid(format!("multiply linked file grant: {path}")));
    }
    Ok(Grant::Pinned(descriptor, kind))
}

fn validate_stdio(fd: impl AsFd, terminal: bool) -> Result<(), LandlockError> {
    let stat = fs::fstat(fd)?;
    match FileType::from_raw_mode(stat.st_mode) {
        FileType::Fifo | FileType::Socket => return Ok(()),
        FileType::CharacterDevice => {
            let null = fs::stat("/dev/null")?;
            if terminal || (stat.st_dev, stat.st_ino) == (null.st_dev, null.st_ino) {
                return Ok(());
            }
        }
        _ => {}
    }
    Err(invalid(
        "standard I/O must use a terminal, /dev/null, pipe, or socket",
    ))
}

fn kernel_error(message: impl std::fmt::Display) -> LandlockError {
    LandlockError::Kernel(message.to_string())
}
