//! Per-generation refresh slots and the local login-state commit protocol.
//!
//! The active selection lives in a dedicated local state file that older
//! versions ignore; `[ai]` and the original credential sources stay untouched.

use std::fs::{self, OpenOptions};
use std::io::Write;
use std::path::{Path, PathBuf};
use std::sync::Arc;

use fs2::FileExt;
use serde::{Deserialize, Serialize};

use super::contract::{AccountId, OAuthError};

const LOCK_FILE: &str = "oauth-state.lock";
const COMMIT_KEY_FILE: &str = "oauth-commit.key";
const USER_CONFIG_FILE: &str = "config.toml";

fn state_digest(state: &OAuthLocalState, salt: &[u8]) -> Result<String, OAuthError> {
    use hmac::Mac;
    let bytes = serde_json::to_vec(state).map_err(|_| OAuthError::StateUnavailable)?;
    let mut digest = hmac::Hmac::<sha2::Sha256>::new_from_slice(salt)
        .map_err(|_| OAuthError::StateUnavailable)?;
    digest.update(&bytes);
    Ok(hex::encode(digest.finalize().into_bytes()))
}

pub(super) type ProviderConfigVersion = sha2::digest::Output<sha2::Sha256>;
pub(super) struct ConfirmedGrant<'a> {
    pub account_id: &'a AccountId,
    pub config_version: ProviderConfigVersion,
}

#[derive(Clone, Debug, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct CommitPlan {
    pub writer_pid: u32,
    pub generation: u64,
    pub slot: String,
    pub starting_sha256: String,
    pub candidate_sha256: String,
}

#[cfg(test)]
tokio::task_local! { pub(crate) static FAIL_STATE_WRITE: (); }
#[cfg(test)]
tokio::task_local! { static BEFORE_STATE_REPLACE: Box<dyn Fn()>; }
#[cfg(test)]
tokio::task_local! { static FAIL_STATE_SYNC: (); }
#[cfg(test)]
tokio::task_local! { static SYSTEM_CONFIG_PATH: PathBuf; }
#[cfg(test)]
tokio::task_local! { static TEST_KEYCHAIN_FAILURE: (); }

/// OS secret storage boundary for per-attempt refresh slots.
pub trait OAuthSecretBackend: Send + Sync {
    /// Stores a refresh token under a unique slot key.
    fn set(&self, slot: &str, refresh_token: &str) -> Result<(), OAuthError>;
    /// Reads a slot without exposing it to logs or registry views.
    fn get(&self, slot: &str) -> Result<Option<String>, OAuthError>;
    /// Removes a slot; missing slots are not an error.
    fn delete(&self, slot: &str) -> Result<(), OAuthError>;
}

/// Production backend in the environment-isolated `cosh-ng.oauth*` namespace.
pub struct KeyringOAuthBackend;

impl KeyringOAuthBackend {
    fn entry(slot: &str) -> Result<keyring::Entry, OAuthError> {
        keyring::Entry::new(
            super::contract::keyring_service(),
            &format!("refresh/{slot}"),
        )
        .map_err(|_| OAuthError::SecretStoreUnavailable)
    }

    fn unavailable(operation: &str, _error: keyring::Error) -> OAuthError {
        tracing::warn!(
            operation,
            code = OAuthError::SecretStoreUnavailable.code(),
            "oauth keychain operation failed"
        );
        OAuthError::SecretStoreUnavailable
    }
}

impl OAuthSecretBackend for KeyringOAuthBackend {
    fn set(&self, slot: &str, refresh_token: &str) -> Result<(), OAuthError> {
        #[cfg(test)]
        if TEST_KEYCHAIN_FAILURE.try_with(|_| ()).is_ok() {
            return Err(Self::unavailable(
                "set",
                keyring::Error::BadEncoding(b"canary-secret".to_vec()),
            ));
        }
        Self::entry(slot)?
            .set_password(refresh_token)
            .map_err(|error| Self::unavailable("set", error))
    }

    fn get(&self, slot: &str) -> Result<Option<String>, OAuthError> {
        #[cfg(test)]
        if TEST_KEYCHAIN_FAILURE.try_with(|_| ()).is_ok() {
            return Err(Self::unavailable(
                "get",
                keyring::Error::BadEncoding(b"canary-secret".to_vec()),
            ));
        }
        match Self::entry(slot)?.get_password() {
            Ok(value) => Ok(Some(value)),
            Err(keyring::Error::NoEntry) => Ok(None),
            Err(error) => Err(Self::unavailable("get", error)),
        }
    }

    fn delete(&self, slot: &str) -> Result<(), OAuthError> {
        #[cfg(test)]
        if TEST_KEYCHAIN_FAILURE.try_with(|_| ()).is_ok() {
            return Err(Self::unavailable(
                "delete",
                keyring::Error::BadEncoding(b"canary-secret".to_vec()),
            ));
        }
        match Self::entry(slot)?.delete_password() {
            Ok(()) | Err(keyring::Error::NoEntry) => Ok(()),
            Err(error) => Err(Self::unavailable("delete", error)),
        }
    }
}

/// Currently committed login pointer.
#[derive(Clone, Debug, Serialize, Deserialize, PartialEq, Eq)]
pub struct ActiveLogin {
    /// Monotonic login generation bound to sessions and history.
    pub generation: u64,
    /// Unique secure-slot key holding this login's refresh token.
    pub slot: String,
    /// Native application id observed in the verified authorization URL.
    pub client_id: String,
    /// Commit timestamp (non-sensitive).
    pub committed_at: String,
}

/// Local selection state older versions ignore; `[ai]` stays untouched.
#[derive(Clone, Debug, Default, Serialize, Deserialize, PartialEq, Eq)]
pub struct OAuthLocalState {
    /// Envelope schema version.
    pub schema: u32,
    /// Monotonic commit counter fencing concurrent attempts.
    pub counter: u64,
    /// Sticky user selection: survives deactivation so requests never fall
    /// back to environment AK implicitly; cleared only by explicit logout.
    #[serde(default)]
    pub selected: bool,
    /// Committed login, absent after logout or deactivation.
    pub active: Option<ActiveLogin>,
    /// `[ai].active_provider` snapshot at commit time.
    pub provider_snapshot: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    confirmed_account: Option<ConfirmedAccount>,
}

#[derive(Clone, Serialize, Deserialize, PartialEq, Eq)]
struct ConfirmedAccount {
    client_id: String,
    account_id: String,
}

impl std::fmt::Debug for ConfirmedAccount {
    fn fmt(&self, formatter: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        formatter.write_str("ConfirmedAccount([REDACTED])")
    }
}

impl OAuthLocalState {
    pub(super) fn confirmed_account(
        &self,
        client_id: &str,
        provider_snapshot: Option<&str>,
    ) -> Option<AccountId> {
        self.confirmed_account
            .as_ref()
            .filter(|binding| {
                self.selected
                    && self.provider_snapshot.as_deref() == provider_snapshot
                    && binding.client_id == client_id
                    && self
                        .active
                        .as_ref()
                        .is_none_or(|login| login.client_id == client_id)
            })
            .and_then(|binding| AccountId::parse(&binding.account_id).ok())
    }
}

/// Atomic login-state commits plus secure-slot lifecycle.
pub struct OAuthStore {
    dir: PathBuf,
    backend: Arc<dyn OAuthSecretBackend>,
}

impl OAuthStore {
    /// Computes a non-secret history domain for one local login slot.
    pub fn history_domain(&self, client_id: &str, slot: &str) -> Result<String, OAuthError> {
        history_domain(&self.dir, super::contract::bound_host(), client_id, slot)
    }

    /// Returns the active binding only for a committed, confirmed account.
    pub fn confirmed_login_binding(
        &self,
        provider_snapshot: Option<&str>,
    ) -> Result<Option<(u64, String)>, OAuthError> {
        let state = self.read_state()?;
        if let Some(login) = state.active.as_ref().filter(|login| {
            super::contract::expected_client_id().is_none_or(|expected| expected == login.client_id)
                && state
                    .confirmed_account(&login.client_id, provider_snapshot)
                    .is_some()
        }) {
            let domain = self.history_domain(&login.client_id, &login.slot)?;
            return Ok(Some((login.generation, domain)));
        }
        Ok(None)
    }
    /// Opens the store rooted at the configuration directory.
    pub fn new(dir: &Path, backend: Arc<dyn OAuthSecretBackend>) -> Self {
        Self {
            dir: dir.to_path_buf(),
            backend,
        }
    }

    fn state_path(&self) -> PathBuf {
        self.dir.join(super::contract::state_file_name())
    }

