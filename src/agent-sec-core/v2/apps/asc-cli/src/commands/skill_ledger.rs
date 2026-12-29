//! Skill security commands; trust operations use the daemon and assessments run locally.

use crate::InputError;
use asc_daemon_protocol::{DaemonRequest, method};
use clap::{Args, Subcommand};
use serde_json::{Value, json};
use std::fs;
use std::io::Read as _;
use std::os::unix::fs::DirBuilderExt as _;
use std::path::{Component, Path, PathBuf};

#[derive(Debug, Args)]
pub(crate) struct Selection {
    /// Skill path; omitted only with --all.
    skill_dir: Option<PathBuf>,
    /// Include registered Skills and daemon-authorized default directories.
    #[arg(long)]
    all: bool,
}

#[derive(Debug, Subcommand)]
pub(crate) enum SkillLedgerCommand {
    /// Plan and run local safety assessments without a daemon.
    Score(super::SkillScoreCommand),
    /// Initialize the daemon system key and scan a baseline.
    Init {
        /// Initialize only the key.
        #[arg(long)]
        no_baseline: bool,
        /// Unsupported compatibility flag; key rotation is not available.
        #[arg(long)]
        force_keys: bool,
        /// Comma-separated built-in scanners.
        #[arg(long)]
        scanners: Option<String>,
        /// Additional exact Skill roots for the baseline, repeatable.
        #[arg(long = "skill-dir")]
        skill_dirs: Vec<PathBuf>,
    },
    /// Check current content against its signed record.
    Check(Selection),
    /// Analyze content without changing keys or Ledger state.
    Analyze {
        skill_dir: Option<PathBuf>,
        #[arg(long, default_value = "json")]
        format: String,
    },
    /// Scan current content and record signed results.
    Scan {
        #[command(flatten)]
        selection: Selection,
        #[arg(long)]
        force: bool,
        #[arg(long)]
        scanners: Option<String>,
        /// Compatibility with the decision-command contract; output is always JSON.
        #[arg(long)]
        json: bool,
    },
    /// Resolve a decision through the daemon using the existing provider v1 contract.
    Resolve {
        skill_dir: PathBuf,
        #[arg(long)]
        json: bool,
        /// Local contract proposal only; never send this output to the legacy v1 consumer.
        #[arg(long)]
        external_protocol_proposal: bool,
    },
    /// Import external findings into the signed Ledger.
    Certify {
        skill_dir: PathBuf,
        #[arg(long)]
        findings: Option<PathBuf>,
        #[arg(long, default_value = "skill-vetter")]
        scanner: String,
        #[arg(long)]
        scanner_version: Option<String>,
        #[arg(long)]
        delete_findings: bool,
    },
    /// Query system key readiness and registered Skill health.
    Status {
        #[arg(long, short)]
        verbose: bool,
    },
    /// Verify every recorded version and optionally its snapshot.
    Audit {
        skill_dir: PathBuf,
        #[arg(long)]
        verify_snapshots: bool,
    },
    /// List daemon-configured scanners.
    ListScanners,
    /// Apply allow, `always_allow`, block or rollback, or clear a decision.
    Decide {
        skill_dir: PathBuf,
        #[arg(long)]
        action: Option<String>,
        #[arg(long)]
        version: Option<String>,
        #[arg(long)]
        reason: Option<String>,
        #[arg(long)]
        clear: bool,
    },
    /// Inspect selected activation and source consistency.
    Show {
        skill_dir: PathBuf,
        #[arg(long)]
        policy: Option<String>,
    },
    /// Export a verified snapshot to an empty directory owned by this caller.
    Export {
        skill_dir: PathBuf,
        #[arg(long, default_value = "latest")]
        version: String,
        #[arg(long)]
        output: PathBuf,
        #[arg(long)]
        policy: Option<String>,
    },
    /// Retry publishing the selected activation.
    Activate { skill_dir: PathBuf },
    /// List retained rollback backups; delete only explicitly named copies.
    Backups {
        skill_dir: PathBuf,
        /// rollback-<64 hex digits> backup name to delete; repeatable.
        #[arg(long = "remove")]
        remove: Vec<String>,
    },
    /// Unsupported compatibility command; key rotation is not available.
    RotateKeys,
}

