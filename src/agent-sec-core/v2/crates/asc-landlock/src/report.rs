//! Facts reported by the standalone launcher before it runs the target.

use std::fmt;

use landlock::{AccessFs, BitFlags};
use serde::Serialize;

pub(super) const MINIMUM_ABI: i32 = 1;
pub(super) const STRICT_MINIMUM_ABI: i32 = 3;

/// Policy completeness required by the caller.
#[derive(Clone, Copy, Debug, Default, Serialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
pub enum Mode {
    /// Reject unprojectable Cedar file restrictions and execution statements.
    #[default]
    Strict,
    /// Accept and report incomplete Cedar projection and older kernel limits.
    BestEffort,
}

/// Whether the launcher rehearses or runs the target.
#[derive(Clone, Copy, Debug, Serialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
pub enum Operation {
    /// Rehearse installation and exit before executing the target.
    Check,
    /// Install the rules before executing the target.
    Launch,
}

/// Launcher decision at the time the report was emitted.
#[derive(Clone, Copy, Debug, Serialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
pub enum Decision {
    /// Preparation, installation, or exec failed.
    Reject,
    /// Selected rules were installed. No target exec has been confirmed.
    Allow,
}

/// Whether the selected file rules were installed on the launcher.
#[derive(Clone, Copy, Debug, Serialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
pub enum Installation {
    /// An earlier check prevented installation.
    NotAttempted,
    /// Creating, populating, or applying the selected ruleset failed.
    Failed,
    /// The kernel confirmed complete installation of the selected ruleset.
    Installed,
}

/// Filesystem differences caused by the host ABI.
#[derive(Clone, Copy, Debug, Serialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
pub enum KernelLimitation {
    /// ABI 1 cannot grant cross-directory rename and hard-link operations.
    CrossDirectoryReparentingDenied,
    /// ABI 1–2 cannot restrict truncation of existing files.
    TruncateUnrestricted,
    /// ABI 1–4 cannot govern device-specific ioctl operations with Landlock.
    DeviceIoctlUnrestricted,
}

impl fmt::Display for KernelLimitation {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(match self {
            Self::CrossDirectoryReparentingDenied => {
                "cross-directory rename and hard links cannot be granted"
            }
            Self::TruncateUnrestricted => "file truncation is not restricted by Landlock",
            Self::DeviceIoctlUnrestricted => "device ioctl is not restricted by Landlock",
        })
    }
}

/// A reason associated with a Cedar statement in the projection.
#[derive(Clone, Copy, Debug, Serialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
pub enum DiagnosticKind {
    /// The projected ruleset denies the specified access by default.
    Mapped,
    /// A file restriction or execution grant could not be projected.
    Unenforced,
    /// The projection withheld a grant to enforce a restriction.
    Narrowed,
    /// The statement is outside the supported file actions.
    OutOfScope,
    /// An unsupported permit generated no grant.
    SkippedGrant,
    /// The statement belongs to a different subject.
    NotApplicable,
}

/// A policy projection issue or qualification, with its Cedar statement ID.
#[derive(Debug, Serialize)]
pub struct Diagnostic {
    /// How this statement affected the projection.
    pub kind: DiagnosticKind,
    /// The explicit `@id` or the ID assigned by Cedar.
    pub statement_id: String,
    /// Human-readable details, including paths when relevant.
    pub reason: String,
}

impl Diagnostic {
    pub(super) fn new(kind: DiagnosticKind, statement_id: &str, reason: impl Into<String>) -> Self {
        Self {
            kind,
            statement_id: statement_id.into(),
            reason: reason.into(),
        }
    }
}

impl fmt::Display for Diagnostic {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        write!(f, "Cedar statement {}: {}", self.statement_id, self.reason)
    }
}

/// A filesystem allowance selected for the Landlock ruleset.
#[derive(Debug, Serialize)]
pub struct ProjectedRule {
    /// Canonical absolute path requested by the policy.
    pub path: String,
    /// Whether this grant includes the descendants of a directory.
    pub recursive: bool,
    /// Names of the Landlock filesystem access bits in the allowance.
    // Published names are explicit so library Debug formatting cannot change the report.
    pub access: Vec<&'static str>,
}

