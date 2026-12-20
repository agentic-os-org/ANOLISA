//! Command-level validation and key lifecycle precede all per-Skill mutations.

use super::{ScanOptions, SkillRoot, SkillSecService};
use crate::{SkillSecError, check_deadline};
use serde_json::{Value, json};
use std::time::Instant;

/// Baseline selection without replacing existing signing keys.
pub struct InitOptions {
    /// Scan configured roots after key initialization.
    pub baseline: bool,
    /// Unsupported compatibility input; requests with this flag are rejected.
    pub force_keys: bool,
    /// None or empty selects the default built-in scanners.
    pub scanners: Option<Vec<String>>,
}

impl SkillSecService {
    /// Validates the whole baseline request before initializing system trust.
    ///
    /// # Errors
    /// Rejects invalid scanner names, unsupported key replacement, unsafe state and deadlines.
    pub fn init(
        &self,
        roots: &[SkillRoot],
        options: &InitOptions,
        _caller_uid: u32,
        deadline: Instant,
    ) -> Result<(Value, i64), SkillSecError> {
        if options.force_keys {
            return Err(SkillSecError::Unsupported(
                "force-keys is not supported".into(),
            ));
        }
        let requested = self.registry.requested_names(options.scanners.as_deref())?;
        let key = self.initialize_with_deadline(deadline)?;
        let (results, failed) = if options.baseline {
            batch(roots, deadline, |root| {
                self.scan_batch_root(root, &requested, false, deadline)
            })?
        } else {
            (Vec::new(), false)
        };
        Ok((
            json!({"command":"init","keyCreated":key["keyCreated"] == true,"key":key,"baseline":options.baseline,"results":results}),
            i64::from(failed),
        ))
    }

    /// Validates one selection for the complete batch before initializing keys.
    ///
    /// # Errors
    /// Rejects empty batches, invalid names, unsafe key state and deadlines; Skill errors aggregate.
    pub fn scan_batch(
        &self,
        roots: &[SkillRoot],
        options: &ScanOptions,
        deadline: Instant,
    ) -> Result<(Value, i64), SkillSecError> {
        let requested = self.registry.requested_names(options.scanners.as_deref())?;
        require_batch_roots(roots)?;
        let key = self.initialize_with_deadline(deadline)?;
        let (results, failed) = batch(roots, deadline, |root| {
            self.scan_batch_root(root, &requested, options.force, deadline)
        })?;
        Ok((
            json!({"command":"scan","keyCreated":key["keyCreated"],"key":key,"results":results}),
            i64::from(failed),
        ))
    }

    fn scan_batch_root(
        &self,
        root: &SkillRoot,
        requested: &[String],
        force: bool,
        deadline: Instant,
    ) -> Result<Value, SkillSecError> {
        if let Some(skipped) = readonly_system_skip(root, deadline)? {
            return Ok(skipped);
        }
        self.scan_selected(root, requested, force, deadline)
    }
}

// V1 batch/init skip unmanageable host system defaults; explicit writes remain strict.
fn readonly_system_skip(
    root: &SkillRoot,
    deadline: Instant,
) -> Result<Option<Value>, SkillSecError> {
    use crate::ledger::storage::missing;
    use rustix::fs::{Access, AtFlags, accessat};
    use std::path::Path;

    if !root.host_backed
        || !root.identity.path().parent().is_some_and(|parent| {
            [
                "/usr/share/anolisa/skills",
                "/usr/local/share/anolisa/skills",
                "/usr/share/agent-sec-core/skills",
                "/usr/local/share/agent-sec-core/skills",
            ]
            .iter()
            .any(|path| parent == Path::new(path))
        })
    {
        return Ok(None);
    }
    check_deadline(deadline)?;
    let directory = root.open_verified()?;
    super::validate_skill(&directory)?;
    let target = match directory.child(".skill-meta", false) {
        Ok(meta) => meta,
        Err(error) if missing(&error) => directory,
        Err(error) => return Err(error),
    };
    // The kernel checks effective daemon credentials and read-only mounts on the pinned directory.
    match accessat(&target.file, ".", Access::WRITE_OK, AtFlags::EACCESS) {
        Ok(()) => Ok(None),
        Err(rustix::io::Errno::ACCESS | rustix::io::Errno::ROFS) => Ok(Some(json!({
            "canonicalSkillDir": root.identity,
            "skillName": root.identity.name(),
            "status": "skipped",
            "reasonCode": "readonly_system_skill",
            "persisted": false,
        }))),
        Err(error) => Err(crate::io_error(&target.path, error)),
    }
}