impl SkillLedgerCommand {
    pub(crate) fn request(&self) -> Result<DaemonRequest, InputError> {
        let params = match self {
            Self::Score(_) => return Err(InputError::LocalCommand),
            Self::Init {
                no_baseline,
                force_keys,
                scanners,
                skill_dirs,
            } => init_params(*no_baseline, *force_keys, scanners.as_deref(), skill_dirs)?,
            Self::Check(selection) => selection.params("check")?,
            Self::Scan {
                selection,
                force,
                scanners,
                ..
            } => selection.scan_params(*force, scanners.as_deref())?,
            Self::Analyze { skill_dir, format } => {
                if !format.eq_ignore_ascii_case("json") {
                    return Err(InputError::AnalyzeInput {
                        code: "unsupported-format",
                        message: "Output format must be 'json'.",
                    });
                }
                let path = skill_dir.as_ref().ok_or(InputError::AnalyzeInput {
                    code: "skill-dir-required",
                    message: "Skill directory is required.",
                })?;
                json!({"command":"analyze","skillDir":absolute(path)?})
            }
            Self::Certify {
                skill_dir,
                findings,
                scanner,
                scanner_version,
                ..
            } => {
                let path = findings.as_ref().ok_or_else(|| {
                    InputError::SkillSec(
                        "--findings is required for certify; use scan for built-in scanners".into(),
                    )
                })?;
                json!({"command":"certify","skillDir":absolute(skill_dir)?,"scanner":scanner,"scannerVersion":scanner_version,"findings":read_findings(path)?})
            }
            Self::Status { verbose } => json!({"command":"status","verbose":verbose}),
            Self::Audit {
                skill_dir,
                verify_snapshots,
            } => {
                json!({"command":"audit","skillDir":absolute(skill_dir)?,"verifySnapshots":verify_snapshots})
            }
            Self::ListScanners => json!({"command":"list-scanners"}),
            Self::Decide {
                skill_dir,
                action,
                version,
                reason,
                clear,
            } => {
                if *clear == action.is_some() {
                    return Err(InputError::SkillSec(
                        "select --clear or --action, exclusively".into(),
                    ));
                }
                json!({"command":"decide","skillDir":absolute(skill_dir)?,"action":action,"version":version,"reason":reason,"clear":clear})
            }
            Self::Resolve { skill_dir, .. } => {
                json!({"command":"show","skillDir":absolute(skill_dir)?})
            }
            Self::Show { skill_dir, policy } => {
                check_policy(policy.as_deref())?;
                json!({"command":"show","skillDir":absolute(skill_dir)?})
            }
            Self::Export {
                skill_dir,
                version,
                output,
                policy,
            } => export_params(skill_dir, version, output, policy.as_deref())?,
            Self::Activate { skill_dir } => {
                json!({"command":"activate","skillDir":absolute(skill_dir)?})
            }
            Self::Backups { skill_dir, remove } => backups_params(skill_dir, remove)?,
            Self::RotateKeys => {
                return Err(InputError::SkillSec("key rotation is not supported".into()));
            }
        };
        serde_json::from_value::<asc_action_types::SkillSecCommand>(params.clone())
            .map_err(|error| InputError::SkillSec(error.to_string()))?;
        Ok(DaemonRequest {
            method: method::ACTION_SKILL_SEC.into(),
            params,
            trace_context: None,
            compatibility: None,
        })
    }

