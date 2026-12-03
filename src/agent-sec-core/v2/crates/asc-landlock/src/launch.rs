//! Launch a program with a static Landlock file access policy.

mod descriptors;

#[cfg(test)]
mod tests;

use std::collections::BTreeMap;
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
    AccessFs, BitFlags, CompatLevel, Compatible as _, LandlockStatus, PathBeneath, RestrictSelf,
    Ruleset, RulesetAttr as _, RulesetCreated, RulesetCreatedAttr as _, RulesetStatus,
};
use rustix::fs::{self, FileType, Mode, OFlags, ResolveFlags};

use crate::report::{MINIMUM_ABI, access_names};
use crate::{
    Decision, DiagnosticKind, FailureStage, Installation, LandlockError, Mode as ProjectionMode,
    Operation, ProjectedRule, Report, invalid, projection,
};
pub use descriptors::open_status_pipe;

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
/// only when the caller accepts incomplete file policy enforcement.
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
    /// Cedar policy text or source envelope.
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
        let mut report = Report::new(Operation::Check, self.mode, handled_access());
        if let Err((stage, error)) = self.install(None, &mut report) {
            report.reject(stage, &error);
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
        let mut report = Report::new(Operation::Launch, self.mode, handled_access());
        let executable = match self.install(executable, &mut report) {
            Ok(executable) => executable,
            Err((stage, error)) => {
                report.reject(stage, &error);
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
        emit(&report)?;
        let error = Command::new(executable)
            .args(self.args)
            .arg0(self.program)
            .exec();
        report.reject(FailureStage::Exec, &error);
        emit(&report)?;
        Err(error.into())
    }

    fn install(
        &self,
        executable: Option<&Path>,
        report: &mut Report,
    ) -> Result<PathBuf, SetupError> {
        let abi = probe_abi();
        report.kernel_abi = abi.as_ref().ok().copied();
        let executable = executable
            .map_or_else(|| resolve_executable(self.program), Path::canonicalize)
            .map_err(|error| (FailureStage::Target, error.into()))?;
        let source = read_policy(self.policy_path)
            .and_then(cedar_source)
            .map_err(|error| (FailureStage::Policy, error))?;
        let plan = projection::compile(&source, &executable, rustix::process::geteuid().as_raw())
            .map_err(|error| (FailureStage::Policy, error))?;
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

        require_abi(abi.map_err(|error| (FailureStage::AbiProbe, error))?)
            .map_err(|error| (FailureStage::AbiProbe, error))?;

        verify_descriptors(report.operation).map_err(|error| (FailureStage::Descriptors, error))?;
        install_rules(plan.access, &mut report.projected).inspect_err(|error| {
            if error.0 == FailureStage::Installation {
                report.installation = Installation::Failed;
            }
        })?;
        report.installation = Installation::Installed;
        report.decision = Decision::Allow;
        Ok(executable)
    }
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
    // With no flags and no_new_privs disabled, apply only queries Landlock support.
    let status = RestrictSelf::default()
        .no_new_privs(false)
        .apply()
        .map_err(kernel_error)?;
    match status.landlock {
        LandlockStatus::Available {
            effective_abi,
            kernel_abi,
        } => Ok(kernel_abi.unwrap_or(effective_abi as i32)),
        LandlockStatus::NotEnabled => Err(kernel_error("Landlock LSM is disabled")),
        LandlockStatus::NotImplemented => Err(kernel_error("Landlock ABI query is unavailable")),
    }
}

fn require_abi(abi: i32) -> Result<(), LandlockError> {
    if abi < MINIMUM_ABI as i32 {
        return Err(kernel_error(format!(
            "kernel ABI {abi} is older than required ABI {}",
            MINIMUM_ABI as i32
        )));
    }
    Ok(())
}

fn handled_access() -> BitFlags<AccessFs> {
    AccessFs::ReadFile | AccessFs::ReadDir | AccessFs::from_write(MINIMUM_ABI)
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
    access: BTreeMap<crate::policy::Scope, BitFlags<AccessFs>>,
    projected: &mut [ProjectedRule],
) -> Result<(), SetupError> {
    let mut rules: RulesetCreated = Ruleset::default()
        .set_compatibility(CompatLevel::HardRequirement)
        .handle_access(handled_access())
        .and_then(Ruleset::create)
        .map_err(install_error)?;
    for (scope, access) in access {
        let (descriptor, kind) =
            open_grant(&scope.path).map_err(|error| (FailureStage::Policy, error))?;
        let access = match (scope.tree, kind) {
            (true, FileType::Directory) | (false, FileType::RegularFile) => access,
            (false, FileType::CharacterDevice) if scope.path == "/dev/null" => {
                let access = access & (AccessFs::ReadFile | AccessFs::WriteFile);
                if let Some(rule) = projected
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
            .map_err(install_error)?;
    }
    let status = rules.restrict_self().map_err(install_error)?;
    if status.ruleset != RulesetStatus::FullyEnforced {
        return Err(install_error("partial Landlock ruleset"));
    }
    Ok(())
}

fn install_error(message: impl std::fmt::Display) -> SetupError {
    (FailureStage::Installation, kernel_error(message))
}

fn read_policy(path: &Path) -> Result<String, LandlockError> {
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

fn open_grant(path: &str) -> Result<(OwnedFd, FileType), LandlockError> {
    let descriptor = fs::openat2(
        fs::CWD,
        path,
        OFlags::PATH | OFlags::CLOEXEC,
        Mode::empty(),
        ResolveFlags::NO_SYMLINKS,
    )
    .map_err(|error| invalid(format!("cannot pin Landlock path {path}: {error}")))?;
    let stat = fs::fstat(&descriptor)?;
    let kind = FileType::from_raw_mode(stat.st_mode);
    match kind {
        FileType::Directory | FileType::RegularFile => {}
        FileType::CharacterDevice if path == "/dev/null" => {}
        _ => return Err(invalid(format!("unexpected object type: {path}"))),
    }
    if kind != FileType::Directory && stat.st_nlink != 1 {
        return Err(invalid(format!("multiply linked file grant: {path}")));
    }
    Ok((descriptor, kind))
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
