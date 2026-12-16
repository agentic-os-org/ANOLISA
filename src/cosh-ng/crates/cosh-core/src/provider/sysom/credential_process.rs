//! Alibaba Cloud CLI External credential process backed by ECS instance identity.

use std::fs::File;
use std::io::{Read, Write};
use std::os::unix::fs::MetadataExt;

use rustix::fs::{fstat, open, openat, FileType, Mode, OFlags};
use rustix::io::Errno;
use serde::Serialize;

use super::{ecs_identity::IdentityClient, SysomCredentials};

const ALLOWLIST: &str = "ecs-cli-credential-uids";
const MAX_ALLOWLIST_BYTES: u64 = 64 * 1024;
const POLICY_READ_ERROR: &str = "ecs_cli_credentials_policy_unavailable";
const POLICY_TRUST_ERROR: &str = "ecs_cli_credentials_policy_unsafe";
const POLICY_FORMAT_ERROR: &str = "ecs_cli_credentials_policy_invalid";
const SAFE_READ: OFlags = OFlags::RDONLY
    .union(OFlags::CLOEXEC)
    .union(OFlags::NOFOLLOW)
    .union(OFlags::NONBLOCK);

#[doc(hidden)]
pub const RECORD_START: &str = r#"{"mode":"StsToken","access_key_id":"#;

/// Exchange ECS identity and deliver the STS credentials to the CLI's stdout pipe.
pub async fn run() -> Result<(), &'static str> {
    let stdout = std::io::stdout();
    let stat = fstat(&stdout).map_err(|_| "ecs_cli_credentials_stdout_unavailable")?;
    if FileType::from_raw_mode(stat.st_mode) != FileType::Fifo {
        return Err("ecs_cli_credentials_requires_pipe");
    }
    let enabled = tokio::task::spawn_blocking(|| {
        let root = File::from(
            open("/", SAFE_READ | OFlags::DIRECTORY, Mode::empty()).map_err(policy_open_error)?,
        );
        is_enrolled(&root, 0, nix::unistd::geteuid().as_raw())
    })
    .await
    .map_err(|_| POLICY_READ_ERROR)??;
    if !enabled {
        return Err("ecs_cli_credentials_disabled");
    }
    let lease = IdentityClient::new(String::new())
        .exchange(None)
        .await
        .map_err(|error| error.code())?;
    if lease
        .expires_at
        .saturating_duration_since(tokio::time::Instant::now())
        < super::ecs_identity::MINIMUM_SEND_TTL
    {
        return Err("ECS identity credentials expire too soon");
    }
    write_credentials(stdout.lock(), &lease.credentials)
}

fn is_enrolled(root: &File, owner: u32, uid: u32) -> Result<bool, &'static str> {
    trusted_metadata(root, owner)?;
    let mut directory = root.try_clone().map_err(|_| POLICY_READ_ERROR)?;
    for name in ["etc", "cosh"] {
        let Some(next) = open_policy_at(&directory, name, OFlags::DIRECTORY)? else {
            return Ok(false);
        };
        trusted_metadata(&next, owner)?;
        directory = next;
    }
    let Some(file) = open_policy_at(&directory, ALLOWLIST, OFlags::empty())? else {
        return Ok(false);
    };
    let metadata = trusted_metadata(&file, owner)?;
    if !metadata.is_file() || metadata.nlink() != 1 {
        return Err(POLICY_TRUST_ERROR);
    }
    let mut content = String::new();
    file.take(MAX_ALLOWLIST_BYTES + 1)
        .read_to_string(&mut content)
        .map_err(|_| POLICY_FORMAT_ERROR)?;
    if content.len() as u64 > MAX_ALLOWLIST_BYTES {
        return Err(POLICY_FORMAT_ERROR);
    }
    content
        .lines()
        .map(str::trim)
        .filter(|line| !line.is_empty())
        .try_fold(false, |enrolled, line| {
            let entry = line.parse::<u32>().map_err(|_| POLICY_FORMAT_ERROR)?;
            Ok(enrolled || uid == entry)
        })
}

fn open_policy_at(dir: &File, name: &str, flags: OFlags) -> Result<Option<File>, &'static str> {
    match openat(dir, name, SAFE_READ | flags, Mode::empty()) {
        Ok(descriptor) => Ok(Some(File::from(descriptor))),
        Err(Errno::NOENT) => Ok(None),
        Err(error) => Err(policy_open_error(error)),
    }
}

fn policy_open_error(error: Errno) -> &'static str {
    match error {
        Errno::LOOP | Errno::NOTDIR => POLICY_TRUST_ERROR,
        _ => POLICY_READ_ERROR,
    }
}