    pub(crate) fn after_success(&self, request: &DaemonRequest, output: &mut Value) {
        if let Self::Resolve {
            external_protocol_proposal,
            ..
        } = self
        {
            *output = if *external_protocol_proposal {
                proposal_decision(output)
            } else {
                provider_decision(output)
            };
            return;
        }
        if let Self::Certify {
            findings: Some(path),
            delete_findings: true,
            ..
        } = self
        {
            // Certification is committed. Local cleanup cannot change its exit status.
            let result = (|| -> Result<(), InputError> {
                let path = expanded_path(path)?;
                let metadata = fs::symlink_metadata(&path)?;
                if !metadata.is_file() || read_findings(&path)? != request.params["findings"] {
                    return Err(InputError::SkillSec(
                        "findings file changed and was not deleted".into(),
                    ));
                }
                fs::remove_file(path)?;
                Ok(())
            })();
            output["findingsDeleted"] = json!(result.is_ok());
            if let Err(error) = result {
                // The generic input error labels I/O as Policy input; cleanup has its own context.
                let message = match error {
                    InputError::Read(error) => error.to_string(),
                    InputError::Json(error) => error.to_string(),
                    error => error.to_string(),
                };
                output["findingsDeleteError"] = json!(message);
            }
        }
    }
}

fn export_params(
    skill: &Path,
    version: &str,
    output: &Path,
    policy: Option<&str>,
) -> Result<Value, InputError> {
    check_policy(policy)?;
    let output = absolute(output)?;
    // The caller, not the root daemon, creates output parents under its own permissions.
    if !output.exists() {
        fs::DirBuilder::new()
            .recursive(true)
            .mode(0o700)
            .create(&output)?;
    }
    Ok(json!({"command":"export","skillDir":absolute(skill)?,"version":version,"output":output}))
}

fn proposal_decision(shown: &Value) -> Value {
    let selected = &shown["externalActivation"]["decision"];
    let target = selected["target"]
        .as_str()
        .filter(|target| {
            target
                .strip_prefix(".skill-meta/versions/")
                .and_then(|v| v.strip_suffix(".snapshot"))
                .is_some_and(|v| {
                    v.len() == 7 && v.starts_with('v') && v[1..].bytes().all(|b| b.is_ascii_digit())
                })
        })
        .filter(|_| {
            shown["canonicalSkillDir"]
                .as_str()
                .is_some_and(|p| p.starts_with('/'))
                && selected["canonicalSkillDir"] == shown["canonicalSkillDir"]
                && selected["targetKind"] == "relative_to_state_dir"
                && selected["decision"] == "fallback"
        });
    json!({"protocol":"sec-core.external-activation.proposal.v1","canonicalSkillDir":shown["canonicalSkillDir"],
        "decision":if target.is_some() {"fallback"} else {"hidden"},"target":target,
        "targetKind":if target.is_some() {json!("relative_to_state_dir")} else {Value::Null},
        "refreshPending":selected["refreshPending"].as_bool().unwrap_or(true)})
}

fn provider_decision(shown: &Value) -> Value {
    let external = shown["externalActivation"].is_object();
    let status = shown["latestStatus"]
        .as_str()
        .filter(|status| {
            [
                "none", "pass", "warn", "deny", "drifted", "tampered", "error",
            ]
            .contains(status)
        })
        .unwrap_or("error");
    let target = shown["target"]
        .as_str()
        .filter(|target| {
            let Some(version) = target
                .strip_prefix(".skill-meta/versions/")
                .and_then(|t| t.strip_suffix(".snapshot"))
            else {
                return false;
            };
            version.len() == 7
                && version.starts_with('v')
                && version[1..].bytes().all(|c| c.is_ascii_digit())
        })
        .filter(|_| !external);
    json!({"schemaVersion":1,"skillName":shown["skillName"],"canonicalSkillDir":shown["canonicalSkillDir"],
        "declaredName":null,"status":status,"decision":if target.is_some() {"fallback"} else {"hidden"},
        "reason":if external {json!("External snapshots require the negotiated SkillFS provider extension (#13001); v1 stays hidden")} else {shown["reasonCode"].clone()},
        "currentVersion":shown["latestVersionId"],"trustedVersion":shown["activeVersionId"],"target":target,
        "targetKind":if target.is_some() {json!("relative_to_skill_dir")} else {Value::Null}})
}

