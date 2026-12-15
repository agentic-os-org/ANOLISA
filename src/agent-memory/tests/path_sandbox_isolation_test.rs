//! Integration tests for path-sandbox isolation, anchored descriptor operations,
//! reserved-entry filtering, and failure audit logging across agent-memory tools.

use std::os::unix::fs::symlink;

use tempfile::tempdir;

use agent_memory::config::{AppConfig, Profile};
use agent_memory::error::MemoryError;
use agent_memory::ns::paths::{resolve_for_create, resolve_path};
use agent_memory::service::MemoryService;
use agent_memory::session::resolve_in_scratch;
use agent_memory::tools::{GrepOptions, ListOptions};

fn setup(git_enabled: bool, max_read_bytes: Option<u64>) -> (tempfile::TempDir, MemoryService) {
    let tmp = tempdir().unwrap();
    let mut cfg = AppConfig::default();
    cfg.global.user_id = "sandbox-tester".into();
    cfg.memory.profile = Profile::Advanced;
    cfg.memory.paths.base_dir = tmp.path().join("store").to_string_lossy().into_owned();
    cfg.memory.session.base_dir = tmp.path().join("sessions").to_string_lossy().into_owned();
    cfg.memory.mount.strategy = agent_memory::mount::MountStrategyKind::Userland;
    cfg.memory.index.enabled = false;
    cfg.memory.git.enabled = git_enabled;
    cfg.memory.git.auto_commit = git_enabled;
    if let Some(cap) = max_read_bytes {
        cfg.memory.max_read_bytes = cap;
    }
    let svc = MemoryService::new(cfg).unwrap();
    (tmp, svc)
}

fn read_audit_entries(svc: &MemoryService) -> Vec<serde_json::Value> {
    let raw = std::fs::read_to_string(svc.mount.audit_log_path()).unwrap_or_default();
    raw.lines()
        .filter(|line| !line.trim().is_empty())
        .map(|line| serde_json::from_str(line).expect("valid audit JSON"))
        .collect()
}

fn has_audit_entry(svc: &MemoryService, tool: &str, path: &str, ok: bool) -> bool {
    read_audit_entries(svc).iter().any(|entry| {
        entry["tool"].as_str() == Some(tool)
            && entry["path"].as_str().unwrap_or("") == path
            && entry["ok"].as_bool() == Some(ok)
            && (ok || entry["error"].as_str().is_some_and(|msg| !msg.is_empty()))
    })
}

// ---------- 1-4: ns/paths.rs symlink & oracle hardening ----------

#[test]
fn resolve_path_rejects_ancestor_symlink_without_existence_oracle() {
    let (_tmp, svc) = setup(false, None);
    let outside = tempdir().unwrap();
    std::fs::write(outside.path().join("exists.txt"), "host secret").unwrap();
    symlink(outside.path(), svc.mount.root.join("out")).unwrap();

    for candidate in ["out/exists.txt", "out/missing.txt", "out/a/b/note.md"] {
        let err = resolve_path(&svc.mount, candidate).unwrap_err();
        assert!(
            matches!(err, MemoryError::PathOutsideMount(_)),
            "expected PathOutsideMount for {candidate}, got {err:?}"
        );
        let create_err = resolve_for_create(&svc.mount, candidate).unwrap_err();
        assert!(
            matches!(create_err, MemoryError::PathOutsideMount(_)),
            "expected PathOutsideMount from resolve_for_create for {candidate}, got {create_err:?}"
        );
    }

    // Reading existing vs non-existing paths through an external symlink must
    // produce the exact same PathOutsideMount error (no host existence oracle).
    let existing_err = svc.read("out/exists.txt").unwrap_err();
    let missing_err = svc.read("out/missing.txt").unwrap_err();
    assert!(matches!(existing_err, MemoryError::PathOutsideMount(_)));
    assert!(matches!(missing_err, MemoryError::PathOutsideMount(_)));
}

