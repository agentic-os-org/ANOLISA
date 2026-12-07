//! Install an ABI-specific filesystem ruleset and verify filesystem operations.

use std::error::Error;
use std::fs;
use std::io::{self, Write as _};
use std::path::Path;
use std::thread;

use landlock::{AccessFs, BitFlags, PathBeneath, RulesetCreatedAttr as _};
use rustix::fs::{Mode, OFlags};
use rustix::io::Errno;
use serde::Serialize;

use super::{apply_ruleset, create_ruleset, file_access_for_abi, probe_abi};
use crate::report::access_names;
use crate::{Installation, LandlockError, invalid};

const CONTENT: &[u8] = b"landlock probe\n";

/// Versioned JSON report for a Landlock kernel and filesystem probe.
#[derive(Debug, Serialize)]
pub struct ProbeReport {
    version: u8,
    operation: &'static str,
    kernel_abi: Option<i32>,
    installation: Installation,
    handled_access: Vec<&'static str>,
    verified_access: Vec<&'static str>,
    skipped_access: Vec<&'static str>,
    allowed_read: bool,
    blocked_read_errno: Option<i32>,
    error: Option<ProbeError>,
    #[serde(skip_serializing_if = "Option::is_none")]
    cleanup_error: Option<ProbeError>,
}

impl ProbeReport {
    /// Whether rule installation and the supported filesystem checks succeeded.
    pub fn succeeded(&self) -> bool {
        self.error.is_none()
    }
}

#[derive(Debug, Serialize)]
#[serde(rename_all = "snake_case")]
enum ProbeStage {
    AbiProbe,
    PrepareFiles,
    Worker,
    Installation,
    AllowedRead,
    BlockedRead,
    AllowedAccess,
    BlockedAccess,
    Cleanup,
}

#[derive(Debug, Serialize)]
struct ProbeError {
    stage: ProbeStage,
    #[serde(skip_serializing_if = "Option::is_none")]
    access: Option<&'static str>,
    #[serde(skip_serializing_if = "Option::is_none")]
    fixture_path: Option<String>,
    errno: Option<i32>,
    message: String,
}

impl ProbeError {
    fn new(stage: ProbeStage, error: impl Into<LandlockError>) -> Self {
        let error = error.into();
        let errno = match &error {
            LandlockError::Fs(error) => Some(error.raw_os_error()),
            LandlockError::Io(error) => error.raw_os_error(),
            _ => std::iter::successors(error.source(), |&source| source.source())
                .find_map(|source| source.downcast_ref::<io::Error>()?.raw_os_error()),
        };
        Self {
            stage,
            access: None,
            fixture_path: None,
            errno,
            message: error.to_string(),
        }
    }
}

/// Install the supported filesystem rights and verify selected operations on temporary files.
pub fn probe() -> ProbeReport {
    let mut report = ProbeReport {
        version: 1,
        operation: "probe",
        kernel_abi: None,
        installation: Installation::NotAttempted,
        handled_access: Vec::new(),
        verified_access: Vec::new(),
        skipped_access: Vec::new(),
        allowed_read: false,
        blocked_read_errno: None,
        error: None,
        cleanup_error: None,
    };
    report.error = run_probe(&mut report).err();
    report
}

fn run_probe(report: &mut ProbeReport) -> Result<(), ProbeError> {
    let abi = probe_abi().map_err(|error| ProbeError::new(ProbeStage::AbiProbe, error))?;
    report.kernel_abi = Some(abi);
    let handled = file_access_for_abi(abi);
    if !handled.contains(AccessFs::Truncate) {
        report.skipped_access.push("truncate");
    }
    let template = std::env::temp_dir().join("asc-landlock-probe-XXXXXX");
    let directory = nix::unistd::mkdtemp(&template)
        .map_err(io::Error::from)
        .map_err(|error| ProbeError::new(ProbeStage::PrepareFiles, error))?;
    // Landlock confines the worker and leaves the caller able to clean up the fixtures.
    let result = thread::scope(|scope| {
        let worker = thread::Builder::new()
            .spawn_scoped(scope, || verify_filesystem(&directory, handled, report))
            .map_err(|error| ProbeError::new(ProbeStage::Worker, error))?;
        worker
            .join()
            .map_err(|_| ProbeError::new(ProbeStage::Worker, invalid("probe worker panicked")))?
    });
    let cleanup = fs::remove_dir_all(&directory).map_err(|error| {
        let mut error = ProbeError::new(ProbeStage::Cleanup, error);
        error.fixture_path = Some(directory.to_string_lossy().into_owned());
        error
    });
    match (result, cleanup) {
        (Err(primary), Err(cleanup)) => {
            report.cleanup_error = Some(cleanup);
            Err(primary)
        }
        (result, cleanup) => result.and(cleanup),
    }
}

struct Check {
    right: AccessFs,
    name: &'static str,
    operation: fn(&Path) -> io::Result<()>,
}

impl Check {
    fn error(&self, stage: ProbeStage, error: impl Into<LandlockError>) -> ProbeError {
        let mut report = ProbeError::new(stage, error);
        report.access = Some(self.name);
        report
    }

