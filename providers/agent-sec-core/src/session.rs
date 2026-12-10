//! Persistent allocation and retirement of session identities shared with the SDK.

use crate::config::Session;
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use std::collections::{BTreeMap, BTreeSet};
use std::ffi::{CString, OsString};
use std::fs::{self, File, OpenOptions, TryLockError};
use std::io::{self, BufReader, BufWriter, Write};
use std::os::fd::FromRawFd;
use std::os::unix::ffi::{OsStrExt, OsStringExt};
use std::os::unix::fs::{MetadataExt, OpenOptionsExt, PermissionsExt};
use std::path::Path;
use std::time::Duration;

const LEGACY_VERSION: &str = "aw-sec-session-registry/v1alpha1";
const VERSION: &str = "aw-sec-session-registry/v1alpha2";
const INVALID: &str = "invalid_session_registry";
const IO: &str = "session_registry_io";

#[derive(Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
struct Registry {
    version: String,
    next_slot: u64,
    sessions: BTreeMap<String, Binding>,
}

#[derive(Serialize, Deserialize, PartialEq)]
#[serde(deny_unknown_fields)]
struct Binding {
    slot: u32,
    cwd: String,
    adapter: String,
    binding_id: String,
    instance_id: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    session_epoch: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    receipt_session_id: Option<String>,
    active: bool,
    // An unacknowledged start reserves its slot across process death and retry.
    #[serde(default, skip_serializing_if = "std::ops::Not::not")]
    pending: bool,
}

impl Binding {
    fn notify(
        &self,
        session_id: &str,
        active: bool,
        send: impl FnOnce(Value) -> Result<Value, &'static str>,
    ) -> Result<(), &'static str> {
        // Keep registry bookkeeping private when projecting the daemon request.
        let mut binding = json!({
            "slot": self.slot,
            "cwd": self.cwd,
            "adapter": self.adapter,
            "binding_id": self.binding_id,
            "instance_id": self.instance_id,
            "active": active,
        });
        if let Some(epoch) = &self.session_epoch {
            binding["session_epoch"] = json!(epoch);
        }
        let mut params = json!({
            "version": VERSION,
            "session_id": session_id,
            "binding": binding,
        });
        if self.receipt_session_id.is_none() {
            return send(params).map(|_| ());
        }
        params["require_policy_receipt"] = json!(true);
        let result = send(params)?;
        let status = if active { "installed" } else { "removed" };
        if result["status"] != status
            || result["session_id"] != session_id
            || result["slot"].as_u64() != Some(u64::from(self.slot))
        {
            return Err("session_policy_receipt_mismatch");
        }
        Ok(())
    }
}

fn private_file(path: &Path, lock: bool) -> io::Result<File> {
    let file = OpenOptions::new()
        .read(true)
        .write(lock)
        .create(lock)
        .mode(0o600)
        .custom_flags(libc::O_NOFOLLOW | libc::O_NONBLOCK)
        .open(path)?;
    let meta = file.metadata()?;
    // SAFETY: geteuid takes no arguments and has no preconditions.
    if !meta.is_file() || meta.uid() != unsafe { libc::geteuid() } || meta.mode() & 0o7777 != 0o600
    {
        return Err(io::ErrorKind::PermissionDenied.into());
    }
    Ok(file)
}

impl Registry {
    fn key(&self, instance_id: &str, session_id: &str) -> String {
        if self
            .sessions
            .get(session_id)
            .is_some_and(|binding| binding.instance_id == instance_id)
        {
            // Retain the slot and backend ID of a preexisting binding.
            session_id.to_owned()
        } else {
            // Native identifiers exclude control characters, so the separator
            // cannot occur inside either part or collide with a legacy key.
            format!("{instance_id}\0{session_id}")
        }
    }