#[test]
fn resolve_path_rejects_intra_mount_symlinks_including_reserved_targets() {
    let (_tmp, svc) = setup(true, None);
    svc.write("notes/real.md", "real", false).unwrap();

    symlink(
        svc.mount.root.join(".anolisa/audit.log"),
        svc.mount.root.join("link_audit"),
    )
    .unwrap();
    symlink(
        svc.mount.root.join(".anolisa"),
        svc.mount.root.join("link_anolisa"),
    )
    .unwrap();
    symlink(svc.mount.root.join(".git"), svc.mount.root.join("link_git")).unwrap();
    symlink(
        svc.mount.root.join(".gitignore"),
        svc.mount.root.join("link_gitignore"),
    )
    .unwrap();
    symlink(
        svc.mount.root.join("notes/real.md"),
        svc.mount.root.join("link_real"),
    )
    .unwrap();

    for candidate in [
        "link_audit",
        "link_anolisa",
        "link_anolisa/audit.log",
        "link_git",
        "link_git/HEAD",
        "link_gitignore",
        "link_real",
    ] {
        let err = resolve_path(&svc.mount, candidate).unwrap_err();
        assert!(
            matches!(err, MemoryError::PathOutsideMount(_)),
            "intra-mount symlink '{candidate}' must be rejected as PathOutsideMount, got {err:?}"
        );
    }
}

#[test]
fn resolve_path_rejects_dangling_symlinks_uniformly() {
    let (_tmp, svc) = setup(false, None);
    let outside = tempdir().unwrap();

    symlink(
        outside.path().join("does-not-exist"),
        svc.mount.root.join("dead_outside"),
    )
    .unwrap();
    symlink(
        svc.mount.root.join("notes/does-not-exist.md"),
        svc.mount.root.join("dead_inside"),
    )
    .unwrap();

    for candidate in [
        "dead_outside",
        "dead_outside/sub/note.md",
        "dead_inside",
        "dead_inside/sub/note.md",
    ] {
        let err = resolve_path(&svc.mount, candidate).unwrap_err();
        assert!(
            matches!(err, MemoryError::PathOutsideMount(_)),
            "dangling symlink '{candidate}' must return PathOutsideMount, got {err:?}"
        );
    }
}

#[test]
fn resolve_path_breaks_on_regular_file_ancestor_without_enotdir() {
    let (_tmp, svc) = setup(false, None);
    svc.write("notes/regular.md", "content", false).unwrap();

    // Compatibility contract for overwrite-import: regular non-symlink file
    // ancestors terminate prefix probing cleanly instead of failing ENOTDIR.
    let resolved = resolve_path(&svc.mount, "notes/regular.md/child.md").unwrap();
    assert_eq!(resolved, svc.mount.root.join("notes/regular.md/child.md"));

    // Contrast with a symlink pointing to that same regular file: still rejected.
    symlink(
        svc.mount.root.join("notes/regular.md"),
        svc.mount.root.join("notes/link.md"),
    )
    .unwrap();
    let err = resolve_path(&svc.mount, "notes/link.md/child.md").unwrap_err();
    assert!(matches!(err, MemoryError::PathOutsideMount(_)));
}

// ---------- 5: session/paths.rs symlink & oracle hardening ----------

#[test]
fn resolve_in_scratch_rejects_ancestor_intra_and_dangling_symlinks_without_oracle() {
    let (_tmp, svc) = setup(false, None);
    let session = svc.session.as_ref().expect("session active");
    let scratch = session.scratch_root();
    let outside = tempdir().unwrap();

    std::fs::write(outside.path().join("exists.txt"), "host data").unwrap();
    std::fs::write(scratch.join("real.md"), "scratch data").unwrap();

    symlink(outside.path(), scratch.join("ext_dir")).unwrap();
    symlink("../meta.toml", scratch.join("to_meta")).unwrap();
    symlink("real.md", scratch.join("intra_link")).unwrap();
    symlink(
        outside.path().join("missing-target"),
        scratch.join("dangling"),
    )
    .unwrap();

    for candidate in [
        "ext_dir/exists.txt",
        "ext_dir/missing.txt",
        "ext_dir/a/b/note.md",
        "to_meta",
        "intra_link",
        "dangling",
        "dangling/nested/file.md",
    ] {
        let err = resolve_in_scratch(session, candidate).unwrap_err();
        assert!(
            matches!(err, MemoryError::PathOutsideMount(_)),
            "scratch path '{candidate}' must return PathOutsideMount, got {err:?}"
        );
    }
}

