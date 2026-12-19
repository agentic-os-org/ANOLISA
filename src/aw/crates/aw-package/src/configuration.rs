//! Private configuration publication for selected Agents and explicit policy templates.

use crate::{filesystem as paths, require, Result};
mod installed;
mod template;
mod templates;

use serde_json::Value;
use std::{
    fs,
    io::ErrorKind,
    os::unix::{ffi::OsStrExt, fs::MetadataExt},
    path::Path,
};

/// External locations and native Agent executables for one AW configuration.
pub struct Settings<'a> {
    /// Immutable installed package prefix.
    pub prefix: &'a Path,
    /// New configuration file, outside the prefix.
    pub config: &'a Path,
    /// AW-owned runtime/audit directory, outside the prefix.
    pub state: &'a Path,
    /// Explicit policy selection; installed Providers are never enabled implicitly.
    pub policy: Policy<'a>,
    /// Qoder CLI executable with compatible native command Hooks.
    pub qoder: Option<&'a Path>,
    /// Node executable used by the selected OpenClaw installation.
    pub node: Option<&'a Path>,
    /// OpenClaw openclaw.mjs entrypoint.
    pub openclaw: Option<&'a Path>,
}

/// Policy template applied to a newly generated configuration.
pub enum Policy<'a> {
    /// No business policy or Provider calls.
    None,
    /// Explicit distributor or Provider document; AW never selects a business preset.
    Template {
        /// Generic template with package requirements, Providers and events.
        definition: Value,
        /// Literal values used for named template placeholders.
        variables: std::collections::BTreeMap<String, String>,
    },
    /// A command returning a JSON boolean; AW constructs protocol replies.
    Command {
        /// Literal command arguments; `argv[0]` must be an absolute executable.
        argv: &'a [String],
        /// Effect requested when the command returns true: block or observe.
        effect: &'a str,
        /// Machine-readable reason for a true result.
        reason_code: &'a str,
    },
}

/// Exclusively create a private, schema-validated configuration.
/// No template executes user commands or starts a Provider during generation.
/// Native compatibility is checked by `aw run`; configuration creation never invokes a model.
pub fn configure(settings: &Settings<'_>) -> Result<()> {
    configure_using(settings, paths::write_private, false)
}

