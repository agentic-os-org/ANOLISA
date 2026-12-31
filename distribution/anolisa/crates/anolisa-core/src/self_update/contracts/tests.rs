use super::super::{
    ReleaseArtifact, SelfUpdateError, backup_path, hex_lower, perform_update,
    perform_update_checked, staging_path,
};
use super::*;
use sha2::{Digest, Sha256};
use std::net::TcpListener;
use std::os::unix::fs::PermissionsExt as _;
use std::thread;
use tempfile::{TempDir, tempdir};

const WS_CKPT: &str = "share/anolisa/components/ws-ckpt/component.toml";
const MEMORY: &str = "share/anolisa/components/agent-memory/component.toml";

/// An archive laid out like `packaging/prebuilt/package.sh` output.
fn release_archive(entries: &[(&str, &[u8])]) -> Vec<u8> {
    use flate2::{Compression, write::GzEncoder};
    let mut builder = tar::Builder::new(GzEncoder::new(Vec::new(), Compression::fast()));
    let mut all = vec![("./bin/anolisa", b"new-cli".as_slice())];
    all.extend_from_slice(entries);
    for (name, data) in all {
        let mut header = tar::Header::new_gnu();
        header.set_size(data.len() as u64);
        header.set_mode(0o644);
        header.set_cksum();
        builder.append_data(&mut header, name, data).unwrap();
    }
    builder.into_inner().unwrap().finish().unwrap()
}

fn artifact(archive: Vec<u8>) -> ReleaseArtifact {
    let sha256 = hex_lower(&Sha256::digest(&archive));
    let size = archive.len() as u64;
    let listener = TcpListener::bind("127.0.0.1:0").unwrap();
    let url = format!("http://{}/anolisa.tar.gz", listener.local_addr().unwrap());
    thread::spawn(move || {
        let (mut stream, _) = listener.accept().unwrap();
        let _ = stream.read(&mut [0u8; 1024]);
        let head = format!(
            "HTTP/1.1 200 OK\r\nContent-Length: {}\r\nConnection: close\r\n\r\n",
            archive.len()
        );
        stream.write_all(head.as_bytes()).unwrap();
        stream.write_all(&archive).unwrap();
    });
    ReleaseArtifact {
        os: "linux".into(),
        arch: "x86_64".into(),
        url,
        sha256,
        size: Some(size),
    }
}

/// `<prefix>/bin/anolisa` with an old ws-ckpt contract and unrelated files.
fn installed_prefix() -> (TempDir, PathBuf) {
    let prefix = tempdir().unwrap();
    let cli = prefix.path().join("bin/anolisa");
    fs::create_dir_all(cli.parent().unwrap()).unwrap();
    fs::write(&cli, b"old-cli").unwrap();
    let contract = prefix.path().join(WS_CKPT);
    fs::create_dir_all(contract.parent().unwrap()).unwrap();
    fs::write(&contract, b"old-contract").unwrap();
    fs::write(contract.with_file_name("notes.txt"), b"keep").unwrap();
    fs::create_dir_all(prefix.path().join("share/anolisa/templates")).unwrap();
    fs::write(prefix.path().join("share/anolisa/templates/t"), b"keep").unwrap();
    (prefix, cli)
}

fn read(prefix: &TempDir, path: &str) -> Vec<u8> {
    fs::read(prefix.path().join(path)).unwrap()
}

fn mode(path: &Path) -> u32 {
    fs::metadata(path).unwrap().permissions().mode() & 0o7777
}

fn assert_no_leftovers(prefix: &TempDir) {
    for path in [WS_CKPT, MEMORY] {
        let path = prefix.path().join(path);
        assert!(!staging_path(&path).exists(), "{} staging", path.display());
        assert!(!backup_path(&path).exists(), "{} backup", path.display());
    }
}

fn assert_unrelated_files_kept(prefix: &TempDir) {
    assert_eq!(
        read(prefix, "share/anolisa/components/ws-ckpt/notes.txt"),
        b"keep"
    );
    assert_eq!(read(prefix, "share/anolisa/templates/t"), b"keep");
}