impl Selection {
    fn scan_params(&self, force: bool, scanners: Option<&str>) -> Result<Value, InputError> {
        let mut params = self.params("scan")?;
        params["force"] = json!(force);
        params["scanners"] = json!(names(scanners));
        Ok(params)
    }

    fn params(&self, command: &str) -> Result<Value, InputError> {
        if self.all == self.skill_dir.is_some() {
            return Err(InputError::SkillSec(
                "select a Skill path or --all, exclusively".into(),
            ));
        }
        Ok(
            json!({"command":command,"skillDir":self.skill_dir.as_ref().map(|p| absolute(p)).transpose()?,"all":self.all,"skillDirs":[]}),
        )
    }
}

fn init_params(
    no_baseline: bool,
    force_keys: bool,
    scanners: Option<&str>,
    skill_dirs: &[PathBuf],
) -> Result<Value, InputError> {
    if force_keys {
        return Err(InputError::SkillSec("force-keys is not supported".into()));
    }
    let mut roots = Vec::new();
    if !no_baseline {
        roots.extend(
            skill_dirs
                .iter()
                .map(|p| absolute(p))
                .collect::<Result<Vec<_>, _>>()?,
        );
    }
    Ok(
        json!({"command":"init","baseline":!no_baseline,"forceKeys":force_keys,"skillDirs":roots,"scanners":names(scanners)}),
    )
}

fn backups_params(skill_dir: &Path, remove: &[String]) -> Result<Value, InputError> {
    Ok(json!({"command":"backups","skillDir":absolute(skill_dir)?,"remove":remove}))
}

fn names(value: Option<&str>) -> Option<Vec<String>> {
    value.map(|s| {
        s.split(',')
            .map(str::trim)
            .filter(|s| !s.is_empty())
            .map(String::from)
            .collect()
    })
}

fn check_policy(policy: Option<&str>) -> Result<(), InputError> {
    if policy.is_some_and(|p| p != "pass_warn_only") {
        return Err(InputError::SkillSec(
            "only pass_warn_only activation policy is supported".into(),
        ));
    }
    Ok(())
}

fn read_findings(path: &Path) -> Result<Value, InputError> {
    let file = fs::File::from(
        rustix::fs::open(
            expanded_path(path)?,
            rustix::fs::OFlags::RDONLY | rustix::fs::OFlags::NONBLOCK | rustix::fs::OFlags::CLOEXEC,
            rustix::fs::Mode::empty(),
        )
        .map_err(std::io::Error::from)?,
    );
    if !file.metadata()?.is_file() {
        return Err(InputError::SkillSec(
            "findings must be a regular JSON file".into(),
        ));
    }
    let mut bytes = Vec::new();
    file.take(2 * 1024 * 1024 + 1).read_to_end(&mut bytes)?;
    if bytes.len() > 2 * 1024 * 1024 {
        return Err(InputError::SkillSec(
            "findings exceed the 2 MiB import limit".into(),
        ));
    }
    Ok(serde_json::from_slice(&bytes)?)
}

fn expanded_path(path: &Path) -> Result<PathBuf, InputError> {
    let text = path
        .to_str()
        .ok_or_else(|| InputError::SkillSec("Skill paths must be UTF-8".into()))?;
    let path = if text == "~" || text.starts_with("~/") {
        let home = std::env::var_os("HOME")
            .ok_or_else(|| InputError::SkillSec("HOME is unavailable for path expansion".into()))?;
        PathBuf::from(home).join(text.strip_prefix("~/").unwrap_or(""))
    } else {
        path.to_path_buf()
    };
    // Filesystem inputs must resolve symlinks before traversing subsequent `..` components.
    Ok(if path.is_absolute() {
        path
    } else {
        std::env::current_dir()?.join(path)
    })
}

fn absolute(path: &Path) -> Result<PathBuf, InputError> {
    let full = expanded_path(path)?;
    let mut normalized = PathBuf::new();
    for component in full.components() {
        match component {
            Component::ParentDir => {
                normalized.pop();
            }
            Component::CurDir => {}
            other => normalized.push(other.as_os_str()),
        }
    }
    if normalized == Path::new("/") || !normalized.is_absolute() {
        return Err(InputError::SkillSec(
            "Skill path must name a directory below root".into(),
        ));
    }
    Ok(normalized)
}

