//! Deliberately isolated local protocol proposal, never the `SkillFS` default control protocol.
use asc_capability_skill_sec::executor::SkillEnvironment;
use asc_capability_skill_sec::{SkillIdentity, SkillRoot, SkillSecError};
use serde_json::{Value, json};
use socket2::{Domain, SockAddr, Socket, Type};
use std::io::{Read as _, Write as _};
use std::os::fd::OwnedFd;
use std::os::unix::fs::{FileTypeExt as _, MetadataExt as _};
use std::os::unix::net::UnixStream;
use std::path::PathBuf;
use std::sync::Arc;
use std::time::{Duration, Instant};

pub(super) const PROTOCOL: &str = "sec-core.external-activation.proposal.v1";

pub(super) struct Environment {
    pub socket: PathBuf,
    pub inner: Arc<dyn SkillEnvironment>,
}
impl SkillEnvironment for Environment {
    fn resolve(
        &self,
        identity: &SkillIdentity,
        deadline: Instant,
    ) -> Result<SkillRoot, SkillSecError> {
        self.inner.resolve(identity, deadline)
    }
    fn manages(&self, identity: &SkillIdentity) -> bool {
        self.inner.manages(identity)
    }
    fn owner_uid(&self, identity: &SkillIdentity) -> Option<u32> {
        self.inner.owner_uid(identity)
    }
    fn status(&self) -> Option<Value> {
        self.inner.status()
    }
    fn reload_external(
        &self,
        identity: &SkillIdentity,
        deadline: Instant,
    ) -> Result<bool, SkillSecError> {
        self.send(identity, deadline)
            .map_err(|e| SkillSecError::Integrity(format!("external refresh proposal: {e}")))
    }
}
impl Environment {
    fn send(
        &self,
        identity: &SkillIdentity,
        deadline: Instant,
    ) -> Result<bool, Box<dyn std::error::Error>> {
        let deadline = deadline.min(Instant::now() + Duration::from_secs(1));
        let remaining = || {
            deadline
                .checked_duration_since(Instant::now())
                .filter(|d| !d.is_zero())
                .ok_or("proposal deadline exceeded")
        };
        if !self.socket.is_absolute() {
            return Err("proposal socket must be absolute".into());
        }
        let parent = self.socket.parent().ok_or("missing socket parent")?;
        let meta = std::fs::symlink_metadata(parent)?;
        let uid = rustix::process::geteuid().as_raw();
        if !meta.is_dir() || meta.uid() != uid || meta.mode() & 0o077 != 0 {
            return Err("proposal socket requires a private service-owned parent".into());
        }
        let meta = std::fs::symlink_metadata(&self.socket)?;
        if !meta.file_type().is_socket() || meta.uid() != uid || meta.mode() & 0o077 != 0 {
            return Err("unsafe proposal socket".into());
        }
        let socket = Socket::new(Domain::UNIX, Type::STREAM, None)?;
        socket.connect_timeout(&SockAddr::unix(&self.socket)?, remaining()?)?;
        let mut stream = UnixStream::from(OwnedFd::from(socket));
        #[cfg(target_os = "linux")]
        if nix::sys::socket::getsockopt(&stream, nix::sys::socket::sockopt::PeerCredentials)?.uid()
            != uid
        {
            return Err("untrusted proposal peer".into());
        }
        #[cfg(not(target_os = "linux"))]
        return Err("proposal transport requires Linux".into());
        let mut nonce = [0u8; 32];
        ring::rand::SecureRandom::fill(&ring::rand::SystemRandom::new(), &mut nonce)
            .map_err(|_| "nonce generation failed")?;
        let request_id = serde_json::to_value(nonce)?;
        let mut request = serde_json::to_vec(
            &json!({"protocol":PROTOCOL,"requestId":request_id,"canonicalSkillDir":identity}),
        )?;
        request.push(b'\n');
        stream.set_write_timeout(Some(remaining()?))?;
        stream.write_all(&request)?;
        let mut bytes = Vec::new();
        loop {
            if bytes.len() >= 16 * 1024 {
                return Err("oversized proposal acknowledgement".into());
            }
            stream.set_read_timeout(Some(remaining()?))?;
            let mut byte = [0];
            stream.read_exact(&mut byte)?;
            if byte[0] == b'\n' {
                break;
            }
            bytes.push(byte[0]);
        }
        let ack: Value = serde_json::from_slice(&bytes)?;
        Ok(ack["protocol"] == PROTOCOL
            && ack["requestId"] == request_id
            && ack["canonicalSkillDir"] == json!(identity)
            && ack["packageViewInstalled"] == true
            && ack["projectionViewInstalled"] == true)
    }
}

#[cfg(all(test, target_os = "linux"))]
mod tests;