pub(super) fn access_names(access: BitFlags<AccessFs>) -> Vec<&'static str> {
    [
        (AccessFs::Execute, "execute"),
        (AccessFs::ReadFile, "read_file"),
        (AccessFs::ReadDir, "read_dir"),
        (AccessFs::WriteFile, "write_file"),
        (AccessFs::Truncate, "truncate"),
        (AccessFs::RemoveDir, "remove_dir"),
        (AccessFs::RemoveFile, "remove_file"),
        (AccessFs::MakeChar, "make_char"),
        (AccessFs::MakeDir, "make_dir"),
        (AccessFs::MakeReg, "make_reg"),
        (AccessFs::MakeSock, "make_sock"),
        (AccessFs::MakeFifo, "make_fifo"),
        (AccessFs::MakeBlock, "make_block"),
        (AccessFs::MakeSym, "make_sym"),
        (AccessFs::Refer, "refer"),
        (AccessFs::IoctlDev, "ioctl_dev"),
    ]
    .into_iter()
    .filter_map(|(right, name)| access.contains(right).then_some(name))
    .collect()
}

/// Stage at which the launcher refused or failed.
#[derive(Clone, Copy, Debug, Serialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
pub enum FailureStage {
    /// Resolve and inspect the target executable.
    Target,
    /// Decode, translate, and validate the Cedar policy and grant paths.
    Policy,
    /// Detect host kernel support and verify the minimum ABI.
    AbiProbe,
    /// Validate the launcher descriptors before applying the ruleset.
    Descriptors,
    /// Create, populate, or install the kernel ruleset.
    Installation,
    /// Replace the protected launcher with the target.
    Exec,
}

/// A staged launcher error.
#[derive(Debug, Serialize)]
pub struct ReportError {
    /// Where the failure occurred.
    pub stage: FailureStage,
    /// Human-readable reason.
    pub message: String,
}

/// Versioned JSON facts for a standalone check or pre-exec launch.
#[derive(Debug, Serialize)]
pub struct Report {
    /// Schema version, currently 1.
    pub version: u8,
    /// Whether this was a rehearsal or launch.
    pub operation: Operation,
    /// Policy completeness required by the caller.
    pub mode: Mode,
    /// Whether launch prerequisites passed.
    pub decision: Decision,
    /// ABI reported by the host. Null if the probe yielded no ABI.
    pub kernel_abi: Option<i32>,
    /// Lowest ABI accepted by the selected mode.
    pub minimum_abi: i32,
    /// Actual kernel result for the selected policy, independent of projection.
    pub installation: Installation,
    /// Rights enforced by default denial when omitted from a path's grants.
    pub handled_access: Vec<&'static str>,
    /// Filesystem limitations of the probed ABI.
    pub kernel_limitations: Vec<KernelLimitation>,
    /// Selected allowances. They become effective only once installation succeeds.
    pub projected: Vec<ProjectedRule>,
    /// Unenforced restrictions, narrowing, and skipped statements.
    pub diagnostics: Vec<Diagnostic>,
    /// First failure, if any.
    pub error: Option<ReportError>,
}

impl Report {
    pub(super) fn new(operation: Operation, mode: Mode) -> Self {
        Self {
            version: 1,
            operation,
            mode,
            decision: Decision::Reject,
            kernel_abi: None,
            minimum_abi: if mode == Mode::Strict {
                STRICT_MINIMUM_ABI
            } else {
                MINIMUM_ABI
            },
            installation: Installation::NotAttempted,
            handled_access: Vec::new(),
            kernel_limitations: Vec::new(),
            projected: Vec::new(),
            diagnostics: Vec::new(),
            error: None,
        }
    }

    pub(super) fn reject(&mut self, stage: FailureStage, error: &impl fmt::Display) {
        self.decision = Decision::Reject;
        self.error = Some(ReportError {
            stage,
            message: error.to_string(),
        });
    }
}