#[cfg(test)]
mod tests {
    use crate::Cli;
    use serde_json::json;
    use std::fs;
    use std::os::unix::fs::PermissionsExt as _;

    #[test]
    fn decision_command_uses_show_and_never_emits_external_targets_as_v1_fallbacks() {
        let cli =
            Cli::parse_from(["agent-sec-cli", "skillsec", "resolve", "/skill", "--json"]).unwrap();
        let request = cli.request().unwrap();
        assert_eq!(
            request.params,
            json!({"command":"show","skillDir":"/skill","timeoutMs":60000})
        );
        let shown = json!({"skillName":"skill","canonicalSkillDir":"/skill","latestStatus":"pass","latestVersionId":"v000001","activeVersionId":"v000001","target":".skill-meta/versions/v000001.snapshot"});
        let mut ordinary = shown.clone();
        cli.after_success(&request, &mut ordinary);
        assert_eq!(ordinary["decision"], "fallback");
        assert_eq!(ordinary["targetKind"], "relative_to_skill_dir");
        let mut external = shown;
        external["externalActivation"] = json!({"stateDirectory":"/state/identity"});
        cli.after_success(&request, &mut external);
        assert_eq!(external["schemaVersion"], 1);
        assert_eq!(external["decision"], "hidden");
        assert_eq!(external["target"], serde_json::Value::Null);
        assert_eq!(external["targetKind"], serde_json::Value::Null);
        assert!(
            Cli::parse_from(["agent-sec-cli", "skillsec", "scan", "/skill", "--json"])
                .unwrap()
                .request()
                .is_ok()
        );
    }

    #[test]
    fn proposal_provider_binds_identity_and_keeps_legacy_hidden() {
        let mut shown = json!({"canonicalSkillDir":"/plugins/a/demo","externalActivation":{"decision":{
            "canonicalSkillDir":"/plugins/a/demo","decision":"fallback","targetKind":"relative_to_state_dir",
            "target":".skill-meta/versions/v000001.snapshot","refreshPending":true}}});
        assert_eq!(super::proposal_decision(&shown)["decision"], "fallback");
        assert_eq!(super::provider_decision(&shown)["decision"], "hidden");
        for target in [
            "/absolute",
            "../other",
            ".skill-meta/versions/__pending_decision__.snapshot",
        ] {
            shown["externalActivation"]["decision"]["target"] = json!(target);
            assert_eq!(super::proposal_decision(&shown)["decision"], "hidden");
        }
        shown["externalActivation"]["decision"]["target"] =
            json!(".skill-meta/versions/v000001.snapshot");
        shown["externalActivation"]["decision"]["canonicalSkillDir"] = json!("/plugins/b/demo");
        assert_eq!(super::proposal_decision(&shown)["decision"], "hidden");
    }

    #[test]
    fn provider_projection_rejects_unsafe_and_pending_targets() {
        for target in [
            "/absolute",
            "../other",
            ".skill-meta/versions/../../other",
            ".skill-meta/versions/__pending_decision__.snapshot",
        ] {
            let result = super::provider_decision(
                &json!({"skillName":"demo","latestStatus":"tampered","target":target}),
            );
            assert_eq!(result["decision"], "hidden");
            assert_eq!(result["target"], serde_json::Value::Null);
        }
    }

