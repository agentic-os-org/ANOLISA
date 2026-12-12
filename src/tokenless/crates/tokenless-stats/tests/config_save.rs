//! Configuration saves preserve readable settings when the filesystem rejects an update.

use std::fs;
use std::path::{Path, PathBuf};

use tokenless_stats::{DomainRolloutMode, RtkRolloutConfig, TokenlessConfig};

struct ConfigPathGuard;

impl ConfigPathGuard {
    fn new(path: &Path) -> Self {
        TokenlessConfig::override_config_path_for_tests(Some(path.to_path_buf()));
        Self
    }
}

impl Drop for ConfigPathGuard {
    fn drop(&mut self) {
        TokenlessConfig::override_config_path_for_tests(None);
    }
}

fn fixture() -> TokenlessConfig {
    TokenlessConfig {
        stats_enabled: true,
        sls_enabled: false,
        compression_enabled: false,
        stats_retention_days: Some(90),
        stats_text_retention_days: Some(14),
        rtk_rollout: RtkRolloutConfig {
            search: DomainRolloutMode::PretoolRtk,
            vcs: DomainRolloutMode::PosttoolNative,
            build_test: DomainRolloutMode::PretoolRtk,
            lint: DomainRolloutMode::PosttoolNative,
            cloud_net: DomainRolloutMode::PosttoolNative,
        },
        exclude_commands: (0..160)
            .map(|index| format!("private-command-{index:03}"))
            .collect(),
    }
}

fn assert_saved(expected: &TokenlessConfig) {
    let actual = TokenlessConfig::load_from_file();
    assert_eq!(
        serde_json::to_value(actual).unwrap(),
        serde_json::to_value(expected).unwrap()
    );
}

fn entries(directory: &Path) -> Vec<PathBuf> {
    let mut result: Vec<_> = fs::read_dir(directory)
        .unwrap()
        .map(|entry| entry.unwrap().file_name().into())
        .collect();
    result.sort();
    result
}

#[test]
fn creates_and_replaces_complete_private_configuration() {
    let directory = tempfile::tempdir().unwrap();
    let path = directory.path().join("nested/config.json");
    let _guard = ConfigPathGuard::new(&path);
    let mut config = fixture();

    config.save().unwrap();
    assert_saved(&config);
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        assert_eq!(
            fs::metadata(&path).unwrap().permissions().mode() & 0o777,
            0o600
        );
        fs::set_permissions(&path, fs::Permissions::from_mode(0o644)).unwrap();
    }

    config.stats_enabled = false;
    config.save().unwrap();
    assert_saved(&config);
    assert_eq!(
        entries(path.parent().unwrap()),
        vec![PathBuf::from("config.json")]
    );
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        assert_eq!(
            fs::metadata(path).unwrap().permissions().mode() & 0o777,
            0o600
        );
    }
}

#[cfg(unix)]
#[test]
fn preserves_existing_and_dangling_final_symlinks() {
    use std::os::unix::fs::{PermissionsExt, symlink};

    for target_exists in [true, false] {
        let directory = tempfile::tempdir().unwrap();
        let path = directory.path().join("config.json");
        let target = directory.path().join("settings.json");
        if target_exists {
            fs::write(&target, serde_json::to_vec_pretty(&fixture()).unwrap()).unwrap();
        }
        symlink("settings.json", &path).unwrap();
        let _guard = ConfigPathGuard::new(&path);
        let mut config = fixture();
        config.stats_enabled = false;

        config.save().unwrap();

        assert!(
            fs::symlink_metadata(&path)
                .unwrap()
                .file_type()
                .is_symlink()
        );
        assert_eq!(
            fs::read_link(&path).unwrap(),
            PathBuf::from("settings.json")
        );
        assert_saved(&config);
        assert_eq!(
            fs::metadata(target).unwrap().permissions().mode() & 0o777,
            0o600
        );
        assert_eq!(
            entries(directory.path()),
            vec![PathBuf::from("config.json"), PathBuf::from("settings.json")]
        );
    }
}

#[cfg(unix)]
#[test]
fn preserves_existing_file_write_access_checks() {
    use std::os::unix::fs::PermissionsExt;

    let directory = tempfile::tempdir().unwrap();
    let path = directory.path().join("config.json");
    let original = serde_json::to_vec_pretty(&fixture()).unwrap();
    fs::write(&path, &original).unwrap();
    fs::set_permissions(&path, fs::Permissions::from_mode(0o444)).unwrap();
    let _guard = ConfigPathGuard::new(&path);
    let can_write = fs::OpenOptions::new().write(true).open(&path).is_ok();
    let mut config = fixture();
    config.stats_enabled = false;

    let result = config.save();

    if can_write {
        // Privileged accounts may write a mode-0444 file; check the actual OS decision.
        result.unwrap();
        assert_saved(&config);
    } else {
        assert!(result.is_err());
        assert_eq!(fs::read(&path).unwrap(), original);
        assert_eq!(
            fs::metadata(&path).unwrap().permissions().mode() & 0o777,
            0o444
        );
    }
    assert_eq!(
        entries(directory.path()),
        vec![PathBuf::from("config.json")]
    );
}