// ---------- 6-9: tools/promote.rs anchored ops & failure audit ----------

#[test]
fn promote_rejects_ancestor_symlink_in_store_and_records_audit() {
    let (_tmp, svc) = setup(false, None);
    let outside = tempdir().unwrap();
    let session = svc.session.as_ref().expect("session active");

    std::fs::write(session.scratch_root().join("draft.md"), "secret draft").unwrap();
    symlink(outside.path(), svc.mount.root.join("escape")).unwrap();

    let err = svc
        .promote("draft.md", "escape/nested/a/b/note.md")
        .unwrap_err();
    assert!(
        matches!(err, MemoryError::PathOutsideMount(_)),
        "expected PathOutsideMount, got {err:?}"
    );
    assert!(!outside.path().join("nested").exists());
    assert!(has_audit_entry(
        &svc,
        "mem_promote",
        "draft.md -> escape/nested/a/b/note.md",
        false
    ));
}

#[test]
fn promote_rejects_ancestor_and_dangling_symlinks_in_scratch_and_records_audit() {
    let (_tmp, svc) = setup(false, None);
    let outside = tempdir().unwrap();
    let session = svc.session.as_ref().expect("session active");
    let scratch = session.scratch_root();

    std::fs::write(outside.path().join("exists.txt"), "host secret").unwrap();
    symlink(outside.path(), scratch.join("ext")).unwrap();
    symlink(outside.path().join("nope"), scratch.join("dead")).unwrap();
    symlink("../meta.toml", scratch.join("meta_link")).unwrap();

    for (src, dst) in [
        ("ext/exists.txt", "notes/a.md"),
        ("ext/missing.txt", "notes/b.md"),
        ("dead", "notes/c.md"),
        ("meta_link", "notes/d.md"),
    ] {
        let err = svc.promote(src, dst).unwrap_err();
        assert!(
            matches!(err, MemoryError::PathOutsideMount(_)),
            "promote({src} -> {dst}) expected PathOutsideMount, got {err:?}"
        );
        assert!(
            !svc.mount.root.join(dst).exists(),
            "destination '{dst}' must not be created"
        );
        assert!(has_audit_entry(
            &svc,
            "mem_promote",
            &format!("{src} -> {dst}"),
            false
        ));
    }
}

#[test]
fn promote_rejects_fifo_without_blocking_and_records_audit() {
    let (_tmp, svc) = setup(false, None);
    let session = svc.session.as_ref().expect("session active");
    let fifo = session.scratch_root().join("trap.fifo");
    nix::unistd::mkfifo(&fifo, nix::sys::stat::Mode::from_bits_truncate(0o600)).unwrap();

    let err = svc.promote("trap.fifo", "notes/from_fifo.md").unwrap_err();
    assert!(
        matches!(err, MemoryError::InvalidArgument(_)),
        "expected InvalidArgument for FIFO, got {err:?}"
    );
    assert!(!svc.mount.root.join("notes/from_fifo.md").exists());
    assert!(has_audit_entry(
        &svc,
        "mem_promote",
        "trap.fifo -> notes/from_fifo.md",
        false
    ));
}

#[test]
fn promote_enforces_size_cap_and_creates_nested_parents_anchored() {
    let (_tmp, svc) = setup(false, Some(32));
    let session = svc.session.as_ref().expect("session active");
    let scratch = session.scratch_root();

    std::fs::write(scratch.join("too_big.md"), "x".repeat(64)).unwrap();
    let err = svc.promote("too_big.md", "notes/too_big.md").unwrap_err();
    assert!(matches!(err, MemoryError::InvalidArgument(_)));
    assert!(has_audit_entry(
        &svc,
        "mem_promote",
        "too_big.md -> notes/too_big.md",
        false
    ));

    std::fs::create_dir_all(scratch.join("sub")).unwrap();
    std::fs::write(scratch.join("sub/ok.md"), "bounded payload").unwrap();
    let written = svc.promote("sub/ok.md", "deep/a/b/ok.md").unwrap();
    assert_eq!(written, "bounded payload".len() as u64);
    assert_eq!(svc.read("deep/a/b/ok.md").unwrap(), "bounded payload");
    assert!(has_audit_entry(
        &svc,
        "mem_promote",
        "sub/ok.md -> deep/a/b/ok.md",
        true
    ));
}