pub(crate) fn with_key(mut output: Value, key: &Value) -> Value {
    output["keyCreated"] = key["keyCreated"].clone();
    if key["keyCreated"] == true {
        output["key"] = key.clone();
    }
    output
}

pub(crate) fn require_batch_roots(roots: &[SkillRoot]) -> Result<(), SkillSecError> {
    if roots.is_empty() {
        return Err(crate::io_error(
            std::path::Path::new("managed Skills"),
            std::io::Error::new(
                std::io::ErrorKind::NotFound,
                "No skill directories found in system registry or caller discovery",
            ),
        ));
    }
    Ok(())
}

pub(crate) fn batch(
    roots: &[SkillRoot],
    deadline: Instant,
    operation: impl Fn(&SkillRoot) -> Result<Value, SkillSecError>,
) -> Result<(Vec<Value>, bool), SkillSecError> {
    let mut results = Vec::new();
    let mut failed = false;
    for root in roots {
        check_deadline(deadline)?;
        let value = match operation(root) {
            Ok(value) => value,
            Err(SkillSecError::Timeout) => return Err(SkillSecError::Timeout),
            Err(error) => {
                failed = true;
                json!({"skillName":root.identity.name(),"canonicalSkillDir":root.identity,"status":"error","error":error.to_string()})
            }
        };
        results.push(value);
    }
    Ok((results, failed))
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::executor::SkillSecExecutor;
    use crate::service::tests::{deadline, fixture, uninitialized_fixture};
    use asc_action_runtime::{CapabilityExecutor as _, ExecutionControl};
    use asc_action_types::SkillSecCommand;
    use asc_action_types::SkillSecRequest;
    use std::fs;

    #[test]
    fn invalid_names_and_reports_never_initialize_keys_at_either_entrypoint() {
        let (_temporary, service, root) = uninitialized_fixture();
        let invalid = ScanOptions {
            scanners: Some(vec!["cisco-static-scanner".into()]),
            force: false,
        };
        assert!(service.scan(&root, &invalid, deadline()).is_err());
        assert!(
            service
                .scan_batch(std::slice::from_ref(&root), &invalid, deadline())
                .is_err()
        );
        assert!(
            service
                .certify(&root, "skill-code-scanner", None, &json!([]), deadline())
                .is_err()
        );
        assert!(
            service
                .certify(
                    &root,
                    "skill-vetter",
                    None,
                    &json!({"findings":7}),
                    deadline()
                )
                .is_err()
        );
        assert!(
            !service
                .config()
                .unwrap()
                .state_dir
                .join("signing-key.pk8")
                .exists()
        );
        let executor = SkillSecExecutor::new(service.clone());
        for command in [
            SkillSecCommand::Scan {
                skill_dir: Some(root.identity.clone()),
                all: false,
                skill_dirs: vec![],
                force: false,
                scanners: invalid.scanners.clone(),
            },
            SkillSecCommand::Scan {
                skill_dir: None,
                all: true,
                skill_dirs: vec![root.identity.clone()],
                force: false,
                scanners: invalid.scanners.clone(),
            },
            SkillSecCommand::Certify {
                skill_dir: root.identity.clone(),
                scanner: "skill-code-scanner".into(),
                scanner_version: None,
                findings: json!([]),
            },
            SkillSecCommand::Certify {
                skill_dir: root.identity.clone(),
                scanner: "skill-vetter".into(),
                scanner_version: None,
                findings: json!({"findings":7}),
            },
            SkillSecCommand::Init {
                baseline: false,
                force_keys: false,
                skill_dirs: vec![],
                scanners: invalid.scanners.clone(),
            },
        ] {
            let outcome = executor.execute(
                &ExecutionControl {
                    deadline: deadline(),
                    cancelled: false,
                },
                &SkillSecRequest {
                    command,
                    caller_uid: 0,
                    caller_gid: 0,
                },
            );
            assert!(!outcome.success);
            assert!(
                !service
                    .config()
                    .unwrap()
                    .state_dir
                    .join("signing-key.pk8")
                    .exists()
            );
            assert!(!root.io_dir.join(".skill-meta").exists());
        }
        let result = service
            .certify(&root, "skill-vetter", None, &json!([]), deadline())
            .unwrap();
        assert_eq!(result["keyCreated"], true);
    }

    #[test]
    fn unregistered_scanners_never_initialize_keys_at_either_entrypoint() {
        let (_temporary, service, root) = uninitialized_fixture();
        for invalid in [
            ScanOptions {
                scanners: Some(vec!["code-scanner".into(), "no-such-scanner".into()]),
                force: false,
            },
            ScanOptions {
                scanners: Some(vec!["no-such-scanner".into()]),
                force: true,
            },
        ] {
            assert!(matches!(
                service.scan(&root, &invalid, deadline()),
                Err(SkillSecError::Invalid(_))
            ));
            assert!(matches!(
                service.scan_batch(std::slice::from_ref(&root), &invalid, deadline()),
                Err(SkillSecError::Invalid(_))
            ));
        }
        assert!(matches!(
            service.certify(&root, "no-such-scanner", None, &json!([]), deadline()),
            Err(SkillSecError::Invalid(_))
        ));
        let executor = SkillSecExecutor::new(service.clone());
        for command in [
            SkillSecCommand::Scan {
                skill_dir: Some(root.identity.clone()),
                all: false,
                skill_dirs: vec![],
                force: false,
                scanners: Some(vec!["code-scanner".into(), "no-such-scanner".into()]),
            },
            SkillSecCommand::Scan {
                skill_dir: Some(root.identity.clone()),
                all: false,
                skill_dirs: vec![],
                force: true,
                scanners: Some(vec!["no-such-scanner".into()]),
            },
            SkillSecCommand::Scan {
                skill_dir: None,
                all: true,
                skill_dirs: vec![root.identity.clone()],
                force: false,
                scanners: Some(vec!["no-such-scanner".into()]),
            },
            SkillSecCommand::Certify {
                skill_dir: root.identity.clone(),
                scanner: "no-such-scanner".into(),
                scanner_version: None,
                findings: json!([]),
            },
            SkillSecCommand::Init {
                baseline: false,
                force_keys: false,
                skill_dirs: vec![],
                scanners: Some(vec!["no-such-scanner".into()]),
            },
        ] {
            let outcome = executor.execute(
                &ExecutionControl {
                    deadline: deadline(),
                    cancelled: false,
                },
                &SkillSecRequest {
                    command,
                    caller_uid: 0,
                    caller_gid: 0,
                },
            );
            assert!(!outcome.success);
            assert_eq!(outcome.error_type, "ValueError");
            assert!(
                !service
                    .config()
                    .unwrap()
                    .state_dir
                    .join("signing-key.pk8")
                    .exists()
            );
            assert!(!root.io_dir.join(".skill-meta").exists());
        }
    }

    #[test]
    fn invalid_baseline_selection_cannot_reset_existing_trust() {
        let (_temporary, service, root) = fixture();
        service
            .certify(&root, "skill-vetter", None, &json!([]), deadline())
            .unwrap();
        let key_path = service.config().unwrap().state_dir.join("signing-key.pk8");
        let key = fs::read(&key_path).unwrap();
        let before = service.show(&root, deadline()).unwrap();
        let executor = SkillSecExecutor::new(service.clone());
        for scanners in [
            vec!["cisco-static-scanner".into()],
            vec!["code-scanner".into(), "no-such-scanner".into()],
        ] {
            for baseline in [false, true] {
                let options = InitOptions {
                    baseline,
                    force_keys: false,
                    scanners: Some(scanners.clone()),
                };
                assert!(matches!(
                    service.init(std::slice::from_ref(&root), &options, 0, deadline()),
                    Err(SkillSecError::Invalid(_))
                ));
                let outcome = executor.execute(
                    &ExecutionControl {
                        deadline: deadline(),
                        cancelled: false,
                    },
                    &SkillSecRequest {
                        command: SkillSecCommand::Init {
                            baseline,
                            force_keys: false,
                            skill_dirs: vec![],
                            scanners: options.scanners,
                        },

                        caller_uid: 0,
                        caller_gid: 0,
                    },
                );
                assert!(!outcome.success);
                assert_eq!(fs::read(&key_path).unwrap(), key);
                assert!(
                    !service
                        .config()
                        .unwrap()
                        .state_dir
                        .join("key-rotation.json")
                        .exists()
                );
                assert_eq!(service.show(&root, deadline()).unwrap(), before);
                let audit = service.audit(&root, true, deadline()).unwrap();
                assert_eq!(audit["valid"], true);
                assert_eq!(audit["versions_checked"], 1);
            }
        }
    }
}
