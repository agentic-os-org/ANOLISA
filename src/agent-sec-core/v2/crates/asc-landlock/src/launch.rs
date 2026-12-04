//! Launch a program with a static Landlock file access policy.

mod descriptors;

#[cfg(test)]
mod tests;

use std::convert::Infallible;
use std::ffi::{OsStr, OsString};
use std::fs::File;
use std::io::{self, IsTerminal as _, Read as _};
use std::os::fd::{AsFd, OwnedFd};
use std::os::unix::process::CommandExt as _;
use std::path::Path;
use std::process::Command;

use asc_policy_types::authoring::PolicySource;
use asc_policy_types::cedar::CedarPolicySource;
use landlock::{
    ABI, AccessFs, BitFlags, CompatLevel, Compatible as _, PathBeneath, Ruleset, RulesetAttr as _,
    RulesetCreated, RulesetCreatedAttr as _, RulesetStatus,
};
use rustix::fs::{self, FileType, Mode, OFlags, ResolveFlags};

use crate::{LandlockError, invalid, projection};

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
    exec_with_projection(policy_path, executable, argv0, args, false)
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
    exec_with_projection(policy_path, executable, argv0, args, true)
}

fn exec_with_projection(
    policy_path: &Path,
    executable: &Path,
    argv0: &OsStr,
    args: &[OsString],
    best_effort: bool,
) -> Result<Infallible, LandlockError> {
    let source = cedar_source(read_policy(policy_path)?)?;
    let executable = executable.canonicalize()?;
    let (rules, diagnostics) = prepare_file_projection(&source, &executable, best_effort)?;
    enforce(rules)?;
    for diagnostic in diagnostics {
        eprintln!("Landlock file projection: {diagnostic}");
    }
    Err(Command::new(executable)
        .args(args)
        .arg0(argv0)
        .exec()
        .into())
}

fn prepare_file_projection(
    source: &CedarPolicySource,
    executable: &Path,
    best_effort: bool,
) -> Result<(RulesetCreated, Vec<String>), LandlockError> {
    let projection::Plan {
        access,
        mut diagnostics,
        unenforced_restrictions,
    } = projection::compile(source, executable, rustix::process::geteuid().as_raw())?;
    if !best_effort && !unenforced_restrictions.is_empty() {
        return Err(LandlockError::UnenforcedRestrictions(
            unenforced_restrictions.join("\n"),
        ));
    }
    diagnostics.extend(unenforced_restrictions);
    let handled = AccessFs::ReadFile | AccessFs::ReadDir | AccessFs::from_write(ABI::V3);
    let mut rules = strict_ruleset(handled)?;
    for (scope, access) in access {
        let (descriptor, kind) = open_grant(&scope.path)?;
        let access = match (scope.tree, kind) {
            (true, FileType::Directory) | (false, FileType::RegularFile) => access,
            (false, FileType::CharacterDevice) if scope.path == "/dev/null" => {
                access & (AccessFs::ReadFile | AccessFs::WriteFile)
            }
            _ => return Err(invalid(format!("unexpected object type: {}", scope.path))),
        };
        rules = rules
            .add_rule(PathBeneath::new(descriptor, access))
            .map_err(kernel_error)?;
    }
    Ok((rules, diagnostics))
}

fn strict_ruleset(access: BitFlags<AccessFs>) -> Result<RulesetCreated, LandlockError> {
    Ruleset::default()
        .set_compatibility(CompatLevel::HardRequirement)
        .handle_access(access)
        .map_err(kernel_error)?
        .create()
        .map_err(kernel_error)
}

fn enforce(rules: RulesetCreated) -> Result<(), LandlockError> {
    validate_stdio(io::stdin().as_fd(), io::stdin().is_terminal())?;
    validate_stdio(io::stdout().as_fd(), io::stdout().is_terminal())?;
    validate_stdio(io::stderr().as_fd(), io::stderr().is_terminal())?;
    descriptors::verify_close_on_exec()
        .map_err(|error| invalid(format!("cannot secure inherited file descriptors: {error}")))?;
    let status = rules.restrict_self().map_err(kernel_error)?;
    if status.ruleset != RulesetStatus::FullyEnforced {
        return Err(kernel_error("partial Landlock ruleset"));
    }
    Ok(())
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