    fn verify(&self, allowed_dir: &Path, blocked_dir: &Path) -> Result<i32, ProbeError> {
        let (allow_stage, block_stage) = if self.right == AccessFs::ReadFile {
            (ProbeStage::AllowedRead, ProbeStage::BlockedRead)
        } else {
            (ProbeStage::AllowedAccess, ProbeStage::BlockedAccess)
        };
        (self.operation)(&allowed_dir.join(self.name))
            .map_err(|error| self.error(allow_stage, error))?;
        match (self.operation)(&blocked_dir.join(self.name)) {
            Err(error) if error.raw_os_error() == Some(Errno::ACCESS.raw_os_error()) => {
                Ok(Errno::ACCESS.raw_os_error())
            }
            Err(error) => Err(self.error(block_stage, error)),
            Ok(()) => Err(self.error(block_stage, invalid("a blocked probe operation succeeded"))),
        }
    }
}

const CHECKS: [Check; 5] = [
    Check {
        right: AccessFs::ReadFile,
        name: "read_file",
        operation: read_contents,
    },
    Check {
        right: AccessFs::WriteFile,
        name: "write_file",
        operation: append_contents,
    },
    Check {
        right: AccessFs::MakeReg,
        name: "make_reg",
        operation: make_file,
    },
    Check {
        right: AccessFs::Truncate,
        name: "truncate",
        operation: truncate_file,
    },
    Check {
        right: AccessFs::RemoveFile,
        name: "remove_file",
        operation: |path| fs::remove_file(path),
    },
];

fn verify_filesystem(
    directory: &Path,
    handled: BitFlags<AccessFs>,
    report: &mut ProbeReport,
) -> Result<(), ProbeError> {
    let writable = directory.join("writable");
    let removable = directory.join("removable");
    let no_create = directory.join("no-create");
    for directory in [&writable, &removable, &no_create] {
        fs::create_dir(directory)
            .map_err(|error| ProbeError::new(ProbeStage::PrepareFiles, error))?;
        for check in CHECKS.iter().filter(|check| handled.contains(check.right)) {
            // Confirm the operation actually works before installing a policy.
            let baseline = directory.join("baseline");
            let fixture = directory.join(check.name);
            if check.right != AccessFs::MakeReg {
                fs::write(&baseline, CONTENT)
                    .and_then(|()| fs::write(fixture, CONTENT))
                    .map_err(|error| check.error(ProbeStage::PrepareFiles, error))?;
            }
            (check.operation)(&baseline)
                .map_err(|error| check.error(ProbeStage::PrepareFiles, error))?;
            if check.right != AccessFs::RemoveFile {
                fs::remove_file(&baseline)
                    .map_err(|error| check.error(ProbeStage::PrepareFiles, error))?;
            }
        }
    }

    if let Err(error) = install_test_ruleset(&writable, &removable, &no_create, handled) {
        report.installation = Installation::Failed;
        return Err(ProbeError::new(ProbeStage::Installation, error));
    }
    report.installation = Installation::Installed;
    report.handled_access = access_names(handled);

    for check in CHECKS.iter().filter(|check| handled.contains(check.right)) {
        // The writable directory does not grant removal, so write and delete
        // permissions are exercised independently on the same writable tree.
        let (allowed, blocked) = match check.right {
            AccessFs::RemoveFile => (&removable, &writable),
            AccessFs::MakeReg => (&writable, &no_create),
            _ => (&writable, &removable),
        };
        let result = check.verify(allowed, blocked);
        if check.right == AccessFs::ReadFile {
            report.allowed_read = !matches!(
                &result,
                Err(error) if matches!(error.stage, ProbeStage::AllowedRead)
            );
            report.blocked_read_errno = result.as_ref().ok().copied();
        }
        result?;
        report.verified_access.push(check.name);
    }
    Ok(())
}

fn read_contents(path: &Path) -> io::Result<()> {
    if fs::read(path)? != CONTENT {
        return Err(io::Error::other(
            "the probe file returned unexpected contents",
        ));
    }
    Ok(())
}

fn append_contents(path: &Path) -> io::Result<()> {
    fs::OpenOptions::new()
        .append(true)
        .open(path)?
        .write_all(CONTENT)
}

fn make_file(path: &Path) -> io::Result<()> {
    fs::OpenOptions::new()
        .write(true)
        .create_new(true)
        .open(path)?;
    Ok(())
}

fn truncate_file(path: &Path) -> io::Result<()> {
    // A path-based truncate isolates this right from write-open permissions.
    nix::unistd::truncate(path, 0).map_err(io::Error::from)
}

fn install_test_ruleset(
    writable: &Path,
    removable: &Path,
    no_create: &Path,
    handled: BitFlags<AccessFs>,
) -> Result<(), LandlockError> {
    let grants = [
        (
            writable,
            (AccessFs::ReadFile | AccessFs::WriteFile | AccessFs::MakeReg | AccessFs::Truncate)
                & handled,
        ),
        (removable, AccessFs::RemoveFile.into()),
        // A failed create must come from MAKE_REG rather than WRITE_FILE.
        (no_create, AccessFs::WriteFile.into()),
    ];
    let mut rules = create_ruleset(handled)?;
    for (directory, access) in grants {
        let descriptor =
            rustix::fs::open(directory, OFlags::PATH | OFlags::CLOEXEC, Mode::empty())?;
        rules = rules.add_rule(PathBeneath::new(descriptor, access))?;
    }
    apply_ruleset(rules)
}
