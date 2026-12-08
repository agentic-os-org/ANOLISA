//! Remember a confirmed downgrade across the Provider's one-request processes.

use crate::protocol::Profile;
use serde::{Deserialize, Serialize};
use std::{
    collections::hash_map::DefaultHasher,
    fs::OpenOptions,
    hash::{Hash, Hasher},
    io::{BufReader, Read, Write},
    os::unix::fs::{MetadataExt, OpenOptionsExt},
    path::{Path, PathBuf},
};

#[derive(Deserialize, Serialize, PartialEq)]
struct Executable {
    dev: u64,
    ino: u64,
    len: u64,
    mtime: i64,
    mtime_nsec: i64,
}

impl Executable {
    fn identify(cli: &Path) -> Option<Self> {
        // A launch script can select a different backend without changing itself.
        let mut file = OpenOptions::new()
            .read(true)
            .custom_flags(libc::O_NONBLOCK)
            .open(cli)
            .ok()?;
        let m = file.metadata().ok()?;
        let mut magic = [0; 4];
        if !m.is_file() || file.read_exact(&mut magic).is_err() || &magic != b"\x7fELF" {
            return None;
        }
        Some(Self {
            dev: m.dev(),
            ino: m.ino(),
            len: m.len(),
            mtime: m.mtime(),
            mtime_nsec: m.mtime_nsec(),
        })
    }
}

#[derive(Deserialize, Serialize)]
struct Entry {
    executable: Executable,
    profile: Profile,
}

pub(super) struct Cache<'a> {
    cli: &'a Path,
    data: &'a Path,
    path: PathBuf,
    executable: Option<Executable>,
}

impl<'a> Cache<'a> {
    pub(super) fn new(cli: &'a Path, data: &'a Path) -> Self {
        // Separate configured CLIs can share a store. Only the metadata inside
        // the entry establishes identity, including for a retargeted symlink.
        let mut key = DefaultHasher::new();
        cli.hash(&mut key);
        Self {
            cli,
            data,
            path: data.join(format!(".aw-pretool-v2-{:016x}.json", key.finish())),
            executable: Executable::identify(cli),
        }
    }

    pub(super) fn confirmed(&self) -> Option<Profile> {
        let id = self.executable.as_ref()?;
        let file = OpenOptions::new()
            .read(true)
            .custom_flags(libc::O_NOFOLLOW | libc::O_NONBLOCK)
            .open(&self.path)
            .ok()?;
        if !file.metadata().ok()?.is_file() {
            return None;
        }
        let entry: Entry = serde_json::from_reader(BufReader::new(file.take(1024))).ok()?;
        (entry.executable == *id).then_some(entry.profile)
    }

    pub(super) fn remember(&self, profile: Profile) {
        let Some(executable) = Executable::identify(self.cli) else {
            return;
        };
        if Some(&executable) != self.executable.as_ref() {
            return;
        }
        let entry = Entry {
            executable,
            profile,
        };
        let Ok(bytes) = serde_json::to_vec(&entry) else {
            return;
        };
        if let Ok(mut file) = tempfile::NamedTempFile::new_in(self.data) {
            if file.write_all(&bytes).is_ok() {
                let _ = file.persist(&self.path);
            }
        }
    }
}