// ---------- 10-11: tools/mkdir.rs anchored ops & failure audit ----------

#[test]
fn mkdir_rejects_ancestor_and_dangling_symlinks_and_records_audit() {
    let (_tmp, svc) = setup(false, None);
    let outside = tempdir().unwrap();

    symlink(outside.path(), svc.mount.root.join("out")).unwrap();
    symlink(
        outside.path().join("nonexistent"),
        svc.mount.root.join("dead"),
    )
    .unwrap();
    symlink(
        svc.mount.root.join(".anolisa"),
        svc.mount.root.join("meta_alias"),
    )
    .unwrap();

    for path in ["out/a/b/c", "dead/sub", "meta_alias/sub"] {
        let err = svc.mkdir(path).unwrap_err();
        assert!(
            matches!(err, MemoryError::PathOutsideMount(_)),
            "mkdir('{path}') expected PathOutsideMount, got {err:?}"
        );
        assert!(has_audit_entry(&svc, "mem_mkdir", path, false));
    }
    assert!(!outside.path().join("a").exists());
}

#[test]
fn mkdir_rejects_file_ancestor_and_records_audit() {
    let (_tmp, svc) = setup(false, None);
    svc.write("notes/blocker.md", "regular file", false)
        .unwrap();

    for path in ["notes/blocker.md", "notes/blocker.md/sub/dir"] {
        let err = svc.mkdir(path).unwrap_err();
        assert!(
            matches!(err, MemoryError::InvalidArgument(_)),
            "mkdir('{path}') expected InvalidArgument, got {err:?}"
        );
        assert!(has_audit_entry(&svc, "mem_mkdir", path, false));
    }
}

// ---------- 12-13: tools/remove.rs anchored ops & failure audit ----------

#[test]
fn remove_rejects_symlinks_and_nested_dir_symlink_and_records_audit() {
    let (_tmp, svc) = setup(false, None);
    let outside = tempdir().unwrap();
    let victim = outside.path().join("keep.txt");
    std::fs::write(&victim, "keep me").unwrap();

    symlink(&victim, svc.mount.root.join("trap_file")).unwrap();
    symlink(
        outside.path().join("missing"),
        svc.mount.root.join("trap_dead"),
    )
    .unwrap();
    std::fs::create_dir_all(svc.mount.root.join("dir_with_link")).unwrap();
    symlink(&victim, svc.mount.root.join("dir_with_link/inner_link")).unwrap();

    let err = svc.remove("trap_file", false).unwrap_err();
    assert!(matches!(err, MemoryError::PathOutsideMount(_)));
    assert!(has_audit_entry(&svc, "mem_remove", "trap_file", false));

    let err = svc.remove("trap_dead", false).unwrap_err();
    assert!(matches!(err, MemoryError::PathOutsideMount(_)));
    assert!(has_audit_entry(&svc, "mem_remove", "trap_dead", false));

    // Nested symlink inside target directory fails inside remove_dir_all_safe
    // and must still emit a failure AuditEntry (no silent early `?` return).
    let err = svc.remove("dir_with_link", true).unwrap_err();
    assert!(matches!(err, MemoryError::PathOutsideMount(_)));
    assert!(has_audit_entry(&svc, "mem_remove", "dir_with_link", false));

    assert_eq!(std::fs::read_to_string(&victim).unwrap(), "keep me");
}