#[cfg(unix)]
#[test]
fn refuses_hard_linked_configuration_without_changing_aliases() {
    let directory = tempfile::tempdir().unwrap();
    let path = directory.path().join("config.json");
    let alias = directory.path().join("alias.json");
    let original = serde_json::to_vec_pretty(&fixture()).unwrap();
    fs::write(&path, &original).unwrap();
    fs::hard_link(&path, &alias).unwrap();
    let _guard = ConfigPathGuard::new(&path);
    let mut config = fixture();
    config.stats_enabled = false;

    assert!(config.save().is_err());
    assert_eq!(fs::read(&path).unwrap(), original);
    assert_eq!(fs::read(alias).unwrap(), original);
    assert_eq!(
        entries(directory.path()),
        vec![PathBuf::from("alias.json"), PathBuf::from("config.json")]
    );
}

#[cfg(unix)]
fn limited_child(directory: &Path, nonce: &str) {
    let temporary_root = fs::canonicalize(std::env::temp_dir()).unwrap();
    assert_eq!(fs::canonicalize(directory).unwrap(), directory);
    assert!(directory.starts_with(temporary_root));
    assert!(
        directory
            .file_name()
            .unwrap()
            .to_str()
            .unwrap()
            .starts_with("tokenless-config-save-")
    );
    assert_eq!(
        fs::read_to_string(directory.join(".child-nonce")).unwrap(),
        nonce
    );
    let path = directory.join("config.json");
    let original = fs::read(&path).unwrap();
    assert!(original.len() > 4096);
    let _guard = ConfigPathGuard::new(&path);
    let mut config = TokenlessConfig::load_from_file();

    // The private file must remain usable even when the child masks every create bit.
    // SAFETY: this exact-test child is the only test in its process; restore before quota work.
    let previous_mask = unsafe { libc::umask(0o777) };
    let saved = config.save();
    unsafe { libc::umask(previous_mask) };
    saved.unwrap();
    use std::os::unix::fs::PermissionsExt;
    assert_eq!(
        fs::metadata(&path).unwrap().permissions().mode() & 0o777,
        0o600
    );
    assert_eq!(fs::read(&path).unwrap(), original);
    config.stats_enabled = false;

    // This is the exact-test subprocess: neither limits nor signal disposition affect Cargo
    // or the parent test process. Keep the hard limit unchanged and cap only new file writes.
    unsafe {
        assert_ne!(libc::signal(libc::SIGXFSZ, libc::SIG_IGN), libc::SIG_ERR);
        let mut limit = std::mem::zeroed::<libc::rlimit>();
        assert_eq!(libc::getrlimit(libc::RLIMIT_FSIZE, &mut limit), 0);
        limit.rlim_cur = 1024;
        assert_eq!(libc::setrlimit(libc::RLIMIT_FSIZE, &limit), 0);
    }

    let error = config.save().unwrap_err();
    assert_eq!(error.raw_os_error(), Some(libc::EFBIG));
    let after = fs::read(path).unwrap();
    assert_eq!(
        after.len(),
        original.len(),
        "failed save changed configuration length"
    );
    assert_eq!(after, original);
    assert_eq!(
        entries(directory),
        vec![PathBuf::from(".child-nonce"), PathBuf::from("config.json")]
    );
}

#[cfg(unix)]
#[test]
fn failed_save_preserves_configuration_and_can_retry() {
    const CHILD_DIRECTORY: &str = "TOKENLESS_CONFIG_SAVE_TEST_DIRECTORY";
    const CHILD_NONCE: &str = "TOKENLESS_CONFIG_SAVE_TEST_NONCE";
    if let Some(directory) = std::env::var_os(CHILD_DIRECTORY) {
        limited_child(Path::new(&directory), &std::env::var(CHILD_NONCE).unwrap());
        return;
    }

    let temporary_root = fs::canonicalize(std::env::temp_dir()).unwrap();
    let directory = tempfile::Builder::new()
        .prefix("tokenless-config-save-")
        .tempdir_in(temporary_root)
        .unwrap();
    let nonce = format!(
        "{}:{}",
        directory.path().file_name().unwrap().to_str().unwrap(),
        std::process::id()
    );
    fs::write(directory.path().join(".child-nonce"), &nonce).unwrap();
    let path = directory.path().join("config.json");
    let original = serde_json::to_vec_pretty(&fixture()).unwrap();
    fs::write(&path, &original).unwrap();

    let output = std::process::Command::new(std::env::current_exe().unwrap())
        .args([
            "--exact",
            "failed_save_preserves_configuration_and_can_retry",
            "--nocapture",
            "--test-threads=1",
        ])
        .env(CHILD_DIRECTORY, directory.path())
        .env(CHILD_NONCE, nonce)
        .output()
        .unwrap();
    let stdout = String::from_utf8_lossy(&output.stdout);
    assert!(
        output.status.success(),
        "{stdout}\n{}",
        String::from_utf8_lossy(&output.stderr)
    );
    assert!(
        stdout.contains("test result: ok. 1 passed; 0 failed; 0 ignored;"),
        "{stdout}"
    );
    assert_eq!(fs::read(&path).unwrap(), original);
    assert_eq!(
        entries(directory.path()),
        vec![PathBuf::from(".child-nonce"), PathBuf::from("config.json")]
    );

    let _guard = ConfigPathGuard::new(&path);
    let mut config = TokenlessConfig::load_from_file();
    config.stats_enabled = false;
    config.save().unwrap();
    assert_saved(&config);
    assert_eq!(
        entries(directory.path()),
        vec![PathBuf::from(".child-nonce"), PathBuf::from("config.json")]
    );
}