/// Create a short user policy and its generated deployment binding.
///
/// The existing template still supplies target argv, Provider programs and backend
/// locations. Only versioned capabilities declared by that template are enabled.
pub fn configure_short(settings: &Settings<'_>) -> Result<()> {
    let policy_file = settings
        .config
        .file_name()
        .and_then(|name| name.to_str())
        .ok_or_else(|| crate::Error::Invalid("short policy requires a UTF-8 filename".into()))?;
    let binding_path = aw_config::default_binding(settings.config);
    let capabilities = match &settings.policy {
        Policy::None => Value::Object(Default::default()),
        Policy::Template { definition, .. } => definition
            .get("capabilities")
            .cloned()
            .unwrap_or_else(|| Value::Object(Default::default())),
        Policy::Command { .. } => Value::Object(Default::default()),
    };
    configure_using(
        settings,
        |config, yaml| {
            let mut bound = aw_config::parse_value(yaml)
                .map_err(|error| crate::Error::Invalid(error.to_string()))?;
            let command = if let Policy::Command {
                argv,
                effect,
                reason_code,
            } = &settings.policy
            {
                bound["spec"]["providers"]
                    .as_object_mut()
                    .ok_or(aw_config::Error::InvalidSchema)
                    .map_err(|e| crate::Error::Invalid(e.to_string()))?
                    .remove("command");
                Some(
                    serde_json::json!({"id":"check-command","command":argv,"effect":effect,
                    "reason_code":reason_code,"mode":"enforce"}),
                )
            } else {
                None
            };
            require(
                capabilities.as_object().is_some_and(|capabilities| {
                    command.is_some()
                        || !capabilities.is_empty()
                        || bound["spec"]["events"] == serde_json::json!({})
                }),
                "short policy templates must declare their enabled capabilities",
            )?;
            bound["spec"]["events"] = Value::Object(Default::default());
            let default_dir = settings.prefix.join("share/aw/providers");
            let manifest_dir = match &settings.policy {
                Policy::Template { variables, .. } => variables
                    .get("CAPABILITIES_DIR")
                    .map(Path::new)
                    .unwrap_or(&default_dir),
                _ => &default_dir,
            };
            paths::absolute(manifest_dir)?;
            let mut manifests = serde_json::Map::new();
            let mut providers = serde_json::Map::new();
            for (id, selection) in capabilities
                .as_object()
                .ok_or_else(|| crate::Error::Invalid("invalid capability selection".into()))?
            {
                require(
                    !id.is_empty()
                        && id != "."
                        && id != ".."
                        && id
                            .bytes()
                            .all(|c| c.is_ascii_alphanumeric() || matches!(c, b'_' | b'-' | b'.')),
                    "invalid manifest package name",
                )?;
                let binding = selection["provider"].as_str().unwrap_or(id);
                let declarations = bound["spec"]["providers"]
                    .as_object_mut()
                    .ok_or_else(|| crate::Error::Invalid("missing Provider bindings".into()))?;
                if binding != id {
                    require(!declarations.contains_key(id), "ambiguous Provider binding")?;
                    let provider = declarations.remove(binding).ok_or_else(|| {
                        crate::Error::Invalid("unknown template Provider binding".into())
                    })?;
                    declarations.insert(id.clone(), provider);
                }
                let path = manifest_dir.join(id).join("capabilities.json");
                let mut bytes = Vec::new();
                use std::io::Read;
                std::fs::File::open(&path)
                    .map_err(|e| crate::Error::Invalid(format!("read {}: {e}", path.display())))?
                    .take(aw_config::MAX_DOCUMENT_BYTES as u64 + 1)
                    .read_to_end(&mut bytes)?;
                let manifest = aw_config::parse_value(&bytes)
                    .map_err(|e| crate::Error::Invalid(e.to_string()))?;
                let enabled = selection["select"]
                    .as_object()
                    .ok_or_else(|| crate::Error::Invalid("expected capability selection".into()))?;
                for (key, mode) in enabled {
                    require(
                        manifest["capabilities"][key]["modes"]
                            .as_array()
                            .is_some_and(|modes| modes.contains(mode)),
                        format!("unsupported capability or mode: {id}.{key}"),
                    )?;
                }
                manifests.insert(id.clone(), manifest);
                providers.insert(id.clone(), selection["select"].clone());
            }
            let deployment = serde_json::json!({
                "policy_file":policy_file,
                "apiVersion":"aw-deployment/v1alpha1","configuration":bound,"capabilities":manifests
            });
            let mut deployment_bytes = serde_json::to_vec_pretty(&deployment)?;
            deployment_bytes.push(b'\n');
            aw_config::Deployment::parse(&deployment_bytes)
                .map_err(|e| crate::Error::Invalid(e.to_string()))?;
            let mut policy = serde_json::json!({"apiVersion":"aw/v1alpha2","providers":providers});
            if let Some(command) = command {
                policy["hooks"] = serde_json::json!({"tool.before":[command]});
            }
            let policy = serde_yaml_ng::to_string(&policy)
                .map_err(|e| crate::Error::Invalid(e.to_string()))?
                .into_bytes();
            aw_config::ShortPolicy::parse(&policy)
                .map_err(|error| crate::Error::Invalid(error.to_string()))?;
            publish_short(config, &policy, &binding_path, || {
                paths::write_private(&binding_path, &deployment_bytes)
            })
        },
        true,
    )
}

fn publish_short(
    config: &Path,
    policy: &[u8],
    binding: &Path,
    write_binding: impl FnOnce() -> Result<()>,
) -> Result<()> {
    match fs::symlink_metadata(binding) {
        Err(error) if error.kind() == ErrorKind::NotFound => {}
        Err(error) => return Err(error.into()),
        Ok(_) => {
            return Err(crate::Error::Invalid(format!(
                "deployment binding already exists at {}. Review it before retrying or select another configuration path",
                binding.display()
            )))
        }
    }

    paths::write_private(config, policy)?;
    // Another writer can edit or replace the policy as soon as it becomes visible.
    write_binding().map_err(|error| {
        crate::Error::Invalid(format!(
            "cannot publish {}: {error}. Configuration was written to {}. Review it and move it aside before retrying",
            binding.display(),
            config.display()
        ))
    })
}