#[test]
fn update_installs_the_archive_contracts_with_the_programs() {
    let (prefix, cli) = installed_prefix();
    let contract = prefix.path().join(WS_CKPT);
    fs::set_permissions(&contract, fs::Permissions::from_mode(0o640)).unwrap();
    let archive = release_archive(&[(WS_CKPT, b"new-contract"), (MEMORY, b"memory-contract")]);

    perform_update(&artifact(archive), &cli, None).unwrap();

    assert_eq!(fs::read(&cli).unwrap(), b"new-cli");
    assert_eq!(fs::read(&contract).unwrap(), b"new-contract");
    assert_eq!(mode(&contract), 0o640, "a replaced contract keeps its mode");
    assert_eq!(read(&prefix, MEMORY), b"memory-contract");
    assert_eq!(mode(&prefix.path().join(MEMORY)), 0o644);
    assert_eq!(mode(prefix.path().join(MEMORY).parent().unwrap()), 0o755);
    assert_unrelated_files_kept(&prefix);
    assert_no_leftovers(&prefix);
}

#[test]
fn legacy_archive_without_contracts_keeps_installed_contracts() {
    let (prefix, cli) = installed_prefix();
    perform_update(&artifact(release_archive(&[])), &cli, None).unwrap();
    assert_eq!(fs::read(&cli).unwrap(), b"new-cli");
    assert_eq!(read(&prefix, WS_CKPT), b"old-contract");
    assert_no_leftovers(&prefix);
}

#[test]
fn cli_without_a_datadir_gets_one_like_a_fresh_install() {
    let dir = tempdir().unwrap();
    let cli = dir.path().join("bin/anolisa");
    fs::create_dir_all(cli.parent().unwrap()).unwrap();
    fs::write(&cli, b"old-cli").unwrap();
    perform_update(&artifact(release_archive(&[(WS_CKPT, b"new")])), &cli, None).unwrap();
    assert_eq!(fs::read(&cli).unwrap(), b"new-cli");
    assert_eq!(fs::read(dir.path().join(WS_CKPT)).unwrap(), b"new");
    for level in ["share", "share/anolisa", "share/anolisa/components"] {
        assert_eq!(mode(&dir.path().join(level)), 0o755, "{level}");
    }
}

#[test]
fn symlinked_contract_directory_is_refused_before_any_change() {
    let (prefix, cli) = installed_prefix();
    let real = prefix.path().join("real-components");
    fs::rename(prefix.path().join("share/anolisa/components"), &real).unwrap();
    std::os::unix::fs::symlink(&real, prefix.path().join("share/anolisa/components")).unwrap();

    let error =
        perform_update(&artifact(release_archive(&[(WS_CKPT, b"new")])), &cli, None).unwrap_err();

    assert!(
        matches!(error, SelfUpdateError::ContractRefused { .. }),
        "{error}"
    );
    assert_eq!(fs::read(&cli).unwrap(), b"old-cli");
    assert_eq!(
        fs::read(real.join("ws-ckpt/component.toml")).unwrap(),
        b"old-contract"
    );
}

#[test]
fn refused_contract_leaves_programs_and_contracts_unchanged() {
    let (prefix, cli) = installed_prefix();
    let archive = release_archive(&[(MEMORY, b"memory-contract"), (WS_CKPT, b"new-contract")]);
    let check = |component: &str, _: &Path| {
        if component == "ws-ckpt" {
            Err("owned by RPM package ws-ckpt".to_string())
        } else {
            Ok(())
        }
    };

    let error = perform_update_checked(&artifact(archive), &cli, None, &check).unwrap_err();

    assert!(
        matches!(&error, SelfUpdateError::ContractRefused { path, reason }
            if path.ends_with(WS_CKPT) && reason.contains("ws-ckpt")),
        "{error}"
    );
    assert_eq!(fs::read(&cli).unwrap(), b"old-cli");
    assert!(!backup_path(&cli).exists());
    assert!(!staging_path(&cli).exists());
    assert_eq!(read(&prefix, WS_CKPT), b"old-contract");
    assert!(
        !prefix.path().join(MEMORY).parent().unwrap().exists(),
        "a staged new component directory is removed"
    );
    assert_unrelated_files_kept(&prefix);
    assert_no_leftovers(&prefix);
}

#[test]
fn installed_contract_symlink_is_refused_before_any_change() {
    let (prefix, cli) = installed_prefix();
    let contract = prefix.path().join(WS_CKPT);
    let elsewhere = prefix.path().join("elsewhere.toml");
    fs::write(&elsewhere, b"not ours").unwrap();
    fs::remove_file(&contract).unwrap();
    std::os::unix::fs::symlink(&elsewhere, &contract).unwrap();

    let error =
        perform_update(&artifact(release_archive(&[(WS_CKPT, b"new")])), &cli, None).unwrap_err();

    assert!(
        matches!(error, SelfUpdateError::ContractRefused { .. }),
        "{error}"
    );
    assert_eq!(fs::read(&cli).unwrap(), b"old-cli");
    assert_eq!(fs::read(&elsewhere).unwrap(), b"not ours");
    assert!(
        fs::symlink_metadata(&contract)
            .unwrap()
            .file_type()
            .is_symlink()
    );
}