#[test]
fn remove_unlinks_regular_file_anchored_and_audits_missing_error() {
    let (_tmp, svc) = setup(false, None);
    svc.write("a/b/target.md", "temporary", false).unwrap();

    svc.remove("a/b/target.md", false).unwrap();
    assert!(!svc.mount.root.join("a/b/target.md").exists());
    assert!(has_audit_entry(&svc, "mem_remove", "a/b/target.md", true));

    let err = svc.remove("a/b/target.md", false).unwrap_err();
    assert!(matches!(err, MemoryError::NotFound(_)));
    assert!(has_audit_entry(&svc, "mem_remove", "a/b/target.md", false));

    let err = svc.remove("missing_dir/file.md", false).unwrap_err();
    assert!(matches!(err, MemoryError::NotFound(_)));
    assert!(has_audit_entry(
        &svc,
        "mem_remove",
        "missing_dir/file.md",
        false
    ));
}

// ---------- 14-16: tools/list.rs & tools/memory_get_context.rs ----------

#[test]
fn list_hides_anolisa_and_all_git_reserved_entries_but_keeps_github() {
    let (_tmp, svc) = setup(true, None);
    svc.write("notes/visible.md", "visible note", false)
        .unwrap();
    svc.write(".github/workflows/ci.yml", "name: ci", false)
        .unwrap();

    // Plant additional reserved .git* files directly in mount root.
    std::fs::write(svc.mount.root.join(".gitattributes"), "* text=auto\n").unwrap();
    std::fs::write(svc.mount.root.join(".gitmodules"), "[submodule]\n").unwrap();
    std::fs::write(svc.mount.root.join(".gitkeep"), "").unwrap();

    for recursive in [false, true] {
        let entries = svc
            .list(
                "",
                ListOptions {
                    recursive,
                    glob: None,
                },
            )
            .unwrap();
        let paths: Vec<&str> = entries.iter().map(|e| e.path.as_str()).collect();
        for forbidden in [
            ".anolisa",
            ".git",
            ".gitignore",
            ".gitattributes",
            ".gitmodules",
            ".gitkeep",
        ] {
            assert!(
                !paths
                    .iter()
                    .any(|p| *p == forbidden || p.starts_with(&format!("{forbidden}/"))),
                "recursive={recursive}: mem_list leaked reserved entry '{forbidden}': {paths:?}"
            );
        }
        if recursive {
            assert!(paths.contains(&"notes/visible.md"), "{paths:?}");
            assert!(paths.contains(&".github/workflows/ci.yml"), "{paths:?}");
        } else {
            assert!(paths.contains(&"notes"), "{paths:?}");
            assert!(paths.contains(&".github"), "{paths:?}");
        }
    }
}

#[test]
fn list_rejects_symlink_dir_and_records_audit() {
    let (_tmp, svc) = setup(false, None);
    let outside = tempdir().unwrap();
    std::fs::write(outside.path().join("secret.txt"), "secret").unwrap();
    symlink(outside.path(), svc.mount.root.join("link_dir")).unwrap();

    for dir in ["link_dir", "link_dir/sub"] {
        let err = svc.list(dir, ListOptions::default()).unwrap_err();
        assert!(
            matches!(err, MemoryError::PathOutsideMount(_)),
            "list('{dir}') expected PathOutsideMount, got {err:?}"
        );
        assert!(has_audit_entry(&svc, "mem_list", dir, false));
    }
}