/// Hold package read ownership through configuration validation and publication.
pub(crate) fn configure_using(
    settings: &Settings<'_>,
    publish: impl FnOnce(&Path, &[u8]) -> Result<()>,
    short_policy: bool,
) -> Result<()> {
    let Settings {
        prefix,
        config,
        state,
        policy,
        qoder,
        node,
        openclaw,
    } = settings;
    let requirements = template::required_packages(policy)?;
    let names: Vec<_> = requirements.iter().map(String::as_str).collect();
    let selection = installed::Selection::read(prefix, &names)?;
    for name in &requirements {
        require(
            selection.packages.contains_key(name),
            format!("install required template package: {name}"),
        )?;
    }
    selection.verify(prefix)?;
    template::verify_files(policy, &selection.packages)?;
    paths::absolute(state)?;
    let socket = state.join("aw.sock");
    // State is already absolute and symlink-free. Resolve only the destination's
    // parent: the socket normally does not exist when the config is published.
    if config.file_name() == socket.file_name() {
        let aliases_socket = *config == socket
            || config.parent().is_some_and(|parent| {
                parent
                    .join(".")
                    .canonicalize()
                    .is_ok_and(|dir| dir == *state)
            });
        require(
            !aliases_socket,
            format!(
                "{} is reserved for the daemon socket; choose a different --config filename",
                socket.display()
            ),
        )?;
    }
    paths::absolute(config)?;
    require(
        !state.starts_with(config) && (!state.exists() || state.is_dir()),
        "state must be a directory distinct from the configuration file",
    )?;
    require(
        !config.starts_with(prefix) && !overlaps_reserved_prefix_path(state, prefix),
        "configuration must be outside the prefix, and state must not overlap installed payloads or registration metadata",
    )?;
    paths::parent(config)?;
    paths::parent(state)?;
    if state.exists() {
        paths::owned_directory(state)?;
        require(
            state.metadata()?.mode() & 0o7777 == 0o700,
            format!(
                "existing state directory must have mode 0700: {}",
                state.display()
            ),
        )?;
    }
    socket_length("AW state", &socket)?;
    require(
        qoder.is_some() || openclaw.is_some(),
        "select at least one Agent entrypoint",
    )?;
    require(
        node.is_some() == openclaw.is_some(),
        "--node and --openclaw must be provided together",
    )?;
    for (path, access, permission) in [
        (*qoder, libc::X_OK, "executable"),
        (*node, libc::X_OK, "executable"),
        (*openclaw, libc::R_OK, "readable"),
    ] {
        let Some(path) = path else { continue };
        entrypoint(path, access, "Agent entrypoint", permission)?;
    }
    if let Policy::Command { argv, .. } = policy {
        if let Some(program) = argv.first() {
            entrypoint(
                Path::new(program),
                libc::X_OK,
                "Check program",
                "executable",
            )?;
        }
    }
    let value = templates::document(settings, Some(&selection.packages))?;
    let yaml = serde_yaml_ng::to_string(&value)?;
    let checked = if short_policy {
        let mut binding = value.clone();
        binding["spec"]["events"] = Value::Object(Default::default());
        serde_yaml_ng::to_string(&binding)?.into_bytes()
    } else {
        yaml.clone().into_bytes()
    };
    aw_config::Validator::new()
        .and_then(|validator| validator.parse(&checked))
        .map_err(|error| crate::Error::Invalid(error.to_string()))?;
    selection.verify(prefix)?;
    publish(config, yaml.as_bytes())
}

