//! Install and remove persistent Qoder startup Hooks.
//!
//! # Startup maintenance
//!
//! Before [`install`] or [`remove`], stop Qoder and other settings writers.
//! Close all writable settings handles. Reopen the current file by path after
//! the operation. Online attachment, probes and detachment do not require this shutdown.
//!
//! The CLI lock coordinates only setup and removal in the same startup directory.
//! Callers must serialize these operations and leave AW's temporary files untouched.
//! Cleanup can restore a replacement at the original descriptor path without
//! overwriting a newer file. AW cannot guarantee recovery of concurrent writes,
//! including writes through old handles or replacements of internal temporary files.
//!
//! Both operations reject conflicts detected before publication. After an exchange,
//! AW retains the displaced settings and reports their path if directory sync or
//! safe reading fails, or if the bytes differ from the original.

use crate::{Error, Result};
use serde_json::{json, Value};
use std::path::Path;

/// Prepare the Qoder process whose pre-installed hooks own both session boundaries.
pub fn prepare(
    input: crate::LaunchInput,
    cancelled: &std::sync::atomic::AtomicBool,
) -> Result<Box<dyn crate::PreparedLaunch>> {
    use crate::Adapter;
    crate::qoder::Qoder { startup: true }.prepare(input, cancelled)
}

/// Generate exec-form startup callbacks without a pre-existing runtime binding.
///
/// # Errors
/// Reject invalid native Hook settings.
pub fn groups(executable: &Path, descriptor: &Path, sequential: Option<bool>) -> Result<Value> {
    let (mut groups, _) =
        crate::qoder::reload::generate(json!({}), executable, descriptor, sequential)?;
    for (event, entries) in groups["hooks"]
        .as_object_mut()
        .ok_or("missing Hook groups")?
    {
        for group in entries.as_array_mut().ok_or("invalid Hook entries")? {
            for hook in group["hooks"].as_array_mut().ok_or("invalid Hooks")? {
                hook["args"] = json!(["qoder-bootstrap", "--descriptor", descriptor]);
                if event == "SessionStart" {
                    // Allow binding preparation and the bounded session policy to finish.
                    hook["timeout"] = json!(105);
                }
                if event == "SessionEnd" {
                    hook["timeout"] = json!(75);
                }
            }
        }
    }
    Ok(groups)
}

fn read_settings(settings: &Path) -> Result<Value> {
    match super::files::read(settings) {
        Ok(bytes) => Ok(serde_json::from_slice(&bytes)?),
        Err(Error::Io(error)) if error.kind() == std::io::ErrorKind::NotFound => Ok(json!({})),
        Err(error) => Err(error),
    }
}

/// Check whether any native Hook still uses the startup descriptor in these groups.
///
/// # Errors
/// Reject unsafe or unreadable settings.
pub fn references_descriptor(settings: &Path, groups: &Value) -> Result<bool> {
    Ok(super::references_owned_binding(
        &read_settings(settings)?["hooks"],
        groups,
    ))
}

fn merge(value: &mut Value, groups: &Value) -> Result<()> {
    // Edited groups can still invoke the descriptor even when no group matches exactly.
    if super::references_owned_binding(&value["hooks"], groups) {
        return Err(Error::AlreadyInstalled);
    }
    super::merge(value, groups)
}

/// Check the proposed merge before making the descriptor visible to existing Hooks.
///
/// # Errors
/// Reject unsafe settings, invalid groups and references to the same descriptor.
pub fn check_install(settings: &Path, groups: &Value) -> Result<()> {
    merge(&mut read_settings(settings)?, groups)
}

/// Merge the supplied startup groups with existing settings and callbacks.
///
/// Follow the [startup maintenance requirements](index.html#startup-maintenance).
///
/// # Errors
/// Reject unsafe files, duplicate groups, disabled Hooks and detected conflicts.
/// Only [`Error::AfterPublication`] indicates a failure after the settings became visible.
pub fn install(settings: &Path, groups: &Value) -> Result<()> {
    if settings.try_exists()? {
        super::files::update(settings, |value| merge(value, groups))
    } else {
        let mut value = json!({});
        merge(&mut value, groups)?;
        super::files::create(settings, &serde_json::to_vec(&value)?)
    }
}

/// Remove the exact startup groups and preserve unrelated settings.
///
/// Follow the [startup maintenance requirements](index.html#startup-maintenance).
///
/// # Errors
/// Reject unsafe files, changed owned groups or detected conflicts.
/// [`Error::AfterPublication`] indicates a failure after the settings became visible.
pub fn remove(settings: &Path, groups: &Value) -> Result<()> {
    super::Registration::remove_qoder_groups(settings, groups)
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::fs;

    #[test]
    fn install_rechecks_the_settings_after_preflight() {
        let root = tempfile::tempdir().unwrap();
        let settings = root.path().join("settings.json");
        let descriptor = root.path().join("startup.json");
        let groups = groups(Path::new("/aw"), &descriptor, None).unwrap();
        check_install(&settings, &groups).unwrap();
        super::super::files::create(&settings, br#"{"disableAllHooks":true}"#).unwrap();
        assert!(matches!(
            install(&settings, &groups),
            Err(Error::Invalid(_))
        ));
        let edited = json!({"hooks":{"Other":[{"args":[descriptor]}]}}).to_string();
        fs::write(&settings, &edited).unwrap();
        assert!(matches!(
            install(&settings, &groups),
            Err(Error::AlreadyInstalled)
        ));
        assert_eq!(fs::read_to_string(settings).unwrap(), edited);
    }
}