    #[test]
    fn findings_preserve_filesystem_errors_and_bounded_regular_file_reads() {
        let directory = std::env::temp_dir().join(format!("asc-findings-{}", uuid::Uuid::new_v4()));
        fs::create_dir(&directory).unwrap();
        let findings = directory.join("findings.json");
        fs::write(&findings, "[]").unwrap();
        let invalid = directory.join("invalid.json");
        fs::write(&invalid, "not JSON").unwrap();
        #[cfg(target_os = "linux")]
        {
            let fifo = directory.join("fifo");
            rustix::fs::mkfifoat(
                rustix::fs::CWD,
                &fifo,
                rustix::fs::Mode::RUSR | rustix::fs::Mode::WUSR,
            )
            .unwrap();
            assert!(super::read_findings(&fifo).is_err());
        }
        for path in [
            directory.clone(),
            directory.join("missing/../findings.json"),
            directory.join("findings.json/../findings.json"),
            directory.join("findings.json/"),
            directory.join("findings.json/."),
            invalid,
        ] {
            assert!(super::read_findings(&path).is_err(), "{}", path.display());
        }
        let mut bytes = vec![b' '; 2 * 1024 * 1024];
        bytes[..2].copy_from_slice(b"[]");
        fs::write(&findings, &bytes).unwrap();
        assert_eq!(super::read_findings(&findings).unwrap(), json!([]));
        bytes.push(b' ');
        fs::write(&findings, &bytes).unwrap();
        assert!(super::read_findings(&findings).is_err());
        fs::remove_dir_all(directory).unwrap();
    }

    #[test]
    fn aggregate_commands_leave_discovery_to_daemon_and_keep_explicit_init_roots() {
        for args in [vec!["init"], vec!["scan", "--all"], vec!["check", "--all"]] {
            let argv: Vec<_> = [vec!["agent-sec-cli", "skillsec"], args].concat();
            assert_eq!(
                Cli::parse_from(argv).unwrap().request().unwrap().params["skillDirs"],
                json!([])
            );
        }
        let request = Cli::parse_from([
            "agent-sec-cli",
            "skillsec",
            "init",
            "--skill-dir",
            "/explicit/skill",
        ])
        .unwrap()
        .request()
        .unwrap();
        assert_eq!(request.params["skillDirs"], json!(["/explicit/skill"]));
    }

    #[test]
    fn export_creates_private_directories_and_preserves_existing_permissions() {
        let directory = std::env::temp_dir().join(format!("asc-export-{}", uuid::Uuid::new_v4()));
        let output = directory.join("nested/export");
        let prepare = || {
            Cli::parse_from([
                "agent-sec-cli",
                "skillsec",
                "export",
                "/skill",
                "--output",
                output.to_str().unwrap(),
            ])
            .unwrap()
            .request()
            .unwrap()
        };
        prepare();
        for path in [&directory, &directory.join("nested"), &output] {
            assert_eq!(
                fs::metadata(path).unwrap().permissions().mode() & 0o777,
                0o700
            );
        }
        for mode in [0o755, 0o775] {
            fs::set_permissions(&output, fs::Permissions::from_mode(mode)).unwrap();
            prepare();
            // Existing destinations remain subject to the daemon's permission checks.
            assert_eq!(
                fs::metadata(&output).unwrap().permissions().mode() & 0o777,
                mode
            );
        }
        fs::remove_dir_all(directory).unwrap();
    }

    #[test]
    fn cli_prepares_current_commands_and_rejects_retired_or_conflicting_inputs() {
        let cli = Cli::parse_from(["agent-sec-cli", "skillsec", "init", "--no-baseline"]).unwrap();
        let request = cli.request().unwrap();
        assert_eq!(request.params["baseline"], false);
        assert_eq!(request.params["skillDirs"], json!([]));
        assert_eq!(request.params["timeoutMs"], 60_000);
        for arguments in [
            vec!["init-keys"],
            vec!["init", "--passphrase"],
            vec!["check", "/skill", "--all"],
            vec!["decide", "/skill", "--action", "allow", "--clear"],
        ] {
            let argv: Vec<_> = [vec!["agent-sec-cli", "skillsec"], arguments].concat();
            assert!(Cli::parse_from(argv).map_or(true, |cli| cli.request().is_err()));
        }
        let cli = Cli::parse_from([
            "agent-sec-cli",
            "skillsec",
            "scan",
            "/skill",
            "--scanners",
            " code-scanner, static-scanner ",
        ])
        .unwrap();
        assert_eq!(
            cli.request().unwrap().params["scanners"],
            json!(["code-scanner", "static-scanner"])
        );
    }
}
