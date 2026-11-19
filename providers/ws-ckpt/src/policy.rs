//! Provider-owned workspace bindings and private snapshot switches.

use std::{
    collections::BTreeMap,
    ffi::{CStr, OsStr, OsString},
    fs::{self, File, OpenOptions},
    io::{self, Read, Write},
    os::unix::{
        ffi::OsStrExt,
        fs::{DirBuilderExt, MetadataExt, OpenOptionsExt},
    },
    path::{Path, PathBuf},
    time::{Duration, SystemTime, UNIX_EPOCH},
};

use serde::{Deserialize, Deserializer, Serialize, Serializer};
use serde_json::json;
use tokio::time::Instant;

use crate::checkpoint::{ConfirmedWorkspace, CONFIRMATION_REQUIRED};

const LIMIT: usize = 64 * 1024;
pub(super) const TARGET_ENV: &str = "WS_CKPT_AW_TARGET";

#[derive(Default, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub(super) struct Policy {
    #[serde(default)]
    bindings: BTreeMap<String, String>,
    workspaces: BTreeMap<String, BTreeMap<String, Switch>>,
}

#[derive(Default, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
struct Switch {
    #[serde(
        serialize_with = "serialize_switch",
        deserialize_with = "deserialize_switch"
    )]
    enabled: bool,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    confirmed_workspace: Option<ConfirmedWorkspace>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    last_result: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    last_submission: Option<Submission>,
}

#[derive(Serialize, Deserialize)]
struct Submission {
    id: String,
    started_at_unix_ns: u64,
}

#[derive(Debug, Deserialize, PartialEq, Eq, Serialize)]
#[serde(deny_unknown_fields)]
pub(super) struct BindPreview {
    target: String,
    current_workspace: Option<String>,
    workspace: String,
    enabled: bool,
}

fn serialize_switch<S: Serializer>(enabled: &bool, serializer: S) -> Result<S::Ok, S::Error> {
    serializer.serialize_u8(u8::from(*enabled))
}

fn deserialize_switch<'de, D: Deserializer<'de>>(deserializer: D) -> Result<bool, D::Error> {
    match u8::deserialize(deserializer)? {
        0 => Ok(false),
        1 => Ok(true),
        _ => Err(serde::de::Error::custom("expected snapshot switch 0 or 1")),
    }
}

impl Policy {
    pub(super) fn workspace(&self, target: &str) -> Option<&str> {
        self.bindings
            .get(target)
            .map(String::as_str)
            .filter(|path| valid_workspace(path))
    }

    fn entry(&self, workspace: &str, target: &str) -> Option<&Switch> {
        self.workspaces.get(workspace)?.get(target)
    }

    pub(super) fn enabled(&self, workspace: &str, target: &str) -> bool {
        self.entry(workspace, target)
            .is_some_and(|entry| entry.enabled)
    }

    pub(super) fn confirmation(
        &self,
        workspace: &str,
        target: &str,
    ) -> Option<&ConfirmedWorkspace> {
        self.entry(workspace, target)?.confirmed_workspace.as_ref()
    }

    pub(super) fn needs_lookup(&self, workspace: &str, target: &str, id: &str) -> bool {
        self.entry(workspace, target).is_some_and(|entry| {
            entry
                .last_submission
                .as_ref()
                .is_some_and(|last| last.id == id)
                && entry.last_result.as_deref().is_some_and(|result| {
                    result.starts_with("checkpoint_created.")
                        || result.starts_with("checkpoint_present.")
                        || matches!(result, "checkpoint_skipped" | "checkpoint_unconfirmed")
                })
        })
    }

    pub(super) fn preview_bind(&self, target: &str, workspace: &str) -> BindPreview {
        BindPreview {
            target: target.to_owned(),
            current_workspace: self.workspace(target).map(str::to_owned),
            workspace: workspace.to_owned(),
            enabled: self.enabled(workspace, target),
        }
    }
}

fn invalid(reason: &'static str) -> io::Error {
    io::Error::new(io::ErrorKind::InvalidData, reason)
}

fn rejected(reason: &'static str) -> io::Error {
    io::Error::new(io::ErrorKind::InvalidInput, reason)
}

fn valid_workspace(path: &str) -> bool {
    Path::new(path).is_absolute() && !path.contains('\0')
}