#[test]
fn memory_get_context_excludes_anolisa_and_all_git_reserved_files_but_keeps_github() {
    let (_tmp, svc) = setup(true, None);
    svc.write("notes/real.md", "VISIBLE_USER_NOTE_TOKEN", false)
        .unwrap();
    svc.write(".github/ci.md", "VISIBLE_GITHUB_DOC_TOKEN", false)
        .unwrap();

    std::fs::write(
        svc.mount.root.join(".gitignore"),
        ".anolisa/\nLEAK_GITIGNORE_TOKEN\n",
    )
    .unwrap();
    std::fs::write(
        svc.mount.root.join(".gitattributes"),
        "LEAK_GITATTRIBUTES_TOKEN\n",
    )
    .unwrap();
    std::fs::write(
        svc.mount.root.join(".gitmodules"),
        "LEAK_GITMODULES_TOKEN\n",
    )
    .unwrap();
    std::fs::write(
        svc.mount.root.join(".git/internal.md"),
        "LEAK_GIT_DIR_TOKEN\n",
    )
    .unwrap();
    std::fs::write(
        svc.mount.meta_dir.join("internal.md"),
        "LEAK_ANOLISA_TOKEN\n",
    )
    .unwrap();

    let ctx = svc.memory_get_context(8192).unwrap();
    assert!(ctx.contains("VISIBLE_USER_NOTE_TOKEN"), "{ctx}");
    assert!(ctx.contains("VISIBLE_GITHUB_DOC_TOKEN"), "{ctx}");
    for leaked in [
        "LEAK_GITIGNORE_TOKEN",
        "LEAK_GITATTRIBUTES_TOKEN",
        "LEAK_GITMODULES_TOKEN",
        "LEAK_GIT_DIR_TOKEN",
        "LEAK_ANOLISA_TOKEN",
        "## .gitignore",
        "## .gitattributes",
        "## .gitmodules",
        "## .git/",
        "## .anolisa/",
    ] {
        assert!(
            !ctx.contains(leaked),
            "memory_get_context leaked '{leaked}':\n{ctx}"
        );
    }
}

// ---------- 17-19: tools/mem_log.rs normalization, validation & audit ----------

#[test]
fn mem_log_normalizes_empty_and_dot_to_whole_repo_history() {
    let (_tmp, svc) = setup(true, None);
    svc.write("alpha.md", "a1", false).unwrap();
    svc.write("beta.md", "b1", false).unwrap();

    let all: Vec<String> = svc
        .mem_log(50, None)
        .unwrap()
        .into_iter()
        .map(|e| e.hash)
        .collect();
    let empty: Vec<String> = svc
        .mem_log(50, Some(""))
        .unwrap()
        .into_iter()
        .map(|e| e.hash)
        .collect();
    let dot: Vec<String> = svc
        .mem_log(50, Some("."))
        .unwrap()
        .into_iter()
        .map(|e| e.hash)
        .collect();

    assert!(all.len() >= 3, "expected init + 2 writes, got {all:?}");
    assert_eq!(empty, all);
    assert_eq!(dot, all);
}

#[test]
fn mem_log_rejects_traversal_reserved_and_symlinks_with_audit_path() {
    let (_tmp, svc) = setup(true, None);
    let outside = tempdir().unwrap();
    symlink(outside.path(), svc.mount.root.join("link")).unwrap();
    symlink(
        svc.mount.root.join(".gitignore"),
        svc.mount.root.join("intra_git"),
    )
    .unwrap();

    for outside_path in [
        "../../etc/passwd",
        "/etc/passwd",
        "link/file.md",
        "intra_git",
    ] {
        let err = svc.mem_log(10, Some(outside_path)).unwrap_err();
        assert!(
            matches!(err, MemoryError::PathOutsideMount(_)),
            "mem_log('{outside_path}') expected PathOutsideMount, got {err:?}"
        );
        assert!(has_audit_entry(&svc, "mem_log", outside_path, false));
    }

    for reserved in [
        ".gitignore",
        ".gitattributes",
        ".git/config",
        ".anolisa/audit.log",
    ] {
        let err = svc.mem_log(10, Some(reserved)).unwrap_err();
        assert!(
            matches!(err, MemoryError::TargetIsReserved(_)),
            "mem_log('{reserved}') expected TargetIsReserved, got {err:?}"
        );
        assert!(has_audit_entry(&svc, "mem_log", reserved, false));
    }
}

#[test]
fn mem_log_records_audit_path_on_success() {
    let (_tmp, svc) = setup(true, None);
    svc.write("notes/history.md", "v1", false).unwrap();

    let entries = svc.mem_log(10, Some("notes/history.md")).unwrap();
    assert!(!entries.is_empty());
    assert!(has_audit_entry(&svc, "mem_log", "notes/history.md", true));
}

// ---------- 20-21: SessionLogService::promote & mem_grep reserved filtering ----------