/// Prefix-relative paths `aw` itself owns: the payload roots `aw install`
/// and the distribution Makefile write (`store::filesystem::relative`
/// admits exactly `bin`, `libexec` and `share`), and the reserved
/// metadata names — the registration metadata directory (`RegistrationPointer`
/// requires it to hold only the locator) and the installation lock, which
/// the installer requires to be a regular file. Runtime state dropped on
/// any of these breaks `config init`, `aw list --installed` or the next
/// installation, so configuration and state must not overlap them, but
/// may live elsewhere under the prefix — the documented `~/.local` install
/// with XDG state at `~/.local/state/aw` is a sibling, not one of them.
fn overlaps_reserved_prefix_path(candidate: &Path, prefix: &Path) -> bool {
    const RESERVED: [&str; 6] = [
        "bin",
        "libexec",
        "share",
        ".local-packages",
        ".aw-packages",
        ".local-install.lock",
    ];
    let Ok(relative) = candidate.strip_prefix(prefix) else {
        return false;
    };
    relative
        .components()
        .next()
        .is_some_and(|first| RESERVED.iter().any(|root| first.as_os_str() == *root))
}

fn socket_length(name: &str, path: &Path) -> Result<()> {
    require(
        path.as_os_str().as_bytes().len() < 108,
        format!("{name} path is too long for a Unix socket"),
    )
}

/// Construct a complete desired document without filesystem writes or command execution.
/// Publication separately verifies installed components, entrypoints and private paths.
///
/// # Errors
/// Rejects inconsistent Agent inputs or invalid command template parameters.
pub fn document(settings: &Settings<'_>) -> Result<Value> {
    templates::document(settings, None)
}

fn entrypoint(path: &Path, access: i32, label: &str, permission: &str) -> Result<()> {
    require(
        path.is_absolute() && path.is_file(),
        format!(
            "{label} must be an existing absolute file: {}",
            path.display()
        ),
    )?;
    let name = std::ffi::CString::new(path.as_os_str().as_bytes())
        .map_err(|error| std::io::Error::new(std::io::ErrorKind::InvalidInput, error))?;
    // SAFETY: name is NUL-terminated and live; use the launcher's effective identity.
    require(
        unsafe { libc::faccessat(libc::AT_FDCWD, name.as_ptr(), access, libc::AT_EACCESS) } == 0,
        format!(
            "{label} must be {permission} by the current user: {}",
            path.display()
        ),
    )?;
    Ok(())
}

#[cfg(test)]
mod publication_tests {
    use super::*;
    use std::io::Write;

    #[test]
    fn config_conflict_prevents_any_binding_write() {
        let directory = tempfile::tempdir().unwrap();
        let config = directory.path().join("aw.yaml");
        let binding = config.with_extension("deployment.json");
        fs::write(&config, b"existing").unwrap();
        let mut attempted = false;
        let result = publish_short(&config, b"policy", &binding, || {
            attempted = true;
            Ok(())
        });
        assert!(!attempted);
        assert!(
            matches!(result, Err(crate::Error::Io(error)) if error.kind() == ErrorKind::AlreadyExists)
        );
        assert_eq!(fs::read(&config).unwrap(), b"existing");
        assert!(!binding.exists());
    }