    pub(super) fn provider_config_version(&self) -> Result<ProviderConfigVersion, OAuthError> {
        use sha2::{Digest, Sha256};

        let system_path = PathBuf::from("/etc/copilot-shell/config.toml");
        #[cfg(test)]
        let system_path = SYSTEM_CONFIG_PATH
            .try_with(Clone::clone)
            .unwrap_or(system_path);
        let mut digest = Sha256::new();
        for path in [&system_path, &self.dir.join(USER_CONFIG_FILE)] {
            let content = crate::config_file::read_existing(path)
                .map_err(|_| OAuthError::StateUnavailable)?;
            digest.update(content.len().to_le_bytes());
            digest.update(content.as_bytes());
        }
        for name in ["COSH_AI_PROVIDER", "COSH_MODEL"] {
            match std::env::var(name) {
                Ok(value) => {
                    digest.update([1]);
                    digest.update(value.len().to_le_bytes());
                    digest.update(value.as_bytes());
                }
                Err(std::env::VarError::NotPresent) => digest.update([0]),
                Err(_) => return Err(OAuthError::StateUnavailable),
            }
        }
        Ok(digest.finalize())
    }

    /// Pure read: never triggers a refresh or writes anything.
    pub fn read_state(&self) -> Result<OAuthLocalState, OAuthError> {
        match fs::read(self.state_path()) {
            Ok(bytes) => {
                let state: OAuthLocalState =
                    serde_json::from_slice(&bytes).map_err(|_| OAuthError::StateUnavailable)?;
                if state.schema != 1 {
                    return Err(OAuthError::StateUnavailable);
                }
                Ok(state)
            }
            Err(error) if error.kind() == std::io::ErrorKind::NotFound => Ok(OAuthLocalState {
                schema: 1,
                ..Default::default()
            }),
            Err(_) => Err(OAuthError::StateUnavailable),
        }
    }

    fn lock(&self) -> Result<fs::File, OAuthError> {
        fs::create_dir_all(&self.dir).map_err(|_| OAuthError::StateUnavailable)?;
        let mut options = OpenOptions::new();
        #[cfg(unix)]
        {
            use std::os::unix::fs::OpenOptionsExt;
            options.mode(0o600).custom_flags(nix::libc::O_NOFOLLOW);
        }
        let file = options
            .create(true)
            .read(true)
            .write(true)
            .truncate(false)
            .open(self.dir.join(LOCK_FILE))
            .map_err(|_| OAuthError::StateUnavailable)?;
        file.lock_exclusive()
            .map_err(|_| OAuthError::StateUnavailable)?;
        let metadata = file.metadata().map_err(|_| OAuthError::StateUnavailable)?;
        if !metadata.is_file() {
            return Err(OAuthError::StateUnavailable);
        }
        #[cfg(unix)]
        {
            use std::os::unix::fs::MetadataExt;
            if metadata.nlink() != 1 || metadata.uid() != nix::unistd::geteuid().as_raw() {
                return Err(OAuthError::StateUnavailable);
            }
        }
        Ok(file)
    }

    fn write_state(
        &self,
        state: &OAuthLocalState,
        before_replace: impl FnOnce() -> Result<(), OAuthError>,
    ) -> Result<(), OAuthError> {
        #[cfg(test)]
        if FAIL_STATE_WRITE.try_with(|_| ()).is_ok() {
            return Err(OAuthError::StateUnavailable);
        }
        let bytes = serde_json::to_vec_pretty(state).map_err(|_| OAuthError::StateUnavailable)?;
        let tmp = self.dir.join(format!(
            "{}.tmp-{}",
            super::contract::state_file_name(),
            uuid::Uuid::new_v4()
        ));
        let mut options = OpenOptions::new();
        options.write(true).create_new(true);
        #[cfg(unix)]
        {
            use std::os::unix::fs::OpenOptionsExt;
            options.mode(0o600);
        }
        let mut file = options
            .open(&tmp)
            .map_err(|_| OAuthError::StateUnavailable)?;
        let result = (|| {
            file.write_all(&bytes)
                .and_then(|_| {
                    #[cfg(test)]
                    if FAIL_STATE_SYNC.try_with(|_| ()).is_ok() {
                        return Err(std::io::Error::other("synthetic sync failure"));
                    }
                    file.sync_all()
                })
                .map_err(|_| OAuthError::StateUnavailable)?;
            drop(file);
            #[cfg(test)]
            let _ = BEFORE_STATE_REPLACE.try_with(|hook| hook());
            before_replace()?;
            fs::rename(&tmp, self.state_path()).map_err(|_| OAuthError::StateUnavailable)
        })();
        if result.is_err() {
            let _ = fs::remove_file(&tmp);
        }
        result
    }

    fn commit_key(&self, initialize: bool) -> Result<Vec<u8>, OAuthError> {
        use std::io::Read;
        let mut options = OpenOptions::new();
        options.read(true);
        #[cfg(unix)]
        {
            use std::os::unix::fs::OpenOptionsExt;
            options.custom_flags(nix::libc::O_NOFOLLOW);
        }
        match options.open(self.dir.join(COMMIT_KEY_FILE)) {
            Ok(mut file) => {
                let metadata = file.metadata().map_err(|_| OAuthError::StateUnavailable)?;
                if !metadata.is_file() {
                    return Err(OAuthError::StateUnavailable);
                }
                #[cfg(unix)]
                {
                    use std::os::unix::fs::MetadataExt;
                    if metadata.nlink() != 1
                        || metadata.uid() != nix::unistd::geteuid().as_raw()
                        || metadata.mode() & 0o077 != 0
                    {
                        return Err(OAuthError::StateUnavailable);
                    }
                }
                let mut key = Vec::new();
                std::io::Read::by_ref(&mut file)
                    .take(33)
                    .read_to_end(&mut key)
                    .map_err(|_| OAuthError::StateUnavailable)?;
                if key.len() != 32 {
                    return Err(OAuthError::StateUnavailable);
                }
                Ok(key)
            }
            Err(error) if initialize && error.kind() == std::io::ErrorKind::NotFound => {
                let mut key = Vec::from(uuid::Uuid::new_v4().as_bytes());
                key.extend_from_slice(uuid::Uuid::new_v4().as_bytes());
                let temporary = self
                    .dir
                    .join(format!("{COMMIT_KEY_FILE}.tmp-{}", uuid::Uuid::new_v4()));
                let mut options = OpenOptions::new();
                options.create_new(true).write(true);
                #[cfg(unix)]
                {
                    use std::os::unix::fs::OpenOptionsExt;
                    options.mode(0o600);
                }
                let result = (|| {
                    let mut file = options
                        .open(&temporary)
                        .map_err(|_| OAuthError::StateUnavailable)?;
                    file.write_all(&key)
                        .and_then(|_| file.sync_all())
                        .map_err(|_| OAuthError::StateUnavailable)?;
                    fs::rename(&temporary, self.dir.join(COMMIT_KEY_FILE))
                        .map_err(|_| OAuthError::StateUnavailable)?;
                    Ok(key)
                })();
                if result.is_err() {
                    let _ = fs::remove_file(temporary);
                }
                result
            }
            Err(_) => Err(OAuthError::StateUnavailable),
        }
    }

    /// Write the candidate slot first, then atomically swap only the OAuth
    /// pointer under the config lock. Returns the replaced login, if any.
    pub fn commit_login(
        &self,
        starting: &OAuthLocalState,
        client_id: &str,
        refresh_token: &str,
        provider_snapshot: Option<String>,
    ) -> Result<(ActiveLogin, Option<ActiveLogin>), OAuthError> {
        self.commit_login_with_cancel(
            starting,
            (client_id, None),
            refresh_token,
            provider_snapshot,
            None,
            None,
        )
    }