/// Resolve the same policy path for Hooks and Skill commands even if their environments differ.
pub(super) fn account_policy_path() -> io::Result<PathBuf> {
    let mut record = std::mem::MaybeUninit::<libc::passwd>::uninit();
    let mut buffer = vec![0u8; 64 * 1024];
    let mut found = std::ptr::null_mut();
    // SAFETY: getpwuid_r writes to the supplied record, buffer and result pointer.
    let status = unsafe {
        libc::getpwuid_r(
            libc::geteuid(),
            record.as_mut_ptr(),
            buffer.as_mut_ptr().cast(),
            buffer.len(),
            &mut found,
        )
    };
    if status != 0 {
        return Err(io::Error::from_raw_os_error(status));
    }
    if found.is_null() {
        return Err(invalid("cannot resolve the Provider account"));
    }
    // SAFETY: the successful lookup points into the live record and lookup buffer.
    let home = unsafe {
        let directory = (*found).pw_dir;
        if directory.is_null() {
            return Err(invalid("Provider account has no home directory"));
        }
        CStr::from_ptr(directory)
    };
    let home = Path::new(OsStr::from_bytes(home.to_bytes()));
    if !home.is_absolute() {
        return Err(invalid(
            "expected an absolute Provider account home directory",
        ));
    }
    Ok(home.join(".local/state/ws-ckpt/aw-policy.json"))
}

fn private_file(file: &File) -> io::Result<()> {
    let meta = file.metadata()?;
    // SAFETY: geteuid reads process identity without dereferencing pointers.
    if !meta.is_file() || meta.uid() != unsafe { libc::geteuid() } || meta.mode() & 0o077 != 0 {
        return Err(invalid("expected an account-owned private file"));
    }
    Ok(())
}

fn load<T: for<'de> Deserialize<'de>>(file: File) -> io::Result<T> {
    private_file(&file)?;
    let mut bytes = Vec::new();
    file.take((LIMIT + 1) as u64).read_to_end(&mut bytes)?;
    if bytes.len() > LIMIT {
        return Err(invalid("configuration file exceeds size limit"));
    }
    serde_json::from_slice(&bytes).map_err(io::Error::other)
}

fn open(path: &Path) -> io::Result<File> {
    OpenOptions::new()
        .read(true)
        .custom_flags(libc::O_NOFOLLOW | libc::O_NONBLOCK)
        .open(path)
}

pub(super) fn read(path: &Path) -> io::Result<Policy> {
    match open(path) {
        Ok(file) => {
            require_private_directory(policy_directory(path)?)?;
            load(file)
        }
        Err(err) if err.kind() == io::ErrorKind::NotFound => Ok(Policy::default()),
        Err(err) => Err(err),
    }
}

pub(super) fn bind_command(args: &[OsString]) -> io::Result<()> {
    let (target, workspace, options) = match args {
        [agent_flag, target, workspace_flag, workspace, options @ ..]
            if agent_flag == "--agent" && workspace_flag == "--workspace" =>
        {
            (target, workspace, options)
        }
        [workspace_flag, workspace, agent_flag, target, options @ ..]
            if agent_flag == "--agent" && workspace_flag == "--workspace" =>
        {
            (target, workspace, options)
        }
        _ => return Err(invalid("usage: aw-provider-ws-ckpt bind --agent TARGET --workspace ABSOLUTE_PATH [--preview | --confirm-preview JSON]")),
    };
    let target = target
        .to_str()
        .filter(|name| !name.is_empty())
        .ok_or_else(|| invalid("expected a target"))?;
    let workspace = workspace
        .to_str()
        .filter(|path| valid_workspace(path))
        .ok_or_else(|| invalid("expected an absolute workspace path"))?;
    let path = account_policy_path()?;
    let expected = match options {
        [flag] if flag == "--preview" => {
            println!(
                "{}",
                serde_json::to_string(&read(&path)?.preview_bind(target, workspace))?
            );
            return Ok(());
        }
        [flag, value] if flag == "--confirm-preview" => {
            Some(serde_json::from_slice(value.as_bytes())?)
        }
        [] => None,
        _ => return Err(invalid("expected --preview or --confirm-preview JSON")),
    };
    bind(&path, target, workspace, expected.as_ref())?;
    println!("{}", json!({"target":target,"workspace":workspace}));
    Ok(())
}