    #[test]
    fn competing_short_policies_keep_the_winning_binding_and_both_policies() {
        let directory = tempfile::tempdir().unwrap();
        let loser = directory.path().join("aw.yml");
        let winner = directory.path().join("aw.yaml");
        let binding = aw_config::default_binding(&loser);
        assert_eq!(binding, aw_config::default_binding(&winner));
        let result = publish_short(&loser, b"first", &binding, || {
            publish_short(&winner, b"second", &binding, || {
                paths::write_private(&binding, br#"{"policy_file":"aw.yaml"}"#)
            })?;
            paths::write_private(&binding, br#"{"policy_file":"aw.yml"}"#)
        });
        assert!(result.unwrap_err().to_string().contains("cannot publish"));
        assert_eq!(fs::read(loser).unwrap(), b"first");
        assert_eq!(fs::read(winner).unwrap(), b"second");
        assert_eq!(fs::read(binding).unwrap(), br#"{"policy_file":"aw.yaml"}"#);
    }

    #[test]
    fn binding_failure_keeps_the_published_configuration() {
        let directory = tempfile::tempdir().unwrap();
        let config = directory.path().join("aw.yaml");
        let binding = config.with_extension("deployment.json");
        let error = publish_short(&config, b"policy", &binding, || {
            Err(std::io::Error::other("binding write failed").into())
        })
        .unwrap_err()
        .to_string();
        assert_eq!(fs::read(&config).unwrap(), b"policy");
        assert!(!binding.exists());
        assert!(error.contains(&format!(
            "cannot publish {}: binding write failed",
            binding.display()
        )));
        assert!(error.contains(&format!(
            "Configuration was written to {}",
            config.display()
        )));
        assert!(error.contains("move it aside before retrying"));
    }

    fn check_binding_race(edit: impl FnOnce(&Path) -> std::io::Result<()>) {
        let directory = tempfile::tempdir().unwrap();
        let config = directory.path().join("aw.yaml");
        let binding = config.with_extension("deployment.json");
        let error = publish_short(&config, b"policy", &binding, || {
            assert_eq!(fs::read(&config)?, b"policy");
            edit(&config)?;
            fs::write(&binding, b"existing")?;
            paths::write_private(&binding, b"deployment")
        })
        .unwrap_err()
        .to_string();
        assert_eq!(fs::read(&config).unwrap(), b"edited");
        assert_eq!(fs::read(&binding).unwrap(), b"existing");
        assert!(error.contains(binding.to_str().unwrap()));
        assert!(error.contains(config.to_str().unwrap()));
        assert!(error.contains("move it aside before retrying"));
    }

    #[test]
    fn binding_failure_preserves_a_renamed_replacement() {
        check_binding_race(|config| {
            let replacement = config.with_extension("new");
            fs::write(&replacement, b"edited")?;
            fs::rename(replacement, config)
        });
    }

    #[test]
    fn binding_failure_preserves_same_length_edits_with_restored_mtime() {
        check_binding_race(|config| {
            let mut file = fs::File::options().write(true).open(config)?;
            let before = file.metadata()?;
            file.write_all(b"edited")?;
            file.set_modified(before.modified()?)?;
            let after = fs::metadata(config)?;
            assert_eq!(after.ino(), before.ino());
            assert_eq!(after.len(), before.len());
            assert_eq!(after.modified()?, before.modified()?);
            Ok(())
        });
    }
}

#[cfg(test)]
mod prefix_tests {
    use super::*;

    #[test]
    fn state_may_be_an_xdg_sibling_of_the_payloads_but_not_inside_them() {
        let prefix = Path::new("/home/user/.local");
        // XDG state under the supported prefix: accepted.
        assert!(!overlaps_reserved_prefix_path(
            &prefix.join("state/aw"),
            prefix
        ));
        // The immutable payload roots themselves, and anything inside them.
        for root in ["bin", "libexec", "share"] {
            assert!(overlaps_reserved_prefix_path(&prefix.join(root), prefix));
            assert!(overlaps_reserved_prefix_path(
                &prefix.join(root).join("aw"),
                prefix
            ));
        }
        // The installer's reserved registration metadata directory, and
        // anything inside it: startup would write state beside
        // `installation.json` and corrupt the locator.
        assert!(overlaps_reserved_prefix_path(
            &prefix.join(".local-packages"),
            prefix
        ));
        assert!(overlaps_reserved_prefix_path(
            &prefix.join(".local-packages/s"),
            prefix
        ));
        // The legacy metadata name and the installation lock: runtime state
        // created there breaks registration reading and later installs.
        for reserved in [".aw-packages", ".local-install.lock"] {
            assert!(overlaps_reserved_prefix_path(
                &prefix.join(reserved),
                prefix
            ));
            assert!(overlaps_reserved_prefix_path(
                &prefix.join(reserved).join("s"),
                prefix
            ));
        }
        // Not under the prefix at all: outside this helper's scope (the
        // separate starts_with gate on the configuration path covers the
        // caller's needs), so it reports no overlap.
        assert!(!overlaps_reserved_prefix_path(
            Path::new("/elsewhere/state/aw"),
            prefix
        ));
    }
}