#[test]
fn failed_program_swap_restores_the_previous_contracts() {
    let (prefix, cli) = installed_prefix();
    // An installed worker symlink makes the program swap fail after the
    // contracts were committed.
    let worker = cli.with_file_name("anolisa-telemetry");
    let elsewhere = prefix.path().join("elsewhere");
    fs::write(&elsewhere, b"not ours").unwrap();
    std::os::unix::fs::symlink(&elsewhere, &worker).unwrap();
    let archive = release_archive(&[
        ("./bin/anolisa-telemetry", b"new-worker"),
        (WS_CKPT, b"new-contract"),
        (MEMORY, b"memory-contract"),
    ]);

    assert!(perform_update(&artifact(archive), &cli, None).is_err());

    assert_eq!(fs::read(&cli).unwrap(), b"old-cli");
    assert_eq!(read(&prefix, WS_CKPT), b"old-contract");
    assert!(!prefix.path().join(MEMORY).exists());
    assert!(!prefix.path().join(MEMORY).parent().unwrap().exists());
    assert_unrelated_files_kept(&prefix);
    assert_no_leftovers(&prefix);
}

#[test]
fn a_failed_contract_swap_restores_the_ones_already_swapped() {
    let (prefix, cli) = installed_prefix();
    let contracts = vec![
        ArchiveContract {
            component: "ws-ckpt".into(),
            content: b"new-contract".to_vec(),
        },
        ArchiveContract {
            component: "agent-memory".into(),
            content: b"memory-contract".to_vec(),
        },
    ];
    let meta = fs::metadata(&cli).unwrap();
    let mut update =
        ContractUpdate::stage(prefix.path(), contracts, &meta, &|_, _| Ok(())).unwrap();
    // Lose the second staged file so its swap fails after the first.
    fs::remove_file(staging_path(&prefix.path().join(MEMORY))).unwrap();

    assert!(update.commit().is_err());
    update.discard();

    assert_eq!(read(&prefix, WS_CKPT), b"old-contract");
    assert!(!prefix.path().join(MEMORY).parent().unwrap().exists());
    assert_no_leftovers(&prefix);
}

/// Files beside the ws-ckpt contract that this updater did not create.
fn add_earlier_files(prefix: &TempDir) -> [PathBuf; 2] {
    let contract = prefix.path().join(WS_CKPT);
    let files = [backup_path(&contract), staging_path(&contract)];
    for file in &files {
        fs::write(file, b"earlier").unwrap();
    }
    files
}

fn files_in(dir: &Path) -> Vec<String> {
    let mut names: Vec<_> = fs::read_dir(dir)
        .unwrap()
        .map(|entry| entry.unwrap().file_name().into_string().unwrap())
        .collect();
    names.sort();
    names
}

fn assert_only_earlier_files_remain(prefix: &TempDir, earlier: &[PathBuf]) {
    for file in earlier {
        assert_eq!(fs::read(file).unwrap(), b"earlier", "{}", file.display());
    }
    assert_eq!(
        files_in(prefix.path().join(WS_CKPT).parent().unwrap()),
        [
            "component.toml",
            "component.toml.new.tmp",
            "component.toml.old",
            "notes.txt"
        ]
    );
}

#[test]
fn earlier_backup_survives_a_refused_update() {
    let (prefix, cli) = installed_prefix();
    let earlier = add_earlier_files(&prefix);
    // The ws-ckpt contract is staged before the later one is refused.
    let later = prefix.path().join(MEMORY);
    fs::create_dir_all(later.parent().unwrap()).unwrap();
    std::os::unix::fs::symlink(prefix.path().join("elsewhere"), &later).unwrap();
    let archive = release_archive(&[(WS_CKPT, b"new-contract"), (MEMORY, b"memory-contract")]);

    let error = perform_update(&artifact(archive), &cli, None).unwrap_err();

    assert!(
        matches!(error, SelfUpdateError::ContractRefused { .. }),
        "{error}"
    );
    assert_eq!(fs::read(&cli).unwrap(), b"old-cli");
    assert_eq!(read(&prefix, WS_CKPT), b"old-contract");
    assert_only_earlier_files_remain(&prefix, &earlier);
}

