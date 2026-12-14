//! Failed migration backups must remain retryable without losing legacy bytes.

use std::fs;

use anolisa_core::state::StateError;
use anolisa_core::state_store::{StateStore, legacy_backup_path};

const LEGACY: &str = "schema_version = 4\nupdated_at = \"2026-12-12T00:00:00Z\"\ninstall_mode = \"user\"\nprefix = \"/tmp/anolisa\"\nanolisa_version = \"0.2.4\"\n";

#[test]
fn migration_backup_preserves_original_bytes_and_permissions() {
    let directory = tempfile::tempdir().unwrap();
    let path = directory.path().join("installed.toml");
    fs::write(&path, LEGACY).unwrap();
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        fs::set_permissions(&path, fs::Permissions::from_mode(0o640)).unwrap();
    }

    let store = StateStore::load(&path, 1000).unwrap();
    store.save(&path).unwrap();
    let backup = legacy_backup_path(&path);
    assert_eq!(fs::read(&backup).unwrap(), LEGACY.as_bytes());
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        assert_eq!(
            fs::metadata(&backup).unwrap().permissions().mode() & 0o777,
            0o640
        );
    }

    // Another legacy file at the state path must not replace the first backup.
    fs::write(&path, format!("{LEGACY}# later operator edit\n")).unwrap();
    store.save(&path).unwrap();
    assert_eq!(fs::read(&backup).unwrap(), LEGACY.as_bytes());
    assert_eq!(fs::read_dir(directory.path()).unwrap().count(), 2);
}

#[test]
fn backup_directory_blocks_migration_until_moved_aside() {
    let directory = tempfile::tempdir().unwrap();
    let path = directory.path().join("installed.toml");
    let backup = legacy_backup_path(&path);
    fs::write(&path, LEGACY).unwrap();
    fs::create_dir(&backup).unwrap();
    let store = StateStore::load(&path, 1000).unwrap();

    assert!(matches!(
        store.save(&path),
        Err(StateError::Io { path, .. }) if path == backup
    ));
    assert_eq!(fs::read(&path).unwrap(), LEGACY.as_bytes());
    fs::remove_dir(&backup).unwrap();

    store.save(&path).unwrap();
    assert_eq!(fs::read(&backup).unwrap(), LEGACY.as_bytes());
    assert!(
        !StateStore::load(&path, 1000)
            .unwrap()
            .migrated_from_legacy()
    );
}

#[cfg(unix)]
#[test]
fn backup_symlinks_never_substitute_for_a_regular_backup() {
    use std::os::unix::fs::symlink;

    let directory = tempfile::tempdir().unwrap();
    let path = directory.path().join("installed.toml");
    let backup = legacy_backup_path(&path);
    let existing = directory.path().join("existing");
    let missing = directory.path().join("missing");
    fs::write(&path, LEGACY).unwrap();
    fs::write(&existing, "unrelated").unwrap();
    let store = StateStore::load(&path, 1000).unwrap();

    for target in [&missing, &existing] {
        symlink(target, &backup).unwrap();
        assert!(matches!(
            store.save(&path),
            Err(StateError::Io { path, .. }) if path == backup
        ));
        assert_eq!(fs::read(&path).unwrap(), LEGACY.as_bytes());
        assert_eq!(&fs::read_link(&backup).unwrap(), target);
        assert!(!missing.exists());
        assert_eq!(fs::read_to_string(&existing).unwrap(), "unrelated");
        fs::remove_file(&backup).unwrap();
    }
}

#[cfg(target_os = "linux")]
#[test]
fn failed_legacy_backup_is_recreated_before_migration() {
    use std::process::Command;

    use nix::libc;

    const CHILD: &str = "ANOLISA_LEGACY_BACKUP_LIMIT_CHILD";
    if std::env::var_os(CHILD).is_none() {
        let output = Command::new(std::env::current_exe().unwrap())
            .args([
                "--exact",
                "failed_legacy_backup_is_recreated_before_migration",
                "--nocapture",
            ])
            .env(CHILD, "1")
            .output()
            .unwrap();
        let stdout = String::from_utf8_lossy(&output.stdout);
        assert!(
            output.status.success() && stdout.contains("1 passed; 0 failed; 0 ignored"),
            "{}{}",
            stdout,
            String::from_utf8_lossy(&output.stderr)
        );
        return;
    }

    let directory = tempfile::tempdir().unwrap();
    let path = directory.path().join("installed.toml");
    let original = format!("{LEGACY}# {}\n", "legacy operator metadata ".repeat(256));
    fs::write(&path, original.as_bytes()).unwrap();
    let store = StateStore::load(&path, 1000).unwrap();
    assert!(store.migrated_from_legacy());
    let backup = legacy_backup_path(&path);

    let mut previous = libc::rlimit {
        rlim_cur: 0,
        rlim_max: 0,
    };
    // Only this child changes its process limits and signal disposition.
    unsafe {
        assert_eq!(libc::getrlimit(libc::RLIMIT_FSIZE, &mut previous), 0);
    }
    let limited = libc::rlimit {
        rlim_cur: 1024,
        rlim_max: previous.rlim_max,
    };
    let handler = unsafe { libc::signal(libc::SIGXFSZ, libc::SIG_IGN) };
    assert_ne!(handler, libc::SIG_ERR);
    unsafe {
        assert_eq!(libc::setrlimit(libc::RLIMIT_FSIZE, &limited), 0);
    }
    let failure = store.save(&path);
    unsafe {
        assert_eq!(libc::setrlimit(libc::RLIMIT_FSIZE, &previous), 0);
        assert_ne!(libc::signal(libc::SIGXFSZ, handler), libc::SIG_ERR);
    }

    assert!(
        failure.is_err(),
        "the kernel must reject the oversized backup"
    );
    assert_eq!(fs::read(&path).unwrap(), original.as_bytes());
    let partial_backup_existed = backup.exists();
    store.save(&path).unwrap();
    let preserved = fs::read(&backup).unwrap();
    assert_eq!(
        preserved.len(),
        original.len(),
        "retry must preserve the complete legacy backup"
    );
    assert_eq!(preserved, original.as_bytes());
    assert!(
        !partial_backup_existed,
        "failed writes must not publish a backup"
    );
    assert!(
        !StateStore::load(&path, 1000)
            .unwrap()
            .migrated_from_legacy()
    );
    assert_eq!(fs::read_dir(directory.path()).unwrap().count(), 2);
}
