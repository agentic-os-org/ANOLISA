//! Private configuration publication for selected Agents and explicit policy templates.

use crate::{filesystem as paths, require, Result};
mod installed;
mod template;
mod templates;

use serde_json::Value;
use std::{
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
    let binding_path = settings.config.with_extension("deployment.json");
    let capabilities = match &settings.policy {
        Policy::None => Value::Object(Default::default()),
        Policy::Template { definition, .. } => definition
            .get("capabilities")
            .cloned()
            .unwrap_or_else(|| Value::Object(Default::default())),
        Policy::Command { .. } => {
            return Err(crate::Error::Invalid(
                "custom command Hooks retain aw/v1alpha1 configuration".into(),
            ));
        }
    };
    let shell = capabilities.get("shell_scan").is_some();
    let compression = capabilities.get("tool_output_compression").is_some();
    configure_using(
        settings,
        |config, yaml| {
            let mut bound = aw_config::parse_value(yaml)
                .map_err(|error| crate::Error::Invalid(error.to_string()))?;
            require(
                capabilities.as_object().is_some_and(|capabilities| {
                    !capabilities.is_empty() || bound["spec"]["events"] == serde_json::json!({})
                }),
                "short policy templates must declare their enabled capabilities",
            )?;
            bound["spec"]["events"] = Value::Object(Default::default());
            let deployment = serde_json::json!({
                "apiVersion":"aw-deployment/v1alpha1",
                "configuration":bound,
                "capabilities":capabilities,
            });
            let mut deployment_bytes = serde_json::to_vec_pretty(&deployment)?;
            deployment_bytes.push(b'\n');
            aw_config::Deployment::parse(&deployment_bytes)
                .map_err(|error| crate::Error::Invalid(error.to_string()))?;
            let mut policy = if shell || compression {
                b"apiVersion: aw/v1alpha2\npolicies:\n".to_vec()
            } else {
                b"apiVersion: aw/v1alpha2\npolicies: {}\n".to_vec()
            };
            if shell {
                policy.extend_from_slice(b"  shell_scan: enforce\n");
            }
            if compression {
                policy.extend_from_slice(b"  tool_output_compression: best_effort\n");
            }
            aw_config::ShortPolicy::parse(&policy)
                .map_err(|error| crate::Error::Invalid(error.to_string()))?;
            paths::write_private(&binding_path, &deployment_bytes)?;
            if let Err(error) = paths::write_private(config, &policy) {
                let _ = std::fs::remove_file(&binding_path);
                return Err(error);
            }
            Ok(())
        },
        true,
    )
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
    for path in [*config, *state] {
        paths::absolute(path)?;
    }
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
    socket_length("AW state", &state.join("aw.sock"))?;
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
        entrypoint(path, access, permission)?;
    }
    if let Policy::Command { argv, .. } = policy {
        if let Some(program) = argv.first() {
            entrypoint(Path::new(program), libc::X_OK, "executable")?;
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

fn entrypoint(path: &Path, access: i32, permission: &str) -> Result<()> {
    require(
        path.is_absolute() && path.is_file(),
        format!(
            "Agent entrypoint must be an existing absolute file: {}",
            path.display()
        ),
    )?;
    let name = std::ffi::CString::new(path.as_os_str().as_bytes())
        .map_err(|error| std::io::Error::new(std::io::ErrorKind::InvalidInput, error))?;
    // SAFETY: name is NUL-terminated and live; use the launcher's effective identity.
    require(
        unsafe { libc::faccessat(libc::AT_FDCWD, name.as_ptr(), access, libc::AT_EACCESS) } == 0,
        format!(
            "Agent entrypoint must be {permission} by the current user: {}",
            path.display()
        ),
    )?;
    Ok(())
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