pub(super) fn bind(
    path: &Path,
    target: &str,
    workspace: &str,
    expected: Option<&BindPreview>,
) -> io::Result<()> {
    if target.is_empty() || !valid_workspace(workspace) {
        return Err(invalid("expected a target and an absolute workspace path"));
    }
    fs::DirBuilder::new()
        .recursive(true)
        .mode(0o700)
        .create(policy_directory(path)?)?;
    update(path, false, |policy| {
        let current = policy.workspace(target);
        if let Some(expected) = expected {
            if &policy.preview_bind(target, workspace) != expected {
                return Err(rejected(
                    "binding preview changed; preview and confirm again",
                ));
            }
        } else if current.is_some_and(|current| current != workspace) {
            return Err(rejected(
                "switching a binding requires --preview and --confirm-preview",
            ));
        }
        if current == Some(workspace) {
            return Ok(false);
        }
        policy
            .bindings
            .insert(target.to_owned(), workspace.to_owned());
        Ok(true)
    })
}

pub(super) fn set_enabled(
    path: &Path,
    workspace: &str,
    target: &str,
    enabled: bool,
    confirmation: Option<ConfirmedWorkspace>,
) -> io::Result<()> {
    update(path, false, |policy| {
        if policy.workspace(target) != Some(workspace) {
            return Err(rejected(
                "workspace binding changed; check status and retry",
            ));
        }
        let entry = policy
            .workspaces
            .entry(workspace.to_owned())
            .or_default()
            .entry(target.to_owned())
            .or_default();
        entry.enabled = enabled;
        if let Some(confirmation) = confirmation {
            entry.confirmed_workspace = Some(confirmation);
        }
        Ok(true)
    })
}

pub(super) fn record(
    path: &Path,
    workspace: &str,
    target: &str,
    id: &str,
    started_at: SystemTime,
    result: &str,
) -> io::Result<()> {
    let started_at_unix_ns = u64::try_from(
        started_at
            .duration_since(UNIX_EPOCH)
            .map_err(io::Error::other)?
            .as_nanos(),
    )
    .map_err(io::Error::other)?;
    update(path, true, |policy| {
        let Some(entry) = policy
            .workspaces
            .get_mut(workspace)
            .and_then(|targets| targets.get_mut(target))
        else {
            return Ok(false);
        };
        // An older submission may finish after a newer one has saved its result.
        if entry
            .last_submission
            .as_ref()
            .is_some_and(|saved| saved.started_at_unix_ns >= started_at_unix_ns)
        {
            return Ok(false);
        }
        entry.last_result = Some(result.to_owned());
        entry.last_submission = Some(Submission {
            id: id.to_owned(),
            started_at_unix_ns,
        });
        Ok(true)
    })
}

fn policy_directory(path: &Path) -> io::Result<&Path> {
    path.parent()
        .ok_or_else(|| invalid("expected policy directory"))
}

fn require_private_directory(path: &Path) -> io::Result<()> {
    let meta = fs::symlink_metadata(path)?;
    // SAFETY: geteuid reads process identity without dereferencing pointers.
    if !meta.is_dir() || meta.uid() != unsafe { libc::geteuid() } || meta.mode() & 0o077 != 0 {
        return Err(invalid(
            "expected an account-owned private policy directory",
        ));
    }
    Ok(())
}

fn update(
    path: &Path,
    try_only: bool,
    change: impl FnOnce(&mut Policy) -> io::Result<bool>,
) -> io::Result<()> {
    let parent = policy_directory(path)?;
    require_private_directory(parent)?;
    let name = path
        .file_name()
        .ok_or_else(|| invalid("expected policy filename"))?;
    let sibling = |suffix: &str| {
        let mut value = name.to_os_string();
        value.push(suffix);
        parent.join(value)
    };
    let lock = OpenOptions::new()
        .write(true)
        .create(true)
        .truncate(false)
        .mode(0o600)
        .custom_flags(libc::O_NOFOLLOW | libc::O_NONBLOCK)
        .open(sibling(".lock"))?;
    private_file(&lock)?;
    if try_only {
        lock.try_lock().map_err(io::Error::from)?;
    } else {
        lock.lock()?;
    }
    let mut policy = read(path)?;
    if !change(&mut policy)? {
        return Ok(());
    }
    let bytes = serde_json::to_vec_pretty(&policy).map_err(io::Error::other)?;
    if bytes.len() > LIMIT {
        return Err(invalid("policy file exceeds size limit"));
    }
    let nonce = fs::read_to_string("/proc/sys/kernel/random/uuid")?;
    let temporary = sibling(&format!(".{}.tmp", nonce.trim()));
    let mut file = OpenOptions::new()
        .write(true)
        .create_new(true)
        .mode(0o600)
        .open(&temporary)?;
    let result = (|| {
        file.write_all(&bytes)?;
        file.sync_all()?;
        fs::rename(&temporary, path)?;
        File::open(parent)?.sync_all()
    })();
    if result.is_err() {
        let _ = fs::remove_file(temporary);
    }
    result
}