fn trusted_metadata(file: &File, owner: u32) -> Result<std::fs::Metadata, &'static str> {
    let metadata = file.metadata().map_err(|_| POLICY_READ_ERROR)?;
    if metadata.uid() != owner || metadata.mode() & 0o022 != 0 {
        return Err(POLICY_TRUST_ERROR);
    }
    Ok(metadata)
}

#[derive(Serialize)]
struct ExternalRecord<'a> {
    mode: &'static str,
    access_key_id: &'a str,
    access_key_secret: &'a str,
    sts_token: &'a str,
}

fn write_credentials(
    mut output: impl Write,
    credentials: &SysomCredentials,
) -> Result<(), &'static str> {
    let token = credentials
        .security_token
        .as_deref()
        .filter(|token| !token.is_empty())
        .ok_or("ECS identity did not return an STS token")?;
    let mut response = serde_json::to_vec(&ExternalRecord {
        mode: "StsToken",
        access_key_id: &credentials.access_key_id,
        access_key_secret: &credentials.access_key_secret,
        sts_token: token,
    })
    .map_err(|_| "could not encode STS credentials")?;
    debug_assert!(response.starts_with(RECORD_START.as_bytes()));
    response.push(b'\n');
    output
        .write_all(&response)
        .map_err(|_| "could not write STS credentials")
}

#[cfg(test)]
library_tests! {
mod tests {
    use super::*;

    use std::fs;
    use std::os::unix::fs::{symlink, PermissionsExt};

    #[test]
    fn only_uids_in_an_admin_allowlist_are_enabled() {
        let root = tempfile::tempdir().unwrap();
        fs::set_permissions(root.path(), fs::Permissions::from_mode(0o700)).unwrap();
        let root_directory = fs::File::open(root.path()).unwrap();
        let owner = nix::unistd::geteuid().as_raw();
        assert_eq!(is_enrolled(&root_directory, owner, 1001), Ok(false));

        let directory = root.path().join("etc/cosh");
        fs::create_dir_all(&directory).unwrap();
        let allowlist = directory.join("ecs-cli-credential-uids");
        fs::write(&allowlist, "1001\n1002\n").unwrap();
        fs::set_permissions(&allowlist, fs::Permissions::from_mode(0o644)).unwrap();
        fs::set_permissions(&directory, fs::Permissions::from_mode(0o755)).unwrap();
        fs::set_permissions(root.path().join("etc"), fs::Permissions::from_mode(0o755)).unwrap();
        assert_eq!(is_enrolled(&root_directory, owner, 1001), Ok(true));
        assert_eq!(is_enrolled(&root_directory, owner, 1002), Ok(true));
        assert_eq!(is_enrolled(&root_directory, owner, 1003), Ok(false));
        assert!(is_enrolled(&root_directory, owner ^ 1, 1001).is_err());

        fs::write(&allowlist, "1001\ninvalid\n").unwrap();
        assert!(is_enrolled(&root_directory, owner, 1001).is_err());
        fs::write(&allowlist, "1001\n").unwrap();
        fs::set_permissions(&allowlist, fs::Permissions::from_mode(0o664)).unwrap();
        assert!(is_enrolled(&root_directory, owner, 1001).is_err());
        fs::set_permissions(&allowlist, fs::Permissions::from_mode(0o644)).unwrap();
        fs::set_permissions(&directory, fs::Permissions::from_mode(0o775)).unwrap();
        assert!(is_enrolled(&root_directory, owner, 1001).is_err());
        fs::set_permissions(&directory, fs::Permissions::from_mode(0o755)).unwrap();
        let real_allowlist = allowlist.with_extension("real");
        fs::rename(&allowlist, &real_allowlist).unwrap();
        symlink(real_allowlist, allowlist).unwrap();
        assert!(is_enrolled(&root_directory, owner, 1001).is_err());
    }

    #[test]
    fn writes_one_external_record_and_requires_a_token() {
        let mut credentials = SysomCredentials {
            access_key_id: "fixture-id".into(),
            access_key_secret: "fixture-secret".into(),
            security_token: Some("fixture-token".into()),
        };
        let mut output = Vec::new();
        write_credentials(&mut output, &credentials).unwrap();
        assert!(output.starts_with(br#"{"mode":"StsToken","access_key_id":""#));
        assert_eq!(output.iter().filter(|&&byte| byte == b'\n').count(), 1);
        assert_eq!(serde_json::from_slice::<serde_json::Value>(&output).unwrap(), serde_json::json!({
            "mode": "StsToken",
            "access_key_id": "fixture-id",
            "access_key_secret": "fixture-secret",
            "sts_token": "fixture-token",
        }));

        credentials.security_token = None;
        output.clear();
        assert!(write_credentials(&mut output, &credentials).is_err());
        assert!(output.is_empty());
    }
}
}