#[test]
fn earlier_backup_survives_success_and_rollback() {
    for swap_fails in [false, true] {
        let (prefix, cli) = installed_prefix();
        let earlier = add_earlier_files(&prefix);
        let mut entries: Vec<(&str, &[u8])> = vec![(WS_CKPT, b"new-contract")];
        if swap_fails {
            let worker = cli.with_file_name("anolisa-telemetry");
            std::os::unix::fs::symlink(prefix.path().join("elsewhere"), worker).unwrap();
            entries.push(("./bin/anolisa-telemetry", b"new-worker"));
        }

        let result = perform_update(&artifact(release_archive(&entries)), &cli, None);

        assert_eq!(result.is_err(), swap_fails);
        let expected: &[u8] = if swap_fails {
            b"old-contract"
        } else {
            b"new-contract"
        };
        assert_eq!(read(&prefix, WS_CKPT), expected);
        assert_only_earlier_files_remain(&prefix, &earlier);
    }
}

#[test]
fn recovery_copy_of_a_failed_rollback_survives_the_next_update() {
    let (prefix, cli) = installed_prefix();
    let contract = prefix.path().join(WS_CKPT);
    let contracts = vec![ArchiveContract {
        component: "ws-ckpt".into(),
        content: b"new-contract".to_vec(),
    }];
    let meta = fs::metadata(&cli).unwrap();
    let mut update =
        ContractUpdate::stage(prefix.path(), contracts, &meta, &|_, _| Ok(())).unwrap();
    update.commit().unwrap();
    // A directory in the way makes restoring the old contract fail.
    fs::remove_file(&contract).unwrap();
    fs::create_dir(&contract).unwrap();
    assert!(matches!(
        update.roll_back(),
        Err(SelfUpdateError::RollbackFailed { .. })
    ));
    update.discard();
    fs::remove_dir(&contract).unwrap();
    assert_eq!(fs::read(backup_path(&contract)).unwrap(), b"old-contract");

    let archive = release_archive(&[(WS_CKPT, b"newer-contract")]);
    perform_update(&artifact(archive), &cli, None).unwrap();

    assert_eq!(fs::read(&contract).unwrap(), b"newer-contract");
    assert_eq!(fs::read(backup_path(&contract)).unwrap(), b"old-contract");
}

#[test]
fn archive_reader_accepts_only_plain_contract_entries() {
    let dir = tempdir().unwrap();
    let path = dir.path().join("a.tar.gz");
    fs::write(
        &path,
        release_archive(&[
            ("share/anolisa/components/ws-ckpt/component.toml", b"ws"),
            ("./share/anolisa/components/cosh-ng/component.toml", b"cosh"),
            ("share/anolisa/components/Upper/component.toml", b"x"),
            (
                "share/anolisa/components/ws-ckpt/extra/component.toml",
                b"x",
            ),
            ("share/anolisa/components/sec-core/other.toml", b"x"),
            ("share/anolisa/templates/component.toml", b"x"),
        ]),
    )
    .unwrap();
    let found = read_archive_contracts(&path).unwrap();
    assert_eq!(
        found,
        vec![
            ArchiveContract {
                component: "ws-ckpt".into(),
                content: b"ws".to_vec()
            },
            ArchiveContract {
                component: "cosh-ng".into(),
                content: b"cosh".to_vec()
            },
        ]
    );
    for unsafe_path in [
        "../share/anolisa/components/x/component.toml",
        "/share/anolisa/components/x/component.toml",
    ] {
        assert_eq!(
            contract_component(Path::new(unsafe_path)),
            None,
            "{unsafe_path}"
        );
    }
}

#[test]
fn archive_reader_rejects_duplicate_or_oversized_contracts() {
    let dir = tempdir().unwrap();
    let path = dir.path().join("a.tar.gz");
    fs::write(
        &path,
        release_archive(&[(WS_CKPT, b"a"), (&format!("./{WS_CKPT}"), b"b")]),
    )
    .unwrap();
    assert!(matches!(
        read_archive_contracts(&path),
        Err(SelfUpdateError::ExtractFailed { reason }) if reason.contains("duplicate")
    ));
    let big = vec![b'x'; MAX_CONTRACT_BYTES as usize + 1];
    fs::write(&path, release_archive(&[(WS_CKPT, &big)])).unwrap();
    assert!(matches!(
        read_archive_contracts(&path),
        Err(SelfUpdateError::ExtractFailed { reason }) if reason.contains("exceeds")
    ));
}