pub(super) async fn control(args: &[OsString]) -> io::Result<()> {
    let target = std::env::var(TARGET_ENV)
        .ok()
        .filter(|target| !target.is_empty())
        .ok_or_else(|| invalid("missing AW target; configure WS_CKPT_AW_TARGET"))?;
    let path = account_policy_path()?;
    match args {
        [action] if action == "status" => {}
        [action, flag, workspace, options @ ..]
            if matches!(action.to_str(), Some("enable" | "disable")) && flag == "--workspace" =>
        {
            let workspace = workspace
                .to_str()
                .filter(|path| valid_workspace(path))
                .ok_or_else(|| invalid("expected an absolute workspace path"))?;
            let enabled = action == "enable";
            let expected: Option<ConfirmedWorkspace> = match options {
                [flag, value] if enabled && flag == "--expected-registration" => {
                    Some(serde_json::from_slice(value.as_bytes())?)
                }
                [] => None,
                _ => return Err(invalid("unexpected snapshot switch arguments")),
            };
            let confirmation = if enabled {
                let deadline = Instant::now() + Duration::from_secs(3);
                Some(
                    ConfirmedWorkspace::read(Path::new("ws-ckpt"), workspace, deadline)
                        .await
                        .map_err(|reason| {
                            if reason == CONFIRMATION_REQUIRED {
                                rejected("confirm a registered workspace with a managed symlink before enabling automatic snapshots")
                            } else {
                                rejected(reason)
                            }
                        })?,
                )
            } else {
                None
            };
            if expected.is_some() && confirmation != expected {
                return Err(rejected("workspace registration changed; automatic snapshots were not enabled by this request"));
            }
            set_enabled(&path, workspace, &target, enabled, confirmation)?;
        }
        _ => {
            return Err(invalid(
                "expected policy status or policy enable|disable --workspace PATH",
            ))
        }
    }
    let policy = read(&path)?;
    let workspace = policy.workspace(&target).ok_or_else(|| {
        invalid("no workspace for this target; explicitly bind a workspace first")
    })?;
    let entry = policy.entry(workspace, &target);
    let enabled = entry.is_some_and(|entry| entry.enabled);
    let last_result = entry.and_then(|entry| entry.last_result.as_deref());
    let last_submission = entry.and_then(|entry| entry.last_submission.as_ref());
    println!(
        "{}",
        json!({
            "workspace": workspace,
            "target": target,
            "enabled": enabled,
            "last_result": last_result,
            "last_submission": last_submission,
        })
    );
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::time::Duration;

    #[test]
    fn rebinding_preserves_saved_switches_and_rejects_a_stale_write() {
        let directory = tempfile::tempdir().unwrap();
        let private = directory.path().join("state");
        fs::DirBuilder::new().mode(0o700).create(&private).unwrap();
        let file = private.join("policy.json");
        let mut saved = OpenOptions::new()
            .write(true)
            .create_new(true)
            .mode(0o600)
            .open(&file)
            .unwrap();
        saved
            .write_all(br#"{"workspaces":{"/first":{"qoder":{"enabled":1}}}}"#)
            .unwrap();

        assert!(read(&file).unwrap().workspace("qoder").is_none());
        bind(&file, "qoder", "/first", None).unwrap();
        let preview = read(&file).unwrap().preview_bind("qoder", "/second");
        bind(&file, "qoder", "/second", Some(&preview)).unwrap();
        assert!(set_enabled(&file, "/first", "qoder", false, None).is_err());
        let policy = read(&file).unwrap();
        assert_eq!(policy.workspace("qoder"), Some("/second"));
        assert!(policy.enabled("/first", "qoder"));
        assert!(!policy.enabled("/second", "qoder"));
    }

    #[test]
    fn switching_requires_a_current_preview_and_preserves_the_destination_switch() -> io::Result<()>
    {
        let root = tempfile::tempdir()?;
        let file = root.path().join("state/policy.json");
        bind(&file, "qoder", "/b", None)?;
        set_enabled(&file, "/b", "qoder", true, None)?;
        let to_a = read(&file)?.preview_bind("qoder", "/a");
        bind(&file, "qoder", "/a", Some(&to_a))?;

        let before = fs::read(&file)?;
        let to_b = read(&file)?.preview_bind("qoder", "/b");
        assert!(to_b.enabled);
        assert_eq!(to_b.current_workspace.as_deref(), Some("/a"));
        assert_eq!(
            bind(&file, "qoder", "/b", None).unwrap_err().kind(),
            io::ErrorKind::InvalidInput
        );
        bind(&file, "qoder", "/a", None)?;
        assert_eq!(fs::read(&file)?, before);

        let to_c = read(&file)?.preview_bind("qoder", "/c");
        bind(&file, "qoder", "/c", Some(&to_c))?;
        assert_eq!(
            bind(&file, "qoder", "/b", Some(&to_b)).unwrap_err().kind(),
            io::ErrorKind::InvalidInput
        );
        let from_c_to_b = read(&file)?.preview_bind("qoder", "/b");
        bind(&file, "qoder", "/b", Some(&from_c_to_b))?;
        assert!(read(&file)?.enabled("/b", "qoder"));

        set_enabled(&file, "/b", "qoder", false, None)?;
        bind(
            &file,
            "qoder",
            "/a",
            Some(&read(&file)?.preview_bind("qoder", "/a")),
        )?;
        let before = fs::read(&file)?;
        assert_eq!(
            bind(&file, "qoder", "/b", Some(&to_b)).unwrap_err().kind(),
            io::ErrorKind::InvalidInput
        );
        assert_eq!(fs::read(&file)?, before);
        Ok(())
    }

    #[test]
    fn full_policy_can_disable_and_reenable_the_switch() -> io::Result<()> {
        let root = tempfile::tempdir()?;
        let file = root.path().join("state/policy.json");
        bind(&file, "qoder", "/project", None)?;
        set_enabled(&file, "/project", "qoder", true, None)?;
        update(&file, false, |policy| {
            policy
                .workspaces
                .get_mut("/project")
                .unwrap()
                .get_mut("qoder")
                .unwrap()
                .last_result = Some(String::new());
            let padding = LIMIT - serde_json::to_vec_pretty(policy)?.len();
            policy
                .workspaces
                .get_mut("/project")
                .unwrap()
                .get_mut("qoder")
                .unwrap()
                .last_result = Some("x".repeat(padding));
            Ok(true)
        })?;
        for (enabled, encoded) in [(false, 0), (true, 1)] {
            set_enabled(&file, "/project", "qoder", enabled, None)?;
            let bytes = fs::read(&file)?;
            assert_eq!(bytes.len(), LIMIT);
            let disk: serde_json::Value = serde_json::from_slice(&bytes)?;
            assert_eq!(disk["workspaces"]["/project"]["qoder"]["enabled"], encoded);
            assert_eq!(read(&file)?.enabled("/project", "qoder"), enabled);
        }
        for invalid in ["true", "false", "2"] {
            let json = format!(r#"{{"enabled":{invalid}}}"#);
            assert!(serde_json::from_str::<Switch>(&json).is_err());
        }
        Ok(())
    }

    #[test]
    fn latest_saved_result_keeps_its_submission_on_contention_and_reordering() -> io::Result<()> {
        let root = tempfile::tempdir()?;
        let state = root.path().join("state");
        fs::DirBuilder::new().mode(0o700).create(&state)?;
        let file = state.join("policy.json");
        OpenOptions::new()
            .write(true)
            .create_new(true)
            .mode(0o600)
            .open(&file)?
            .write_all(br#"{"bindings":{"qoder":"/project"},"workspaces":{"/project":{"qoder":{"enabled":1}}}}"#)?;
        let newer = UNIX_EPOCH + Duration::from_secs(2);
        record(
            &file,
            "/project",
            "qoder",
            "newer",
            newer,
            "checkpoint_created",
        )?;

        let lock_path = file.with_extension("json.lock");
        let lock = OpenOptions::new().write(true).open(lock_path)?;
        lock.lock()?;
        let error = record(
            &file,
            "/project",
            "qoder",
            "blocked",
            newer + Duration::from_secs(1),
            "checkpoint_unconfirmed",
        )
        .unwrap_err();
        assert_eq!(error.kind(), io::ErrorKind::WouldBlock);
        lock.unlock()?;

        let older = UNIX_EPOCH + Duration::from_secs(1);
        record(
            &file,
            "/project",
            "qoder",
            "older",
            older,
            "checkpoint_unconfirmed",
        )?;
        let policy = read(&file)?;
        let entry = policy.entry("/project", "qoder").unwrap();
        assert_eq!(entry.last_result.as_deref(), Some("checkpoint_created"));
        let submission = entry.last_submission.as_ref().unwrap();
        assert_eq!(submission.id, "newer");
        assert_eq!(submission.started_at_unix_ns, 2_000_000_000);
        Ok(())
    }
}