#[test]
fn session_service_promote_delegates_to_anchored_sandbox() {
    let (_tmp, svc) = setup(false, Some(32));
    let outside = tempdir().unwrap();
    let session = svc.session.as_ref().expect("session active");
    let scratch = session.scratch_root();

    std::fs::write(outside.path().join("host.txt"), "host secret").unwrap();
    symlink(outside.path(), scratch.join("ext")).unwrap();
    symlink(outside.path().join("missing"), scratch.join("dead")).unwrap();
    symlink(outside.path(), svc.mount.root.join("escape")).unwrap();

    for (src, dst) in [("ext/host.txt", "notes/a.md"), ("dead", "notes/b.md")] {
        let err = session.promote(src, dst, &svc.mount, 32).unwrap_err();
        assert!(
            matches!(err, MemoryError::PathOutsideMount(_)),
            "SessionLogService::promote({src} -> {dst}) expected PathOutsideMount, got {err:?}"
        );
    }

    std::fs::write(scratch.join("draft.md"), "ok payload").unwrap();
    let err = session
        .promote("draft.md", "escape/nested/out.md", &svc.mount, 32)
        .unwrap_err();
    assert!(
        matches!(err, MemoryError::PathOutsideMount(_)),
        "expected PathOutsideMount for symlinked store ancestor, got {err:?}"
    );
    assert!(!outside.path().join("nested").exists());

    std::fs::write(scratch.join("oversized.md"), "x".repeat(64)).unwrap();
    let err = session
        .promote("oversized.md", "notes/too_big.md", &svc.mount, 32)
        .unwrap_err();
    assert!(matches!(err, MemoryError::InvalidArgument(_)));

    std::fs::create_dir_all(scratch.join("sub")).unwrap();
    std::fs::write(scratch.join("sub/ok.md"), "anchored direct").unwrap();
    let written = session
        .promote("sub/ok.md", "session_direct/a/b/ok.md", &svc.mount, 32)
        .unwrap();
    assert_eq!(written, "anchored direct".len() as u64);
    assert_eq!(
        svc.read("session_direct/a/b/ok.md").unwrap(),
        "anchored direct"
    );
}

#[test]
fn grep_excludes_reserved_git_and_meta_entries_on_git_enabled_mount() {
    let (_tmp, svc) = setup(true, None);
    svc.write("notes/visible.md", "needle_marker visible note", false)
        .unwrap();
    svc.write(
        ".github/workflows/ci.yml",
        "needle_marker github workflow",
        false,
    )
    .unwrap();
    std::fs::write(
        svc.mount.root.join(".gitattributes"),
        "* text=auto # needle_marker\n",
    )
    .unwrap();
    std::fs::write(svc.mount.root.join(".gitmodules"), "# needle_marker\n").unwrap();
    assert!(
        svc.mount.root.join(".gitignore").exists(),
        "git-enabled mount creates .gitignore by default"
    );
    assert!(
        svc.mount.root.join(".git/config").exists(),
        "git-enabled mount initializes .git/config"
    );

    let hits = svc
        .grep(
            ".",
            GrepOptions {
                max: Some(400),
                ..Default::default()
            },
        )
        .unwrap();
    let paths: Vec<String> = hits.into_iter().map(|h| h.path).collect();

    assert!(
        paths.iter().any(|p| p == "notes/visible.md"),
        "expected notes/visible.md in grep hits, got {paths:?}"
    );
    assert!(
        paths.iter().any(|p| p == ".github/workflows/ci.yml"),
        "expected .github/workflows/ci.yml in grep hits, got {paths:?}"
    );
    for forbidden in [".gitignore", ".gitattributes", ".gitmodules"] {
        assert!(
            !paths.iter().any(|p| p == forbidden),
            "reserved entry '{forbidden}' leaked into mem_grep hits: {paths:?}"
        );
    }
    assert!(
        !paths
            .iter()
            .any(|p| p == ".git" || p.starts_with(".git/") || p.starts_with(".anolisa")),
        "reserved .git/.anolisa entry leaked into mem_grep hits: {paths:?}"
    );
}