    fn load(path: &Path) -> Result<Self, &'static str> {
        let file = match private_file(path, false) {
            Ok(file) => file,
            Err(err) if err.kind() == io::ErrorKind::NotFound => {
                return Ok(Self {
                    version: VERSION.into(),
                    next_slot: 1,
                    sessions: BTreeMap::new(),
                })
            }
            Err(_) => return Err(IO),
        };
        let mut registry: Self =
            serde_json::from_reader(BufReader::new(file)).map_err(|_| INVALID)?;
        let mut slots = BTreeSet::new();
        if !matches!(registry.version.as_str(), LEGACY_VERSION | VERSION)
            || !(1..=u64::from(u32::MAX) + 1).contains(&registry.next_slot)
            || registry.sessions.values().any(|b| {
                b.slot == 0 || u64::from(b.slot) >= registry.next_slot || !slots.insert(b.slot)
            })
        {
            return Err(INVALID);
        }
        // Old binaries reject the new key and backend-session generation contract.
        registry.version = VERSION.into();
        Ok(registry)
    }

    fn save(
        &self,
        path: &Path,
        directory: &File,
        remaining: &impl Fn() -> Result<Duration, &'static str>,
    ) -> Result<(), &'static str> {
        let template = path.with_added_extension("tmp.XXXXXX");
        let mut name = CString::new(template.as_os_str().as_bytes())
            .map_err(|_| INVALID)?
            .into_bytes_with_nul();
        // SAFETY: name is a writable NUL-terminated mkostemp template.
        let fd = unsafe { libc::mkostemp(name.as_mut_ptr().cast(), libc::O_CLOEXEC) };
        if fd < 0 {
            return Err(IO);
        }
        // SAFETY: mkostemp returned a fresh descriptor owned by this invocation.
        let tmp = unsafe { File::from_raw_fd(fd) };
        name.pop(); // Remove the terminating NUL.
        let temp_path = OsString::from_vec(name);
        let publish = || {
            tmp.set_permissions(fs::Permissions::from_mode(0o600))
                .map_err(|_| IO)?;
            let mut buffered = BufWriter::new(&tmp);
            serde_json::to_writer(&mut buffered, self).map_err(|_| IO)?;
            buffered.flush().map_err(|_| IO)?;
            tmp.sync_all().map_err(|_| IO)?;
            remaining()?; // Rename is the publication point.
            fs::rename(&temp_path, path).map_err(|_| IO)
        };
        if let Err(error) = publish() {
            let _ = fs::remove_file(&temp_path);
            return Err(error);
        }
        directory.sync_all().map_err(|_| IO)
    }

    fn update(
        &mut self,
        event: &Value,
        id: &str,
        root_instance: &str,
        notify: bool,
        receipt_session_id: Option<&str>,
    ) -> Result<bool, &'static str> {
        let agent = &event["agent"];
        let cwd = event["cwd"]
            .as_str()
            .filter(|p| Path::new(p).is_absolute() && !p.contains('\0'))
            .ok_or("invalid_session_cwd")?;
        let existing = self.sessions.get(id);
        let ending = event["name"] == "session.end";
        if ending && existing.is_none() {
            return Err("session_unknown");
        }
        let binding = Binding {
            slot: match existing {
                Some(b) => b.slot,
                None => u32::try_from(self.next_slot).map_err(|_| "session_slots_exhausted")?,
            },
            cwd: cwd.into(),
            adapter: identifier(&agent["adapter"])?.into(),
            binding_id: identifier(&agent["binding_id"])?.into(),
            instance_id: root_instance.into(),
            // A retried lifecycle delivery has its own AW callback correlation.
            // The same authenticated Scope retains the registry binding epoch.
            session_epoch: event["native"]
                .get("session_binding_epoch")
                .or_else(|| event["native"].get("session_epoch"))
                .map(identifier)
                .transpose()?
                .map(str::to_owned),
            receipt_session_id: receipt_session_id.map(str::to_owned),
            active: !notify,
            pending: notify,
        };
        if let Some(row) = self.sessions.get_mut(id) {
            if row.cwd != binding.cwd
                || row.adapter != binding.adapter
                || row.binding_id != binding.binding_id
                || row.instance_id != binding.instance_id
                || row.session_epoch != binding.session_epoch
                || row.receipt_session_id != binding.receipt_session_id
            {
                return Err("session_binding_conflict");
            }
            if ending {
                let changed = row.active || row.pending;
                row.active = false;
                row.pending = false;
                return Ok(changed);
            }
            return if row.active || row.pending {
                Ok(false)
            } else {
                Err("session_binding_conflict")
            };
        }
        self.next_slot += 1;
        self.sessions.insert(id.into(), binding);
        Ok(true)
    }
}

fn identifier(value: &Value) -> Result<&str, &'static str> {
    value
        .as_str()
        .filter(|s| !s.trim().is_empty() && s.len() <= 512 && !s.chars().any(char::is_control))
        .ok_or("invalid_session_identity")
}

pub(super) fn bind(
    config: &Session,
    event: &Value,
    identity: &Value,
    remaining: impl Fn() -> Result<Duration, &'static str>,
    notify: impl FnOnce(Value) -> Result<Value, &'static str>,
) -> Result<&'static str, &'static str> {
    let session_id = identifier(&event["session_id"])?;
    let instance_id = identifier(&identity["instance"]["instance_id"])?;
    let path = &config.registry_path;
    let parent = path.parent().ok_or(INVALID)?;
    let directory = File::open(parent).map_err(|_| IO)?;
    let meta = directory.metadata().map_err(|_| IO)?;
    // The operator provisions this directory under trusted ancestors.
    // SAFETY: geteuid takes no arguments and has no preconditions.
    if !meta.is_dir()
        || meta.uid() != unsafe { libc::geteuid() }
        || meta.mode() & 0o022 != 0
        || parent.canonicalize().map_err(|_| IO)? != parent
    {
        return Err(INVALID);
    }
    let lock = private_file(&path.with_added_extension("lock"), true).map_err(|_| IO)?;
    loop {
        let budget = remaining()?;
        match lock.try_lock() {
            Ok(()) => break,
            Err(TryLockError::WouldBlock) => {
                std::thread::sleep(budget.min(Duration::from_millis(2)))
            }
            Err(TryLockError::Error(_)) => return Err(IO),
        }
    }
    let mut registry = Registry::load(path)?;
    let key = registry.key(instance_id, session_id);
    let id = key.as_str();
    // Pin the backend generation before reserving a receipt-backed slot.
    // An identical delivery can then reuse a committed installation.
    let backend_session = identifier(&identity["session"]["binding_generation"]);
    let receipt_session_id = if config.require_policy_receipt {
        Some(backend_session?)
    } else {
        None
    };
    let changed = registry.update(
        event,
        id,
        instance_id,
        config.notify_daemon,
        receipt_session_id,
    )?;
    remaining()?;
    let start = event["name"] == "session.start";
    if changed {
        registry.save(path, &directory, &remaining)?;
    }
    let row = &registry.sessions[id];
    if row.pending && !config.notify_daemon {
        return Err("session_notification_pending");
    }
    if start && row.active && config.require_policy_receipt {
        return Ok("session_bound");
    }
    if config.notify_daemon {
        row.notify(backend_session?, start, notify)?;
        remaining()?;
        if registry.sessions[id].pending {
            let binding = registry.sessions.get_mut(id).ok_or(INVALID)?;
            binding.pending = false;
            binding.active = true;
            registry.save(path, &directory, &remaining)?;
        }
    }
    Ok(if event["name"] == "session.start" {
        "session_bound"
    } else {
        "session_ended"
    })
}

#[cfg(test)]
mod tests;