    /// Rechecks cancellation and the caller's deadline under the commit lock.
    pub(super) fn commit_login_with_cancel(
        &self,
        starting: &OAuthLocalState,
        account: (&str, Option<ConfirmedGrant<'_>>),
        refresh_token: &str,
        provider_snapshot: Option<String>,
        cancel: Option<&tokio::sync::watch::Receiver<bool>>,
        deadline: Option<tokio::time::Instant>,
    ) -> Result<(ActiveLogin, Option<ActiveLogin>), OAuthError> {
        self.commit_login_observed(
            starting,
            account,
            refresh_token,
            provider_snapshot,
            cancel,
            deadline,
            |_| Ok(()),
        )
    }

    pub(super) fn commit_login_observed(
        &self,
        starting: &OAuthLocalState,
        account: (&str, Option<ConfirmedGrant<'_>>),
        refresh_token: &str,
        provider_snapshot: Option<String>,
        cancel: Option<&tokio::sync::watch::Receiver<bool>>,
        deadline: Option<tokio::time::Instant>,
        observe: impl FnOnce(&CommitPlan) -> Result<(), OAuthError>,
    ) -> Result<(ActiveLogin, Option<ActiveLogin>), OAuthError> {
        let (client_id, confirmed) = account;
        let check_commit_allowed = || {
            if cancel.is_some_and(|cancel| *cancel.borrow() || cancel.has_changed().is_err()) {
                return Err(OAuthError::Cancelled);
            }
            if deadline.is_some_and(|deadline| tokio::time::Instant::now() >= deadline) {
                return Err(OAuthError::Timeout);
            }
            if let Some(grant) = confirmed.as_ref() {
                if self.provider_config_version()? != grant.config_version {
                    return Err(OAuthError::GenerationChanged);
                }
            }
            Ok(())
        };
        check_commit_allowed()?;
        let salt = {
            let _lock = self.lock()?;
            self.commit_key(true)?
        };
        let candidate = format!("candidate-{}", uuid::Uuid::new_v4());
        let generation = starting
            .counter
            .checked_add(1)
            .ok_or(OAuthError::StateUnavailable)?;
        let login = ActiveLogin {
            generation,
            slot: candidate.clone(),
            client_id: client_id.to_owned(),
            committed_at: chrono::Utc::now().to_rfc3339(),
        };
        let next = OAuthLocalState {
            schema: 1,
            counter: generation,
            selected: true,
            active: Some(login.clone()),
            provider_snapshot,
            confirmed_account: confirmed.as_ref().map(|grant| ConfirmedAccount {
                client_id: client_id.to_owned(),
                account_id: grant.account_id.as_str().to_owned(),
            }),
        };
        observe(&CommitPlan {
            writer_pid: std::process::id(),
            generation,
            slot: candidate.clone(),
            starting_sha256: state_digest(starting, &salt)?,
            candidate_sha256: state_digest(&next, &salt)?,
        })?;
        if let Err(error) = self.backend.set(&candidate, refresh_token) {
            let _ = self.backend.delete(&candidate);
            return Err(error);
        }
        let result = (|| {
            let _config_guard = if let Some(grant) = confirmed.as_ref() {
                let guard = crate::config_file::lock(&self.dir, false)
                    .map_err(|_| OAuthError::StateUnavailable)?;
                if self.provider_config_version()? != grant.config_version {
                    return Err(OAuthError::GenerationChanged);
                }
                Some(guard)
            } else {
                None
            };
            let _guard = self.lock()?;
            check_commit_allowed()?;
            let current = self.read_state()?;
            if &current != starting {
                return Err(OAuthError::GenerationChanged);
            }
            check_commit_allowed()?;
            self.write_state(&next, check_commit_allowed)?;
            Ok((login, current.active))
        })();
        match result {
            Ok((login, replaced)) => {
                if let Some(previous) = &replaced {
                    let _ = self.backend.delete(&previous.slot);
                }
                Ok((login, replaced))
            }
            Err(error) => {
                let _ = self.backend.delete(&candidate);
                Err(error)
            }
        }
    }

    pub fn resolve_commit(&self, plan: &CommitPlan) -> Result<&'static str, OAuthError> {
        if plan.writer_pid == 0
            || plan.writer_pid > i32::MAX as u32
            || plan.generation == 0
            || plan
                .slot
                .strip_prefix("candidate-")
                .and_then(|slot| uuid::Uuid::parse_str(slot).ok())
                .is_none_or(|slot| slot.is_nil())
            || [&plan.starting_sha256, &plan.candidate_sha256]
                .iter()
                .any(|digest| {
                    digest.len() != 64 || !digest.bytes().all(|byte| byte.is_ascii_hexdigit())
                })
        {
            return Err(OAuthError::InvalidParameter);
        }
        if nix::sys::signal::kill(nix::unistd::Pid::from_raw(plan.writer_pid as i32), None)
            != Err(nix::errno::Errno::ESRCH)
        {
            return Err(OAuthError::Unavailable);
        }
        let mut options = OpenOptions::new();
        options.read(true);
        #[cfg(unix)]
        {
            use std::os::unix::fs::OpenOptionsExt;
            options.custom_flags(nix::libc::O_NOFOLLOW);
        }
        let guard = options
            .open(self.dir.join(LOCK_FILE))
            .map_err(|_| OAuthError::StateUnavailable)?;
        guard
            .lock_shared()
            .map_err(|_| OAuthError::StateUnavailable)?;
        let metadata = guard.metadata().map_err(|_| OAuthError::StateUnavailable)?;
        if !metadata.is_file() {
            return Err(OAuthError::StateUnavailable);
        }
        #[cfg(unix)]
        {
            use std::os::unix::fs::MetadataExt;
            if metadata.nlink() != 1 || metadata.uid() != nix::unistd::geteuid().as_raw() {
                return Err(OAuthError::StateUnavailable);
            }
        }
        let salt = self.commit_key(false)?;
        let current = self.read_state()?;
        let digest = state_digest(&current, &salt)?;
        if digest == plan.starting_sha256 && current.counter.checked_add(1) == Some(plan.generation)
        {
            return Ok("not_committed");
        }
        if digest == plan.candidate_sha256
            && current
                .active
                .as_ref()
                .is_some_and(|login| login.generation == plan.generation && login.slot == plan.slot)
        {
            return Ok("committed");
        }
        if current.counter >= plan.generation {
            return Ok("superseded");
        }
        Err(OAuthError::StateUnavailable)
    }

    /// Commit the invalidation marker first, then clean the previously active
    /// slot. Returns the removed login so the caller can attempt remote revoke.
    pub fn commit_logout(&self) -> Result<Option<ActiveLogin>, OAuthError> {
        self.commit_logout_matching(None)
    }

    /// Commits logout only if the observed selection is still current.
    pub fn commit_logout_if_current(
        &self,
        expected: &OAuthLocalState,
    ) -> Result<Option<ActiveLogin>, OAuthError> {
        self.commit_logout_matching(Some(expected))
    }

    fn commit_logout_matching(
        &self,
        expected: Option<&OAuthLocalState>,
    ) -> Result<Option<ActiveLogin>, OAuthError> {
        let _guard = self.lock()?;
        let current = self.read_state()?;
        if expected.is_some_and(|expected| expected != &current) {
            return Err(OAuthError::GenerationChanged);
        }
        let removed = current.active.clone();
        if removed.is_none() && !current.selected {
            return Ok(None);
        }
        let next = OAuthLocalState {
            schema: 1,
            counter: current
                .counter
                .checked_add(1)
                .ok_or(OAuthError::StateUnavailable)?,
            selected: false,
            active: None,
            provider_snapshot: current.provider_snapshot,
            confirmed_account: None,
        };
        self.write_state(&next, || Ok(()))?;
        if let Some(removed) = &removed {
            let _ = self.backend.delete(&removed.slot);
        }
        Ok(removed)
    }

    /// Deactivate a generation only while it is still the current one; late
    /// results after logout or account switch must not touch newer state.
    pub fn deactivate_generation(&self, generation: u64) -> Result<bool, OAuthError> {
        self.deactivate_matching(generation, None)
    }

    /// Deactivates only the exact login captured by the requesting provider.
    pub fn deactivate_login(&self, login: &ActiveLogin) -> Result<bool, OAuthError> {
        self.deactivate_matching(login.generation, Some(login))
    }

    fn deactivate_matching(
        &self,
        generation: u64,
        login: Option<&ActiveLogin>,
    ) -> Result<bool, OAuthError> {
        let _guard = self.lock()?;
        let current = self.read_state()?;
        if current.active.as_ref().map(|login| login.generation) != Some(generation) {
            return Ok(false);
        }
        if login.is_some_and(|login| current.active.as_ref() != Some(login)) {
            return Ok(false);
        }
        let next = OAuthLocalState {
            schema: 1,
            counter: current
                .counter
                .checked_add(1)
                .ok_or(OAuthError::StateUnavailable)?,
            selected: current.selected,
            active: None,
            provider_snapshot: current.provider_snapshot,
            confirmed_account: current.confirmed_account,
        };
        self.write_state(&next, || Ok(()))?;
        let _ = self.backend.delete(&current.active.unwrap().slot);
        Ok(true)
    }

    /// Reads the refresh token only while the generation is still current and
    /// the user selection still points at it; a deselected state must not hand
    /// out a refresh token any more than `load_login_refresh` does.
    pub fn load_refresh(&self, generation: u64) -> Result<Option<String>, OAuthError> {
        let state = self.read_state()?;
        match state.active {
            Some(login) if state.selected && login.generation == generation => {
                self.backend.get(&login.slot)
            }
            _ => Ok(None),
        }
    }

    /// Reads only the secure slot belonging to the captured login pointer.
    pub fn load_login_refresh(&self, login: &ActiveLogin) -> Result<Option<String>, OAuthError> {
        let state = self.read_state()?;
        if state.active.as_ref() != Some(login) || !state.selected {
            return Err(OAuthError::GenerationChanged);
        }
        self.backend.get(&login.slot)
    }
}

fn history_domain(
    directory: &Path,
    host: &str,
    application: &str,
    slot: &str,
) -> Result<String, OAuthError> {
    use sha2::{Digest, Sha256};
    let directory = directory
        .canonicalize()
        .map_err(|_| OAuthError::StateUnavailable)?;
    let mut digest = Sha256::new();
    for component in [
        directory.as_os_str().as_encoded_bytes(),
        host.as_bytes(),
        application.as_bytes(),
        slot.as_bytes(),
    ] {
        digest.update((component.len() as u64).to_le_bytes());
        digest.update(component);
    }
    Ok(hex::encode(digest.finalize()))
}

#[cfg(test)]
library_tests! {
mod tests {
    use super::*;

    #[test]
    fn keychain_failure_logs_never_include_backend_payload_bytes() {
        let directory = tempfile::tempdir().unwrap();
        let path = directory.path().join("log");
        let output = path.clone();
        let subscriber = tracing_subscriber::fmt()
            .without_time()
            .with_ansi(false)
            .with_writer(move || {
                OpenOptions::new()
                    .create(true)
                    .append(true)
                    .open(&output)
                    .unwrap()
            })
            .finish();
        let _guard = tracing::subscriber::set_default(subscriber);
        TEST_KEYCHAIN_FAILURE.sync_scope((), || {
            assert_eq!(
                KeyringOAuthBackend.set("unused", "unused"),
                Err(OAuthError::SecretStoreUnavailable)
            );
            assert_eq!(
                KeyringOAuthBackend.get("unused"),
                Err(OAuthError::SecretStoreUnavailable)
            );
            assert_eq!(
                KeyringOAuthBackend.delete("unused"),
                Err(OAuthError::SecretStoreUnavailable)
            );
        });
        let log = fs::read_to_string(path).unwrap();
        assert!(
            log.contains("operation=\"set\"")
                && log.contains("operation=\"get\"")
                && log.contains("operation=\"delete\""),
            "safe positive-control categories were not logged"
        );
        assert!(
            !log.contains("BadEncoding") && !log.contains("99, 97, 110, 97, 114, 121"),
            "raw backend data reached the log"
        );
    }

    #[test]
    fn commit_plan_readback_distinguishes_original_candidate_and_superseded_state() {
        let (_directory, backend, store) = store();
        let starting = store.read_state().unwrap();
        let plan = Mutex::new(None);
        FAIL_STATE_SYNC.sync_scope((), || {
            assert!(store
                .commit_login_observed(
                    &starting,
                    ("fixture-app", None),
                    "synthetic-refresh",
                    None,
                    None,
                    None,
                    |candidate| {
                        *plan.lock().unwrap() = Some(candidate.clone());
                        Ok(())
                    },
                )
                .is_err());
        });
        let mut child = std::process::Command::new("/bin/sh")
            .args(["-c", "exit 0"])
            .spawn()
            .unwrap();
        let stopped_pid = child.id();
        child.wait().unwrap();
        let mut failed = plan.lock().unwrap().take().unwrap();
        assert_eq!(store.resolve_commit(&failed), Err(OAuthError::Unavailable));
        failed.writer_pid = stopped_pid;
        assert_eq!(store.resolve_commit(&failed).unwrap(), "not_committed");
        store
            .commit_login_observed(
                &starting,
                ("fixture-app", None),
                "synthetic-refresh",
                None,
                None,
                None,
                |candidate| {
                    *plan.lock().unwrap() = Some(candidate.clone());
                    Ok(())
                },
            )
            .unwrap();
        let mut committed = plan.lock().unwrap().take().unwrap();
        committed.writer_pid = stopped_pid;
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            fs::set_permissions(store.dir.join(LOCK_FILE), fs::Permissions::from_mode(0o644))
                .unwrap();
        }
        assert_eq!(store.resolve_commit(&committed).unwrap(), "committed");
        assert_eq!(store.resolve_commit(&failed).unwrap(), "superseded");
        store.commit_logout().unwrap();
        assert_eq!(store.resolve_commit(&committed).unwrap(), "superseded");
        let mut invalid = committed.clone();
        invalid.slot = "untrusted-slot".into();
        assert_eq!(
            store.resolve_commit(&invalid),
            Err(OAuthError::InvalidParameter)
        );
        let before = fs::read(store.state_path()).unwrap();
        let entries = backend.slots.lock().unwrap().clone();
        assert_eq!(store.resolve_commit(&committed).unwrap(), "superseded");
        assert_eq!(fs::read(store.state_path()).unwrap(), before);
        assert_eq!(*backend.slots.lock().unwrap(), entries);
        assert!(!serde_json::to_string(&committed)
            .unwrap()
            .contains("refresh"));
    }

    #[test]
    fn first_secret_store_failure_keeps_an_existing_lock_for_exact_readback() {
        let (_directory, backend, store) = store();
        backend
            .fail_set
            .store(true, std::sync::atomic::Ordering::SeqCst);
        let plan = Mutex::new(None);
        assert_eq!(
            store.commit_login_observed(
                &store.read_state().unwrap(),
                ("fixture-app", None),
                "synthetic",
                None,
                None,
                None,
                |candidate| {
                    *plan.lock().unwrap() = Some(candidate.clone());
                    Ok(())
                },
            ),
            Err(OAuthError::SecretStoreUnavailable)
        );
        assert!(
            store.dir.join(LOCK_FILE).exists(),
            "first failed commit has no readback lock"
        );
    }

    #[test]
    fn commit_key_ignores_unpublished_partial_files_and_keeps_legacy_lock_identity() {
        let (_directory, _backend, store) = store();
        fs::write(
            store.dir.join("oauth-commit.key.tmp-interrupted"),
            b"partial",
        )
        .unwrap();
        fs::write(store.dir.join(LOCK_FILE), b"legacy-partial-salt").unwrap();
        let before = fs::read(store.dir.join(LOCK_FILE)).unwrap();
        let login = store
            .commit_login(
                &store.read_state().unwrap(),
                "fixture-app",
                "synthetic",
                None,
            )
            .unwrap()
            .0;
        assert_eq!(fs::read(store.dir.join(LOCK_FILE)).unwrap(), before);
        let key = fs::read(store.dir.join(COMMIT_KEY_FILE)).unwrap();
        assert_eq!(key.len(), 32);
        assert_eq!(
            fs::read(store.dir.join("oauth-commit.key.tmp-interrupted")).unwrap(),
            b"partial"
        );
        store.deactivate_login(&login).unwrap();
        assert_eq!(fs::read(store.dir.join(COMMIT_KEY_FILE)).unwrap(), key);
        fs::write(store.dir.join(COMMIT_KEY_FILE), b"corrupt").unwrap();
        assert!(store
            .commit_login(
                &store.read_state().unwrap(),
                "fixture-app",
                "synthetic",
                None
            )
            .is_err());
        assert_eq!(
            fs::read(store.dir.join(COMMIT_KEY_FILE)).unwrap(),
            b"corrupt"
        );
    }
    use std::sync::Mutex;

    #[test]
    fn history_domain_separates_environment_application_store_and_login() {
        let directory = tempfile::tempdir().unwrap();
        let other = tempfile::tempdir().unwrap();
        let baseline = history_domain(directory.path(), "pre.example", "app-1", "slot-1").unwrap();
        assert_eq!(
            baseline,
            history_domain(directory.path(), "pre.example", "app-1", "slot-1").unwrap()
        );
        for changed in [
            history_domain(directory.path(), "prod.example", "app-1", "slot-1").unwrap(),
            history_domain(directory.path(), "pre.example", "app-2", "slot-1").unwrap(),
            history_domain(other.path(), "pre.example", "app-1", "slot-1").unwrap(),
            history_domain(directory.path(), "pre.example", "app-1", "slot-2").unwrap(),
        ] {
            assert_ne!(baseline, changed);
        }
        assert_eq!(baseline.len(), 64);
    }

    #[derive(Default)]
    struct MemoryBackend {
        slots: Mutex<std::collections::HashMap<String, String>>,
        log: Mutex<Vec<String>>,
        fail_set: std::sync::atomic::AtomicBool,
        fail_set_after_write: std::sync::atomic::AtomicBool,
    }

    impl OAuthSecretBackend for MemoryBackend {
        fn set(&self, slot: &str, refresh_token: &str) -> Result<(), OAuthError> {
            self.log.lock().unwrap().push(format!("set:{slot}"));
            if self.fail_set.load(std::sync::atomic::Ordering::SeqCst) {
                return Err(OAuthError::SecretStoreUnavailable);
            }
            self.slots
                .lock()
                .unwrap()
                .insert(slot.to_owned(), refresh_token.to_owned());
            if self
                .fail_set_after_write
                .load(std::sync::atomic::Ordering::SeqCst)
            {
                return Err(OAuthError::SecretStoreUnavailable);
            }
            Ok(())
        }
        fn get(&self, slot: &str) -> Result<Option<String>, OAuthError> {
            Ok(self.slots.lock().unwrap().get(slot).cloned())
        }
        fn delete(&self, slot: &str) -> Result<(), OAuthError> {
            self.log.lock().unwrap().push(format!("delete:{slot}"));
            self.slots.lock().unwrap().remove(slot);
            Ok(())
        }
    }

    fn store() -> (tempfile::TempDir, Arc<MemoryBackend>, OAuthStore) {
        let dir = tempfile::tempdir().unwrap();
        let backend = Arc::new(MemoryBackend::default());
        let store = OAuthStore::new(dir.path(), backend.clone());
        (dir, backend, store)
    }

    #[test]
    fn first_login_commits_slot_then_pointer() {
        let (_dir, backend, store) = store();
        let starting = store.read_state().unwrap();
        let (login, replaced) = store
            .commit_login(&starting, "client-1", "refresh-1", None)
            .unwrap();
        assert_eq!(login.generation, 1);
        assert!(replaced.is_none());
        assert_eq!(
            backend.get(&login.slot).unwrap().as_deref(),
            Some("refresh-1")
        );
        let state = store.read_state().unwrap();
        assert_eq!(state.active.as_ref().unwrap().generation, 1);
        assert_eq!(state.counter, 1);
        let log = backend.log.lock().unwrap();
        assert_eq!(log.len(), 1, "slot must exist before the pointer commit");
        assert!(log[0].starts_with("set:candidate-"));
    }

    #[test]
    fn cancelling_while_secret_store_is_waiting_preserves_old_login() {
        check_stalled_secret_store(CommitInterruption::Cancel);
    }

    #[test]
    fn losing_confirmation_owner_while_secret_store_is_waiting_preserves_old_login() {
        check_stalled_secret_store(CommitInterruption::OwnerGone);
    }

    #[test]
    fn confirmation_expiring_while_secret_store_is_waiting_preserves_old_login() {
        check_stalled_secret_store(CommitInterruption::Expire);
    }

    #[test]
    fn confirmation_lost_after_staging_does_not_replace_active_login() {
        let (dir, backend, store) = store();
        store
            .commit_login(
                &store.read_state().unwrap(),
                "fixture-app",
                "old-refresh",
                None,
            )
            .unwrap();
        let old = store.read_state().unwrap();
        let (owner, cancel) = tokio::sync::watch::channel(false);
        let hook = Box::new(move || owner.send(true).unwrap());
        let result = BEFORE_STATE_REPLACE.sync_scope(hook, || {
            store.commit_login_with_cancel(
                &old,
                ("fixture-app", None),
                "new-refresh",
                None,
                Some(&cancel),
                None,
            )
        });
        assert_eq!(result, Err(OAuthError::Cancelled));
        assert_eq!(store.read_state().unwrap(), old);
        assert_eq!(backend.slots.lock().unwrap().len(), 1);
        assert!(!fs::read_dir(dir.path()).unwrap().any(|entry| entry
            .unwrap()
            .file_name()
            .to_string_lossy()
            .contains(".tmp-")));
    }

    #[test]
    fn live_confirmation_before_deadline_can_commit() {
        let (_dir, _backend, store) = store();
        let (_owner, cancel) = tokio::sync::watch::channel(false);
        let (login, _) = store
            .commit_login_with_cancel(
                &store.read_state().unwrap(),
                ("fixture-app", None),
                "fixture-refresh",
                None,
                Some(&cancel),
                Some(tokio::time::Instant::now() + std::time::Duration::from_secs(5)),
            )
            .unwrap();
        assert_eq!(store.read_state().unwrap().active, Some(login));
    }

    #[derive(Clone, Copy)]
    enum CommitInterruption {
        Cancel,
        OwnerGone,
        Expire,
    }

    fn check_stalled_secret_store(interruption: CommitInterruption) {
        struct BlockingBackend {
            memory: MemoryBackend,
            entered: std::sync::Mutex<Option<std::sync::mpsc::Sender<()>>>,
            released: std::sync::Mutex<std::sync::mpsc::Receiver<()>>,
        }
        impl OAuthSecretBackend for BlockingBackend {
            fn set(&self, slot: &str, token: &str) -> Result<(), OAuthError> {
                self.memory.set(slot, token)?;
                if let Some(entered) = self.entered.lock().unwrap().take() {
                    entered.send(()).unwrap();
                    self.released
                        .lock()
                        .unwrap()
                        .recv_timeout(std::time::Duration::from_secs(3))
                        .unwrap();
                }
                Ok(())
            }
            fn get(&self, slot: &str) -> Result<Option<String>, OAuthError> {
                self.memory.get(slot)
            }
            fn delete(&self, slot: &str) -> Result<(), OAuthError> {
                self.memory.delete(slot)
            }
        }
        let directory = tempfile::tempdir().unwrap();
        let (entered_tx, entered_rx) = std::sync::mpsc::channel();
        let (release_tx, release_rx) = std::sync::mpsc::channel();
        let backend = Arc::new(BlockingBackend {
            memory: MemoryBackend::default(),
            entered: std::sync::Mutex::new(None),
            released: std::sync::Mutex::new(release_rx),
        });
        let store = Arc::new(OAuthStore::new(directory.path(), backend.clone()));
        store
            .commit_login(
                &store.read_state().unwrap(),
                "fixture-app",
                "old-refresh",
                None,
            )
            .unwrap();
        let old = store.read_state().unwrap();
        *backend.entered.lock().unwrap() = Some(entered_tx);
        let (cancel_tx, cancel_rx) = tokio::sync::watch::channel(false);
        let candidate_store = store.clone();
        let starting = old.clone();
        let deadline = matches!(interruption, CommitInterruption::Expire)
            .then(|| tokio::time::Instant::now() + std::time::Duration::from_secs(1));
        let task = std::thread::spawn(move || {
            candidate_store.commit_login_with_cancel(
                &starting,
                ("fixture-app", None),
                "new-refresh",
                None,
                Some(&cancel_rx),
                deadline,
            )
        });
        entered_rx
            .recv_timeout(std::time::Duration::from_secs(3))
            .unwrap();
        let error = match interruption {
            CommitInterruption::Cancel => {
                cancel_tx.send(true).unwrap();
                OAuthError::Cancelled
            }
            CommitInterruption::OwnerGone => {
                drop(cancel_tx);
                OAuthError::Cancelled
            }
            CommitInterruption::Expire => {
                let deadline = deadline.unwrap();
                std::thread::sleep(deadline.saturating_duration_since(tokio::time::Instant::now()));
                OAuthError::Timeout
            }
        };
        release_tx.send(()).unwrap();
        assert_eq!(task.join().unwrap(), Err(error));
        assert_eq!(store.read_state().unwrap(), old);
        assert_eq!(backend.memory.slots.lock().unwrap().len(), 1);
        assert_eq!(
            store.load_refresh(1).unwrap().as_deref(),
            Some("old-refresh")
        );
    }

    #[test]
    fn load_refresh_returns_none_once_the_login_is_deselected() {
        let (_dir, backend, store) = store();
        let (login, _) = store
            .commit_login(&store.read_state().unwrap(), "client-1", "refresh-1", None)
            .unwrap();
        assert_eq!(
            store.load_refresh(login.generation).unwrap().as_deref(),
            Some("refresh-1")
        );

        let mut deselected = store.read_state().unwrap();
        deselected.selected = false;
        fs::write(
            store.state_path(),
            serde_json::to_string(&deselected).unwrap(),
        )
        .unwrap();

        assert!(store.load_refresh(login.generation).unwrap().is_none());
        assert_eq!(
            backend.get(&login.slot).unwrap().as_deref(),
            Some("refresh-1"),
            "a deselected pointer leaves the slot untouched"
        );
    }

    #[test]
    fn account_switch_replaces_pointer_and_cleans_old_slot() {
        let (_dir, backend, store) = store();
        let starting = store.read_state().unwrap();
        store
            .commit_login(&starting, "client-1", "refresh-1", None)
            .unwrap();
        let current = store.read_state().unwrap();
        let (login, replaced) = store
            .commit_login(&current, "client-2", "refresh-2", Some("other".into()))
            .unwrap();
        assert_eq!(login.generation, 2);
        assert_eq!(replaced.as_ref().unwrap().generation, 1);
        assert_eq!(replaced.as_ref().unwrap().client_id, "client-1");
        assert!(backend.get(&replaced.unwrap().slot).unwrap().is_none());
        assert_eq!(
            backend.get(&login.slot).unwrap().as_deref(),
            Some("refresh-2")
        );
        assert_eq!(
            store.read_state().unwrap().provider_snapshot.as_deref(),
            Some("other")
        );
    }

    #[test]
    fn stale_starting_state_cannot_commit_and_cleans_its_candidate() {
        let (_dir, backend, store) = store();
        let starting = store.read_state().unwrap();
        store
            .commit_login(&starting, "client-1", "refresh-1", None)
            .unwrap();
        let error = store
            .commit_login(&starting, "client-2", "refresh-2", None)
            .unwrap_err();
        assert_eq!(error, OAuthError::GenerationChanged);
        assert_eq!(
            backend.slots.lock().unwrap().len(),
            1,
            "candidate slot leaked"
        );
        let state = store.read_state().unwrap();
        assert_eq!(state.active.as_ref().unwrap().client_id, "client-1");
        assert_eq!(state.counter, 1);
    }

    #[test]
    fn unavailable_secret_store_preserves_existing_state() {
        let (_dir, backend, store) = store();
        let starting = store.read_state().unwrap();
        store
            .commit_login(&starting, "client-1", "refresh-1", None)
            .unwrap();
        backend
            .fail_set
            .store(true, std::sync::atomic::Ordering::SeqCst);
        let current = store.read_state().unwrap();
        assert_eq!(
            store
                .commit_login(&current, "client-2", "refresh-2", None)
                .unwrap_err(),
            OAuthError::SecretStoreUnavailable
        );
        assert_eq!(
            store
                .read_state()
                .unwrap()
                .active
                .as_ref()
                .unwrap()
                .client_id,
            "client-1"
        );
    }

    #[test]
    fn failed_set_after_partial_write_cleans_the_candidate_slot() {
        let (_dir, backend, store) = store();
        let starting = store.read_state().unwrap();
        store
            .commit_login(&starting, "client-1", "refresh-1", None)
            .unwrap();
        backend
            .fail_set_after_write
            .store(true, std::sync::atomic::Ordering::SeqCst);
        let current = store.read_state().unwrap();
        assert_eq!(
            store
                .commit_login(&current, "client-2", "refresh-2", None)
                .unwrap_err(),
            OAuthError::SecretStoreUnavailable
        );
        assert_eq!(
            backend.slots.lock().unwrap().len(),
            1,
            "candidate slot leaked after a partial write"
        );
        assert_eq!(store.read_state().unwrap(), current);
        assert_eq!(
            store.load_refresh(1).unwrap().as_deref(),
            Some("refresh-1")
        );
        let log = backend.log.lock().unwrap();
        let set = &log[log.len() - 2];
        assert_eq!(log.last().unwrap(), &format!("delete:{}", &set["set:".len()..]));
    }

    #[test]
    fn failed_state_write_cleans_the_candidate_slot() {
        let (_dir, backend, store) = store();
        let starting = store.read_state().unwrap();
        store
            .commit_login(&starting, "client-1", "refresh-1", None)
            .unwrap();
        let current = store.read_state().unwrap();
        let result = FAIL_STATE_WRITE.sync_scope((), || {
            store.commit_login(&current, "client-2", "refresh-2", None)
        });
        assert!(matches!(result, Err(OAuthError::StateUnavailable)));
        assert_eq!(
            backend.slots.lock().unwrap().len(),
            1,
            "candidate slot leaked"
        );
        assert_eq!(
            store
                .read_state()
                .unwrap()
                .active
                .as_ref()
                .unwrap()
                .client_id,
            "client-1"
        );
    }

    #[test]
    fn logout_invalidates_before_cleaning_the_slot() {
        let (_dir, backend, store) = store();
        let starting = store.read_state().unwrap();
        store
            .commit_login(&starting, "client-1", "refresh-1", None)
            .unwrap();
        backend.log.lock().unwrap().clear();
        let removed = store.commit_logout().unwrap().unwrap();
        assert_eq!(removed.generation, 1);
        assert!(store.read_state().unwrap().active.is_none());
        assert!(backend.get(&removed.slot).unwrap().is_none());
        assert_eq!(
            backend.log.lock().unwrap().as_slice(),
            [format!("delete:{}", removed.slot)]
        );
        assert!(
            store.commit_logout().unwrap().is_none(),
            "logout must be idempotent"
        );
    }

    #[test]
    fn late_deactivation_cannot_touch_a_newer_generation() {
        let (_dir, backend, store) = store();
        let starting = store.read_state().unwrap();
        store
            .commit_login(&starting, "client-1", "refresh-1", None)
            .unwrap();
        let current = store.read_state().unwrap();
        store
            .commit_login(&current, "client-2", "refresh-2", None)
            .unwrap();
        assert!(!store.deactivate_generation(1).unwrap());
        assert_eq!(
            store
                .read_state()
                .unwrap()
                .active
                .as_ref()
                .unwrap()
                .generation,
            2
        );
        let current_slot = store.read_state().unwrap().active.unwrap().slot;
        assert_eq!(
            backend.get(&current_slot).unwrap().as_deref(),
            Some("refresh-2")
        );
        assert!(store.deactivate_generation(2).unwrap());
        assert!(store.read_state().unwrap().active.is_none());
        assert!(backend.get(&current_slot).unwrap().is_none());
    }

    #[test]
    fn corrupt_state_is_reported_not_silently_reset() {
        let (dir, _backend, store) = store();
        fs::write(
            dir.path().join(super::super::contract::state_file_name()),
            b"{corrupt",
        )
        .unwrap();
        assert_eq!(
            store.read_state().unwrap_err(),
            OAuthError::StateUnavailable
        );
        assert_eq!(
            store.commit_logout().unwrap_err(),
            OAuthError::StateUnavailable
        );
        assert!(
            dir.path()
                .join(super::super::contract::state_file_name())
                .exists(),
            "must not delete unreadable state"
        );
    }

    #[test]
    fn exhausted_counter_is_rejected_instead_of_overflowing() {
        let (_dir, backend, store) = store();
        let slot = format!("candidate-{}", uuid::Uuid::new_v4());
        backend.set(&slot, "refresh-max").unwrap();
        backend.log.lock().unwrap().clear();
        let exhausted = OAuthLocalState {
            schema: 1,
            counter: u64::MAX,
            selected: true,
            active: Some(ActiveLogin {
                generation: u64::MAX,
                slot: slot.clone(),
                client_id: "client-1".into(),
                committed_at: "1970-01-01T00:00:00Z".into(),
            }),
            provider_snapshot: None,
            confirmed_account: None,
        };
        fs::write(
            store.state_path(),
            serde_json::to_vec(&exhausted).unwrap(),
        )
        .unwrap();
        let before = fs::read(store.state_path()).unwrap();
        assert_eq!(store.read_state().unwrap(), exhausted);

        let mut child = std::process::Command::new("/bin/sh")
            .args(["-c", "exit 0"])
            .spawn()
            .unwrap();
        let stopped_pid = child.id();
        child.wait().unwrap();
        drop(store.lock().unwrap());
        let salt = store.commit_key(true).unwrap();
        let plan = CommitPlan {
            writer_pid: stopped_pid,
            generation: u64::MAX,
            slot: slot.clone(),
            starting_sha256: state_digest(&exhausted, &salt).unwrap(),
            candidate_sha256: "0".repeat(64),
        };
        assert_eq!(store.resolve_commit(&plan).unwrap(), "superseded");

        assert_eq!(
            store.commit_login(&exhausted, "client-1", "refresh-2", None),
            Err(OAuthError::StateUnavailable)
        );
        assert_eq!(store.commit_logout(), Err(OAuthError::StateUnavailable));
        assert_eq!(
            store.deactivate_generation(u64::MAX),
            Err(OAuthError::StateUnavailable)
        );
        assert_eq!(
            fs::read(store.state_path()).unwrap(),
            before,
            "no next generation exists, so the state must stay untouched"
        );
        assert_eq!(backend.get(&slot).unwrap().as_deref(), Some("refresh-max"));
        assert!(
            backend.log.lock().unwrap().is_empty(),
            "no slot may be staged or deleted"
        );
    }

    #[test]
    fn last_generation_commits_and_reads_back_as_committed() {
        let (_dir, backend, store) = store();
        let starting = OAuthLocalState {
            schema: 1,
            counter: u64::MAX - 1,
            ..Default::default()
        };
        fs::write(store.state_path(), serde_json::to_vec(&starting).unwrap()).unwrap();
        let plan = Mutex::new(None);
        let (login, replaced) = store
            .commit_login_observed(
                &starting,
                ("client-1", None),
                "refresh-1",
                None,
                None,
                None,
                |candidate| {
                    *plan.lock().unwrap() = Some(candidate.clone());
                    Ok(())
                },
            )
            .unwrap();
        assert_eq!(login.generation, u64::MAX);
        assert!(replaced.is_none());
        assert_eq!(store.read_state().unwrap().counter, u64::MAX);

        let mut child = std::process::Command::new("/bin/sh")
            .args(["-c", "exit 0"])
            .spawn()
            .unwrap();
        let stopped_pid = child.id();
        child.wait().unwrap();
        let mut committed = plan.lock().unwrap().take().unwrap();
        committed.writer_pid = stopped_pid;
        assert_eq!(store.resolve_commit(&committed).unwrap(), "committed");

        assert_eq!(
            store.commit_login(
                &store.read_state().unwrap(),
                "client-2",
                "refresh-2",
                None
            ),
            Err(OAuthError::StateUnavailable)
        );
        assert_eq!(
            store.deactivate_login(&login),
            Err(OAuthError::StateUnavailable)
        );
        assert_eq!(
            backend.get(&login.slot).unwrap().as_deref(),
            Some("refresh-1"),
            "the committed slot must survive the refused follow-ups"
        );
    }

    #[test]
    fn concurrent_commits_serialize_on_the_lock() {
        let (dir, backend, _store) = store();
        let starting = OAuthStore::new(dir.path(), backend.clone())
            .read_state()
            .unwrap();
        let barrier = Arc::new(std::sync::Barrier::new(2));
        let results: Vec<_> = std::thread::scope(|scope| {
            let handles: Vec<_> = (0..2)
                .map(|index| {
                    let backend = backend.clone();
                    let barrier = barrier.clone();
                    let starting = starting.clone();
                    let path = dir.path().to_path_buf();
                    scope.spawn(move || {
                        let store = OAuthStore::new(&path, backend);
                        barrier.wait();
                        store.commit_login(&starting, &format!("client-{index}"), "refresh", None)
                    })
                })
                .collect();
            handles
                .into_iter()
                .map(|handle| handle.join().unwrap())
                .collect()
        });
        let successes = results.iter().filter(|result| result.is_ok()).count();
        assert_eq!(successes, 1, "exactly one commit may win: {results:?}");
        assert!(results
            .iter()
            .any(|result| matches!(result, Err(OAuthError::GenerationChanged))));
        let state = OAuthStore::new(dir.path(), backend.clone())
            .read_state()
            .unwrap();
        assert_eq!(state.counter, 1);
        assert_eq!(backend.slots.lock().unwrap().len(), 1);
    }

    #[test]
    fn state_file_is_dedicated_and_keyring_namespace_is_independent() {
        #[cfg(not(feature = "oauth-pre"))]
        {
            assert_eq!(
                super::super::contract::state_file_name(),
                "oauth-state.json"
            );
            assert_eq!(super::super::contract::keyring_service(), "cosh-ng.oauth");
        }
        #[cfg(feature = "oauth-pre")]
        {
            assert_eq!(
                super::super::contract::state_file_name(),
                "oauth-state.pre.json"
            );
            assert_eq!(
                super::super::contract::keyring_service(),
                "cosh-ng.oauth.pre"
            );
        }
        assert_ne!(
            super::super::contract::keyring_service(),
            "cosh-ng.extensions"
        );
        let (_dir, _backend, store) = store();
        let starting = store.read_state().unwrap();
        store
            .commit_login(&starting, "client-1", "refresh-1", None)
            .unwrap();
        assert!(store
            .dir
            .join(super::super::contract::state_file_name())
            .exists());
        assert!(!store.dir.join("config.toml").exists());
    }

    /// Real-machine macOS keychain handoff canary; run explicitly with --ignored.
    #[cfg(target_os = "macos")]
    #[test]
    #[ignore = "provisioned pre-release OAuth acceptance; requires independent login/route/macOS desktop"]
    fn macos_keychain_roundtrip_canary() {
        struct CanarySlot(String);
        impl Drop for CanarySlot {
            fn drop(&mut self) {
                let _ = KeyringOAuthBackend.delete(&self.0);
            }
        }
        let backend = KeyringOAuthBackend;
        let slot = CanarySlot(format!("canary-{}", uuid::Uuid::new_v4()));
        if let Err(error) = KeyringOAuthBackend::entry(&slot.0)
            .unwrap()
            .set_password("canary-refresh-token")
        {
            let (category, detail) = match error {
                keyring::Error::NoStorageAccess(error) => ("storage-access", error.to_string()),
                keyring::Error::PlatformFailure(error) => ("platform", error.to_string()),
                _ => ("invalid-entry", String::new()),
            };
            panic!("synthetic keychain write failed: {category}: {detail}");
        }
        assert_eq!(
            backend.get(&slot.0).unwrap().as_deref(),
            Some("canary-refresh-token")
        );
        backend.delete(&slot.0).unwrap();
        assert!(backend.get(&slot.0).unwrap().is_none());
        backend.delete(&slot.0).unwrap();
    }

    #[test]
    fn confirmed_owner_survives_deactivation_but_not_logout_or_legacy_rewrite() {
        let (dir, backend, store) = store();
        let account = AccountId::parse("101123456").unwrap();
        let (login, _) = store
            .commit_login_with_cancel(
                &store.read_state().unwrap(),
                (
                    "fixture-app",
                    Some(ConfirmedGrant {
                        account_id: &account,
                        config_version: store.provider_config_version().unwrap(),
                    }),
                ),
                "fixture-refresh",
                Some("fixture-provider".into()),
                None,
                None,
            )
            .unwrap();
        let current = store.read_state().unwrap();
        assert_eq!(current.schema, 1);
        assert!(!format!("{current:?}").contains(account.as_str()));
        assert!(current
            .confirmed_account("other-app", Some("fixture-provider"))
            .is_none());
        assert!(current.confirmed_account("fixture-app", None).is_none());
        assert_eq!(
            current.confirmed_account("fixture-app", Some("fixture-provider")),
            Some(account.clone())
        );

        assert!(store.deactivate_login(&login).unwrap());
        let expired = store.read_state().unwrap();
        assert!(expired.active.is_none());
        assert_eq!(
            expired.confirmed_account("fixture-app", Some("fixture-provider")),
            Some(account)
        );
        store.commit_logout().unwrap();
        assert!(store.read_state().unwrap().confirmed_account.is_none());

        let mut legacy_json = serde_json::to_value(current).unwrap();
        legacy_json
            .as_object_mut()
            .unwrap()
            .remove("confirmed_account");
        backend.set(&login.slot, "legacy-refresh").unwrap();
        fs::write(
            dir.path().join(super::super::contract::state_file_name()),
            legacy_json.to_string(),
        )
        .unwrap();
        let legacy = store.read_state().unwrap();
        assert_eq!(legacy.active.as_ref(), Some(&login));
        assert!(legacy
            .confirmed_account("fixture-app", Some("fixture-provider"))
            .is_none());
        assert_eq!(
            store.load_login_refresh(&login).unwrap().as_deref(),
            Some("legacy-refresh")
        );
    }

    #[test]
    #[ignore = "provisioned pre-release OAuth acceptance; requires independent login/route/macOS desktop"]
    fn frozen_legacy_executable_reads_and_rewrites_confirmed_state_without_guessing_owner() {
        let driver = std::env::var_os("COSH_TEST_LEGACY_STORE_DRIVER").unwrap();
        for mode in ["deactivate", "relogin"] {
            let (directory, backend, store) = store();
            let account = AccountId::parse("101123456").unwrap();
            let login = store
                .commit_login_with_cancel(
                    &store.read_state().unwrap(),
                    (
                        "fixture-app",
                        Some(ConfirmedGrant {
                            account_id: &account,
                            config_version: store.provider_config_version().unwrap(),
                        }),
                    ),
                    "synthetic-refresh",
                    Some("fixture-provider".into()),
                    None,
                    None,
                )
                .unwrap()
                .0;
            let before = fs::read(store.state_path()).unwrap();
            let read = std::process::Command::new(&driver)
                .arg("read")
                .arg(directory.path())
                .output()
                .unwrap();
            assert!(read.status.success(), "legacy read failed");
            assert_eq!(fs::read(store.state_path()).unwrap(), before);
            assert_eq!(
                store.load_login_refresh(&login).unwrap().as_deref(),
                Some("synthetic-refresh")
            );
            let rewritten = std::process::Command::new(&driver)
                .arg(mode)
                .arg(directory.path())
                .output()
                .unwrap();
            assert!(rewritten.status.success(), "legacy rewrite failed");
            for output in [&read.stdout, &rewritten.stdout] {
                assert!(!String::from_utf8_lossy(output).contains(account.as_str()));
                assert!(!String::from_utf8_lossy(output).contains("synthetic-refresh"));
            }
            let upgraded = store.read_state().unwrap();
            assert_eq!(upgraded.schema, 1);
            assert!(upgraded.selected);
            assert_eq!(upgraded.counter, login.generation + 1);
            assert!(upgraded
                .confirmed_account("fixture-app", Some("fixture-provider"))
                .is_none());
            assert_eq!(upgraded.active.is_some(), mode == "relogin");
            assert_eq!(
                backend.get(&login.slot).unwrap().as_deref(),
                Some("synthetic-refresh")
            );
            let (confirmed, _) = store
                .commit_login_with_cancel(
                    &upgraded,
                    (
                        "fixture-app",
                        Some(ConfirmedGrant {
                            account_id: &account,
                            config_version: store.provider_config_version().unwrap(),
                        }),
                    ),
                    "synthetic-confirmed-refresh",
                    Some("fixture-provider".into()),
                    None,
                    None,
                )
                .unwrap();
            assert_eq!(confirmed.generation, upgraded.counter + 1);
            assert_eq!(
                store
                    .read_state()
                    .unwrap()
                    .confirmed_account("fixture-app", Some("fixture-provider")),
                Some(account)
            );
        }
    }

    #[cfg(target_os = "macos")]
    #[test]
    #[ignore = "provisioned pre-release OAuth acceptance; requires independent login/route/macOS desktop"]
    fn frozen_legacy_native_keychain_read_rewrite_and_upgrade_keeps_slot_semantics() {
        struct OwnedSlots(Vec<String>);
        impl Drop for OwnedSlots {
            fn drop(&mut self) {
                for slot in &self.0 {
                    let _ = KeyringOAuthBackend.delete(slot);
                }
            }
        }
        let driver = std::env::var_os("COSH_TEST_LEGACY_STORE_DRIVER").unwrap();
        for mode in ["keychain-deactivate", "keychain-relogin"] {
            let directory = tempfile::tempdir().unwrap();
            let store = OAuthStore::new(directory.path(), Arc::new(KeyringOAuthBackend));
            let account = AccountId::parse("101123456").unwrap();
            let login = store
                .commit_login_with_cancel(
                    &store.read_state().unwrap(),
                    (
                        "fixture-app",
                        Some(ConfirmedGrant {
                            account_id: &account,
                            config_version: store.provider_config_version().unwrap(),
                        }),
                    ),
                    "synthetic-old-refresh",
                    Some("fixture-provider".into()),
                    None,
                    None,
                )
                .unwrap()
                .0;
            let mut owned = OwnedSlots(vec![login.slot.clone()]);
            let before = fs::read(store.state_path()).unwrap();
            let read = std::process::Command::new(&driver)
                .arg("keychain-read")
                .arg(directory.path())
                .output()
                .unwrap();
            assert!(read.status.success());
            assert_eq!(fs::read(store.state_path()).unwrap(), before);
            assert_eq!(
                store.load_login_refresh(&login).unwrap().as_deref(),
                Some("synthetic-old-refresh")
            );
            let rewritten = std::process::Command::new(&driver)
                .arg(mode)
                .arg(directory.path())
                .output()
                .unwrap();
            let upgraded = store.read_state().unwrap();
            if let Some(active) = upgraded.active.as_ref() {
                owned.0.push(active.slot.clone());
            }
            assert!(rewritten.status.success());
            assert!(upgraded.selected);
            assert_eq!(upgraded.schema, 1);
            assert_eq!(upgraded.counter, login.generation + 1);
            assert!(upgraded
                .confirmed_account("fixture-app", Some("fixture-provider"))
                .is_none());
            assert!(KeyringOAuthBackend.get(&login.slot).unwrap().is_none());
            if mode == "keychain-relogin" {
                let active = upgraded.active.as_ref().unwrap();
                assert_eq!(
                    store.load_login_refresh(active).unwrap().as_deref(),
                    Some("synthetic-new-refresh")
                );
                assert_ne!(
                    store.history_domain(&login.client_id, &login.slot).unwrap(),
                    store
                        .history_domain(&active.client_id, &active.slot)
                        .unwrap()
                );
            } else {
                assert!(upgraded.active.is_none());
            }
            for output in [&read.stdout, &rewritten.stdout] {
                assert!(!String::from_utf8_lossy(output).contains(account.as_str()));
                assert!(!String::from_utf8_lossy(output).contains("synthetic-old-refresh"));
            }
            let renewed = store
                .commit_login_with_cancel(
                    &upgraded,
                    (
                        "fixture-app",
                        Some(ConfirmedGrant {
                            account_id: &account,
                            config_version: store.provider_config_version().unwrap(),
                        }),
                    ),
                    "synthetic-confirmed-refresh",
                    Some("fixture-provider".into()),
                    None,
                    None,
                )
                .unwrap()
                .0;
            owned.0.push(renewed.slot.clone());
            assert_eq!(renewed.generation, upgraded.counter + 1);
            store.commit_logout().unwrap();
            for slot in &owned.0 {
                assert!(KeyringOAuthBackend.get(slot).unwrap().is_none());
            }
        }
        println!("LEGACY_NATIVE_RANDOM_SLOTS_CLEANED");
    }

    #[test]
    fn failed_state_sync_keeps_previous_login_and_removes_temporary_file() {
        let (dir, backend, store) = store();
        store
            .commit_login(
                &store.read_state().unwrap(),
                "fixture-app",
                "old-refresh",
                None,
            )
            .unwrap();
        let original = store.read_state().unwrap();
        let account = AccountId::parse("1234567890").unwrap();
        let result = FAIL_STATE_SYNC.sync_scope((), || {
            store.commit_login_with_cancel(
                &original,
                (
                    "fixture-app",
                    Some(ConfirmedGrant {
                        account_id: &account,
                        config_version: store.provider_config_version().unwrap(),
                    }),
                ),
                "candidate-refresh",
                None,
                None,
                None,
            )
        });
        assert_eq!(result, Err(OAuthError::StateUnavailable));
        assert_eq!(store.read_state().unwrap(), original);
        assert_eq!(backend.slots.lock().unwrap().len(), 1);
        assert!(!fs::read_dir(dir.path()).unwrap().any(|entry| {
            entry
                .unwrap()
                .file_name()
                .to_string_lossy()
                .contains(".tmp-")
        }));
    }

    #[test]
    fn changed_system_source_during_confirmation_preserves_old_login() {
        let (directory, backend, store) = store();
        let system_path = directory.path().join("system.toml");
        fs::write(&system_path, "[ai]\nactive_provider='original'\n").unwrap();
        SYSTEM_CONFIG_PATH.sync_scope(system_path.clone(), || {
            store
                .commit_login(
                    &store.read_state().unwrap(),
                    "fixture-app",
                    "old-refresh",
                    None,
                )
                .unwrap();
            let starting = store.read_state().unwrap();
            let config_version = store.provider_config_version().unwrap();
            fs::write(&system_path, "[ai]\nactive_provider='selected-elsewhere'\n").unwrap();
            let account = AccountId::parse("1234567890").unwrap();
            let result = store.commit_login_with_cancel(
                &starting,
                (
                    "fixture-app",
                    Some(ConfirmedGrant {
                        account_id: &account,
                        config_version,
                    }),
                ),
                "candidate-refresh",
                None,
                None,
                None,
            );
            assert_eq!(result, Err(OAuthError::GenerationChanged));
            assert_eq!(store.read_state().unwrap(), starting);
            assert_eq!(backend.slots.lock().unwrap().len(), 1);
            assert_eq!(
                store
                    .load_login_refresh(starting.active.as_ref().unwrap())
                    .unwrap()
                    .as_deref(),
                Some("old-refresh")
            );
        });
    }

    #[test]
    fn changed_system_model_during_confirmation_changes_provider_fingerprint() {
        let (directory, _, store) = store();
        let system_path = directory.path().join("system.toml");
        fs::write(&system_path, "[ai]\nactive_model='explicit-old'\n").unwrap();
        SYSTEM_CONFIG_PATH.sync_scope(system_path.clone(), || {
            let original = store.provider_config_version().unwrap();
            fs::write(&system_path, "[ai]\nactive_model='explicit-new'\n").unwrap();
            assert_ne!(store.provider_config_version().unwrap(), original);
        });
    }

    #[test]
    fn system_source_changed_before_state_replace_preserves_old_login() {
        let (directory, backend, store) = store();
        let system_path = directory.path().join("system.toml");
        fs::write(&system_path, "[ai]\nactive_provider='original'\n").unwrap();
        SYSTEM_CONFIG_PATH.sync_scope(system_path.clone(), || {
            store
                .commit_login(
                    &store.read_state().unwrap(),
                    "fixture-app",
                    "old-refresh",
                    None,
                )
                .unwrap();
            let starting = store.read_state().unwrap();
            let config_version = store.provider_config_version().unwrap();
            let account = AccountId::parse("1234567890").unwrap();
            let change_source = Box::new(move || {
                fs::write(&system_path, "[ai]\nactive_provider='new-source'\n").unwrap()
            });
            let result = BEFORE_STATE_REPLACE.sync_scope(change_source, || {
                store.commit_login_with_cancel(
                    &starting,
                    (
                        "fixture-app",
                        Some(ConfirmedGrant {
                            account_id: &account,
                            config_version,
                        }),
                    ),
                    "candidate-refresh",
                    None,
                    None,
                    None,
                )
            });
            assert_eq!(result, Err(OAuthError::GenerationChanged));
            assert_eq!(store.read_state().unwrap(), starting);
            assert_eq!(backend.slots.lock().unwrap().len(), 1);
            assert!(!fs::read_dir(directory.path()).unwrap().any(|entry| entry
                .unwrap()
                .file_name()
                .to_string_lossy()
                .contains(".tmp-")));
        });
    }
}
}
