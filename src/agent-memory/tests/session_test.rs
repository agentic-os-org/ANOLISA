//! Phase 3: SessionLogService + mem_promote + mem_session_log integration tests.

use tempfile::tempdir;

use agent_memory::audit::AuditEntry;
use agent_memory::config::AppConfig;
use agent_memory::error::MemoryError;
use agent_memory::service::MemoryService;
use agent_memory::session::{EndAction, SessionId, SessionLogService};
use agent_memory::tools::session_context::memory_session_context;

fn setup_service() -> (tempfile::TempDir, tempfile::TempDir, MemoryService) {
    let store_tmp = tempdir().unwrap();
    let session_tmp = tempdir().unwrap();
    let mut cfg = AppConfig::default();
    cfg.global.user_id = "alice".into();
    cfg.memory.paths.base_dir = store_tmp.path().to_string_lossy().into();
    cfg.memory.session.base_dir = session_tmp.path().to_string_lossy().into();
    cfg.memory.mount.strategy = agent_memory::mount::MountStrategyKind::Userland;
    let svc = MemoryService::new(cfg).unwrap();
    (store_tmp, session_tmp, svc)
}

fn write_context_fact(
    svc: &MemoryService,
    category: &str,
    id: &str,
    title: &str,
    created_at: &str,
    confidence: f64,
) {
    let dir = svc.mount.root.join("facts").join(category);
    std::fs::create_dir_all(&dir).unwrap();
    std::fs::write(
        dir.join(format!("{id}.md")),
        format!(
            "---\ncategory: {category}\ntitle: {title}\nsession_id: {id}\n\
             created_at: {created_at}\nconfidence: {confidence}\n---\n\nPreview.\n"
        ),
    )
    .unwrap();
}

#[test]
fn session_context_counts_headings_in_the_byte_budget() {
    let (_store, _sessions, svc) = setup_service();
    let created = "2026-12-08T12:00:00Z";
    let heading = "# Recent Sessions\n\n## ";
    // The separator and trailing newline are not part of the displayed preview.
    let body = "x".repeat(512);
    let rest = format!("\n_session: exact | created: {created}_\n\n{body}\n\n");
    let title_bytes = 8192 - heading.len() - rest.len();
    let title = format!(
        "{}{}",
        "数".repeat(title_bytes / 3),
        "x".repeat(title_bytes % 3)
    );
    let dir = svc.mount.root.join("facts/summary");
    std::fs::create_dir_all(&dir).unwrap();
    std::fs::write(
        dir.join("exact.md"),
        format!(
            "---\ncategory: summary\ntitle: {title}\nsession_id: exact\n\
             created_at: {created}\n---\n\n{body}\n"
        ),
    )
    .unwrap();
    write_context_fact(&svc, "project", "extra", "Extra fact", created, 0.95);

    let context = memory_session_context(&svc, None).unwrap();
    assert_eq!(context.len(), 8192);
    assert_eq!(context, format!("{heading}{title}{rest}"));
}

#[test]
fn session_context_uses_limit_for_complete_summaries() {
    let (_store, _sessions, svc) = setup_service();
    for (id, title, time) in [
        ("newest", "oversized ".repeat(1000), "2026-12-08T12:00:00Z"),
        (
            "previous",
            "Previous usable session".into(),
            "2026-12-07T12:00:00Z",
        ),
        (
            "older",
            "Older usable session".into(),
            "2026-12-06T12:00:00Z",
        ),
    ] {
        write_context_fact(&svc, "summary", id, &title, time, 0.9);
    }

    let context = memory_session_context(&svc, Some(1)).unwrap();
    assert!(
        context.contains("## Previous usable session\n"),
        "{context:?}"
    );
    assert_eq!(
        context
            .lines()
            .filter(|line| line.starts_with("## "))
            .count(),
        1
    );
}

#[test]
fn session_context_ranks_imported_summaries_before_applying_the_limit() {
    use agent_memory::tools::memory_export::{ExportFilter, memory_export};
    use agent_memory::tools::memory_import::{ImportStrategy, memory_import};

    let (_store, _sessions, source) = setup_service();
    let oversized = "x".repeat(8192);
    for (id, title, time) in [
        ("large", oversized.as_str(), "2026-12-08T03:00:00Z"),
        ("older", "Older", "2026-12-08T10:30:00+08:00"),
        ("whole", "Whole", "2026-12-08T02:40:00Z"),
        ("offset", "Offset", "2026-12-07 21:35:00-0500"),
        ("b", "Second", "2026-12-08T02:40:00.250Z"),
        ("a", "Latest", "2026-12-08T02:40:00.250Z"),
        ("undated", "Unknown", "unknown"),
    ] {
        write_context_fact(&source, "summary", id, title, time, 0.9);
    }
    let archive = memory_export(&source, &ExportFilter::default()).unwrap();
    let (_store, _sessions, target) = setup_service();
    let result = memory_import(&target, &archive, ImportStrategy::Merge, false).unwrap();
    assert!(result.contains("0 errors"), "{result}");

    let one = memory_session_context(&target, Some(1)).unwrap();
    assert!(
        one.contains("_session: a | created: 2026-12-08T02:40:00.250Z_"),
        "{one}"
    );
    assert_eq!(one.matches("_session: ").count(), 1);

    let all = memory_session_context(&target, Some(6)).unwrap();
    let titles: Vec<_> = all
        .lines()
        .filter_map(|line| line.strip_prefix("## "))
        .collect();
    assert_eq!(
        titles,
        ["Latest", "Second", "Whole", "Offset", "Older", "Unknown"]
    );
}

#[test]
fn session_context_omits_groups_without_a_complete_entry() {
    let (_store, _sessions, svc) = setup_service();
    let created = "2026-12-08T12:00:00Z";
    let oversized = "oversized ".repeat(1000);
    write_context_fact(&svc, "summary", "large-summary", &oversized, created, 0.9);
    write_context_fact(&svc, "project", "large-fact", &oversized, created, 1.0);

    assert_eq!(
        memory_session_context(&svc, Some(1)).unwrap(),
        "(no historical context available yet)"
    );

    write_context_fact(&svc, "project", "fit", "Useful project fact", created, 0.95);
    write_context_fact(
        &svc,
        "project",
        "other",
        "Another project fact",
        created,
        0.85,
    );
    let context = memory_session_context(&svc, Some(1)).unwrap();
    assert!(context.starts_with("# Key Memories\n\n## [project] Useful project fact\n"));
    assert_eq!(
        context
            .lines()
            .filter(|line| line.starts_with("## "))
            .count(),
        1
    );
}

#[test]
fn session_context_breaks_confidence_ties_before_applying_the_limit() {
    let (_store, _sessions, svc) = setup_service();
    let newer = "2026-12-21T10:02:00Z";
    let older = "2026-12-21T18:00:00+08:00";
    write_context_fact(&svc, "project", "unknown", "Undated", "unknown", 0.9);
    // Swap the dates without changing the paths or relying on directory order.
    for (recent, previous) in [("a", "b"), ("b", "a")] {
        write_context_fact(&svc, "project", previous, "Earlier", older, 0.9);
        write_context_fact(&svc, "project", recent, "Latest", newer, 0.9);
        let context = memory_session_context(&svc, Some(1)).unwrap();
        assert!(context.contains("## [project] Latest\n"), "{context}");
        assert_eq!(context.matches("## [project]").count(), 1);
    }

    write_context_fact(&svc, "project", "top", "More confident", older, 0.95);
    let context = memory_session_context(&svc, Some(1)).unwrap();
    assert!(
        context.contains("## [project] More confident\n"),
        "{context}"
    );
}

#[test]
fn session_context_skips_oversized_tied_facts_and_orders_equal_dates_by_path() {
    let (_store, _sessions, svc) = setup_service();
    let created = "2026-12-21T10:02:00Z";
    let too_long = "x".repeat(8160);
    write_context_fact(&svc, "project", "a", &too_long, created, 0.9);
    write_context_fact(&svc, "project", "c", "Alpha", created, 0.9);
    write_context_fact(&svc, "project", "b", "Beta", created, 0.9);
    let context = memory_session_context(&svc, Some(1)).unwrap();
    assert_eq!(
        context,
        format!(
            "# Key Memories\n\n## [project] Beta\n\
             _confidence: 0.90 | created: {created}_\n\nPreview.\n\n"
        )
    );
}

#[test]
fn session_context_only_charges_displayed_metadata() {
    let (_store, _sessions, svc) = setup_service();
    let created = "2026-12-08T12:00:00Z";
    let long_id = "会".repeat(3000);
    for category in ["summary", "project"] {
        let dir = svc.mount.root.join("facts").join(category);
        std::fs::create_dir_all(&dir).unwrap();
        std::fs::write(
            dir.join("entry.md"),
            format!(
                "---\ncategory: {category}\ntitle: Visible fact\nsession_id: {long_id}\n\
                 created_at: {created}\nconfidence: 0.99\n---\n\nPreview.\n"
            ),
        )
        .unwrap();
    }
    let context = memory_session_context(&svc, Some(1)).unwrap();
    assert_eq!(
        context,
        format!(
            "# Key Memories\n\n## [project] Visible fact\n\
             _confidence: 0.99 | created: {created}_\n\nPreview.\n\n"
        )
    );
}

// ---------- SessionLogService unit-style ----------

#[test]
fn session_starts_with_meta_and_scratch() {
    let tmp = tempdir().unwrap();
    let svc = SessionLogService::start(
        tmp.path(),
        SessionId::from_string("ses_x").unwrap(),
        "alice",
        Some("test"),
        "user-alice",
        None,
    )
    .unwrap();

    assert!(svc.root().exists());
    assert!(svc.scratch_root().exists());
    assert!(svc.log_path().exists());
    assert!(svc.root().join("meta.toml").exists());

    let meta = std::fs::read_to_string(svc.root().join("meta.toml")).unwrap();
    assert!(meta.contains("ses_x"));
    assert!(meta.contains("alice"));
    assert!(meta.contains("user-alice"));
}

#[test]
fn append_and_read_log_roundtrips() {
    let tmp = tempdir().unwrap();
    let svc = SessionLogService::start(
        tmp.path(),
        SessionId::from_string("ses_log").unwrap(),
        "alice",
        None,
        "user-alice",
        None,
    )
    .unwrap();

    svc.append_log(AuditEntry::new("mem_write").path("a.md").bytes(10))
        .unwrap();
    svc.append_log(AuditEntry::new("mem_read").path("a.md").bytes(10))
        .unwrap();

    let log = svc.read_log().unwrap();
    let lines: Vec<&str> = log.lines().filter(|l| !l.is_empty()).collect();
    assert_eq!(lines.len(), 2);

    let v: serde_json::Value = serde_json::from_str(lines[0]).unwrap();
    assert_eq!(v["tool"], "mem_write");
    assert_eq!(v["path"], "a.md");
}

#[test]
fn end_discard_removes_dir() {
    let tmp = tempdir().unwrap();
    let svc = SessionLogService::start(
        tmp.path(),
        SessionId::from_string("ses_d").unwrap(),
        "alice",
        None,
        "user-alice",
        None,
    )
    .unwrap();
    // `end` consumes the service, which closes the descriptor the anchored
    // `root()` path is built on — assert on the operator-facing pathname.
    let root = svc.display_root().to_path_buf();
    assert!(root.exists());
    assert!(svc.root().exists());
    svc.end(EndAction::Discard).unwrap();
    assert!(!root.exists());
}

#[test]
fn meta_toml_escapes_special_chars() {
    // Regression for M4: pre-fix `start()` interpolated owner_user_id
    // via format!, so values containing `"` or `\n` produced invalid TOML
    // (parse failure on next startup) or injected keys.
    let tmp = tempdir().unwrap();
    let svc = SessionLogService::start(
        tmp.path(),
        SessionId::from_string("ses_meta_esc").unwrap(),
        "alice\"\nrogue_key = \"injected",
        Some("agent\\with\"quotes"),
        "user-alice",
        None,
    )
    .unwrap();
    let meta_text = std::fs::read_to_string(svc.root().join("meta.toml")).unwrap();
    let parsed: toml::Value =
        toml::from_str(&meta_text).expect("meta.toml must be valid TOML even with hostile input");
    let table = parsed.as_table().unwrap();
    assert_eq!(
        table.get("owner_user_id").and_then(|v| v.as_str()),
        Some("alice\"\nrogue_key = \"injected")
    );
    // Injected key must not be a top-level field.
    assert!(table.get("rogue_key").is_none());
}

#[test]
fn end_keep_preserves_dir() {
    let tmp = tempdir().unwrap();
    let svc = SessionLogService::start(
        tmp.path(),
        SessionId::from_string("ses_k").unwrap(),
        "alice",
        None,
        "user-alice",
        None,
    )
    .unwrap();
    let root = svc.display_root().to_path_buf();
    svc.end(EndAction::Keep).unwrap();
    assert!(root.exists());
    assert!(root.join("meta.toml").exists());
}

// ---------- mem_promote integration ----------

#[test]
fn promote_copies_scratch_to_store() {
    let (_store_tmp, _session_tmp, svc) = setup_service();
    let session = svc.session.as_ref().expect("session ready");

    // Simulate the model writing to scratch directly (P3 test fixture: write
    // through SessionLogService::scratch_root)
    let src = session.scratch_root().join("draft.md");
    std::fs::write(&src, "hello from session").unwrap();

    let n = svc.promote("draft.md", "notes/promoted.md").unwrap();
    assert_eq!(n, "hello from session".len() as u64);

    // File now visible in store
    let body = svc.read("notes/promoted.md").unwrap();
    assert_eq!(body, "hello from session");
}

#[test]
fn promote_rejects_outside_scratch() {
    let (_store_tmp, _session_tmp, svc) = setup_service();
    let err = svc.promote("../meta.toml", "notes/x.md").unwrap_err();
    assert!(matches!(err, MemoryError::PathOutsideMount(_)));
}

#[test]
fn promote_rejects_existing_store_file() {
    let (_store_tmp, _session_tmp, svc) = setup_service();
    let session = svc.session.as_ref().unwrap();

    let src = session.scratch_root().join("a.md");
    std::fs::write(&src, "x").unwrap();

    svc.write("dst.md", "existing", false).unwrap();
    let err = svc.promote("a.md", "dst.md").unwrap_err();
    assert!(matches!(err, MemoryError::AlreadyExists(_)));
}

#[test]
fn promote_missing_scratch_file_returns_not_found() {
    let (_store_tmp, _session_tmp, svc) = setup_service();
    let err = svc.promote("nope.md", "x.md").unwrap_err();
    assert!(matches!(err, MemoryError::NotFound(_)));
}

// ---------- mem_session_log integration ----------

#[test]
fn session_log_returns_jsonl_of_calls() {
    let (_store_tmp, _session_tmp, svc) = setup_service();

    svc.write("a.md", "hello", false).unwrap();
    svc.read("a.md").unwrap();

    let log = svc.session_log().unwrap();
    assert!(log.contains("\"tool\":\"mem_write\""));
    assert!(log.contains("\"tool\":\"mem_read\""));
    assert!(log.contains("\"path\":\"a.md\""));
}

#[test]
fn session_log_includes_promote_and_prior_session_log_call() {
    let (_store_tmp, _session_tmp, svc) = setup_service();
    let session = svc.session.as_ref().unwrap();
    std::fs::write(session.scratch_root().join("a.md"), "x").unwrap();
    svc.promote("a.md", "p.md").unwrap();

    // First call audits itself AFTER reading; the read() snapshot can't see its own audit.
    let _first = svc.session_log().unwrap();
    // Second call's snapshot DOES contain the first call's audit row.
    let log = svc.session_log().unwrap();
    assert!(
        log.contains("\"tool\":\"mem_promote\""),
        "missing promote: {log}"
    );
    assert!(
        log.contains("\"tool\":\"mem_session_log\""),
        "missing prior session_log: {log}"
    );
}

// ---------- session-dir fallback ----------
//
// This case runs in a child process, and that is not stylistic. The fallback
// chain is built from the *inherited* `XDG_RUNTIME_DIR` / `TMPDIR`, and
// `start_session` reads the inherited `MEMORY_SESSION_ID`, so exercising it
// in-process would probe — and chmod `0700` — the real per-user runtime dir,
// and, if the id it happened to inherit already had a session there, reopen
// that live session, write `scratch/draft.md` into it and let cleanup
// recursively delete the lot, unrelated scratch data included. The child
// gets a runtime dir, a tmp dir and a session id that are all this test's
// own, and the parent plants a decoy session next to it so the assertion
// covers what cleanup is allowed to reach.

const FALLBACK_CHILD_ENV: &str = "ANOLISA_TEST_SESSION_FALLBACK_CHILD";
const FALLBACK_CHILD_STORE: &str = "ANOLISA_TEST_STORE";
const FALLBACK_CHILD_BLOCKER: &str = "ANOLISA_TEST_BLOCKER";
const FALLBACK_CHILD_BASE: &str = "ANOLISA_TEST_FALLBACK_BASE";
const FALLBACK_SID: &str = "ses_fallback_child";
const DECOY_SID: &str = "ses_fallback_decoy";

#[test]
fn unusable_session_dir_falls_back_instead_of_losing_the_session() {
    if std::env::var_os(FALLBACK_CHILD_ENV).is_some() {
        fallback_child();
        return;
    }
    fallback_parent();
}

fn fallback_parent() {
    use std::os::unix::fs::PermissionsExt;

    // Every directory the child can reach is one we hand it.
    let runtime = tempdir().unwrap();
    let child_tmp = tempdir().unwrap();
    let store = tempdir().unwrap();
    let blocker = tempdir().unwrap();

    // Make the configured session base a regular file so `create_dir_all` can
    // never succeed — the same failure a non-root server gets from the
    // shipped default /run/anolisa/sessions, whose parent the RPM creates
    // 0700 root:root and which make install / containers do not create at
    // all (/run is drwxr-xr-x root root).
    let blocking_file = blocker.path().join("not-a-dir");
    std::fs::write(&blocking_file, b"").unwrap();

    // A live session already sitting in the fallback base. The child must
    // neither write into it nor let its cleanup reach it.
    let fallback_base = runtime.path().join("anolisa").join("sessions");
    let decoy_root = fallback_base.join(DECOY_SID);
    std::fs::create_dir_all(decoy_root.join("scratch")).unwrap();
    for d in [&fallback_base, &decoy_root] {
        std::fs::set_permissions(d, std::fs::Permissions::from_mode(0o700)).unwrap();
    }
    let decoy_file = decoy_root.join("scratch").join("keep.md");
    std::fs::write(&decoy_file, b"someone else's session").unwrap();

    let exe = std::env::current_exe().expect("path to this test binary");
    let out = std::process::Command::new(exe)
        .arg("--exact")
        .arg("unusable_session_dir_falls_back_instead_of_losing_the_session")
        .arg("--nocapture")
        .env(FALLBACK_CHILD_ENV, "1")
        .env("XDG_RUNTIME_DIR", runtime.path())
        .env("TMPDIR", child_tmp.path())
        .env("MEMORY_SESSION_ID", FALLBACK_SID)
        .env(FALLBACK_CHILD_STORE, store.path())
        .env(FALLBACK_CHILD_BLOCKER, &blocking_file)
        .env(FALLBACK_CHILD_BASE, &fallback_base)
        .output()
        .expect("spawn the isolated child");

    let stdout = String::from_utf8_lossy(&out.stdout);
    let stderr = String::from_utf8_lossy(&out.stderr);
    assert!(
        out.status.success(),
        "child exited with {:?}\n--- stdout ---\n{stdout}--- stderr ---\n{stderr}",
        out.status
    );
    assert!(
        stdout.contains("fallback child ok:"),
        "the child body did not run to completion\n--- stdout ---\n{stdout}--- stderr ---\n{stderr}"
    );

    // The child's cleanup was scoped to its own session id.
    assert!(
        !fallback_base.join(FALLBACK_SID).exists(),
        "the child's own session must be gone after Discard"
    );
    assert_eq!(
        std::fs::read(&decoy_file).unwrap(),
        b"someone else's session",
        "cleanup must not reach a live session sharing the fallback base"
    );

    // The fallback it landed on was the runtime dir we gave it, so the tmp
    // candidate was never needed — and, because both were test-owned, the
    // real per-user directories were never probed or chmod'ed at all.
    let leaked: Vec<String> = std::fs::read_dir(child_tmp.path())
        .unwrap()
        .filter_map(|e| e.ok())
        .map(|e| e.file_name().to_string_lossy().into_owned())
        .filter(|n| n.starts_with("anolisa-sessions-"))
        .collect();
    assert!(
        leaked.is_empty(),
        "the tmp fallback must not be reached once the runtime dir works: {leaked:?}"
    );
}

fn fallback_child() {
    use std::path::Path;

    let store = std::env::var(FALLBACK_CHILD_STORE).expect("store dir");
    let blocker = std::env::var(FALLBACK_CHILD_BLOCKER).expect("blocking file");
    let fallback_base = std::env::var(FALLBACK_CHILD_BASE).expect("fallback base");
    let sid = std::env::var("MEMORY_SESSION_ID").expect("session id");

    let mut cfg = AppConfig::default();
    cfg.global.user_id = "carol".into();
    cfg.memory.paths.base_dir = store;
    cfg.memory.session.base_dir = blocker;
    cfg.memory.mount.strategy = agent_memory::mount::MountStrategyKind::Userland;

    let svc = MemoryService::new(cfg).expect("service should still build");

    // Before the fallback existed this degraded to `session == None` behind
    // a single `warn!`, so every `mem_promote` / `mem_session_log` call
    // errored on a stock install.
    let session = svc
        .session
        .as_ref()
        .expect("session must be recovered from a fallback dir, not lost");

    assert_eq!(session.sid().as_str(), sid, "must honour the pinned id");

    let expected = Path::new(&fallback_base).canonicalize().unwrap().join(&sid);
    assert_eq!(
        session.root().canonicalize().unwrap(),
        expected,
        "the fallback must be the test-owned runtime dir"
    );
    assert_eq!(session.display_root().canonicalize().unwrap(), expected);

    // Both session-dependent tools work end to end through the fallback.
    std::fs::write(session.scratch_root().join("draft.md"), b"fallback scratch").unwrap();
    let n = svc.promote("draft.md", "notes/from-fallback.md").unwrap();
    assert!(n > 0);
    assert!(svc.mount.root.join("notes/from-fallback.md").exists());
    svc.session_log().unwrap();

    // Go through the real shutdown path so the parent can inspect exactly
    // what cleanup touched.
    let action = svc.config.memory.session.end_action;
    svc.try_end_session(action);

    // Proof for the parent that this body really ran to completion — a child
    // that silently matched no test would also exit 0.
    println!("fallback child ok: {}", expected.display());
}

// ---------- audit double-write ----------

#[test]
fn audit_log_is_mirrored_to_session() {
    let (_store_tmp, _session_tmp, svc) = setup_service();
    svc.write("a.md", "hello", false).unwrap();

    // Both store audit and session log should contain the write
    let store_audit = std::fs::read_to_string(svc.mount.audit_log_path()).unwrap();
    let session_log = svc.session_log().unwrap();
    assert!(store_audit.contains("\"tool\":\"mem_write\""));
    assert!(session_log.contains("\"tool\":\"mem_write\""));
}

// ---------- consolidation: episodic facts on disk ----------

/// The 8-call sequence from the PR #8305 review. `extract_promote_chain`
/// retains only calls 0, 1 and 7, but the episode it builds spans `0..=7`, so
/// the independent task at calls 3, 4, 5 sits inside that span without sharing
/// a single call with it.
fn promote_span_audit_entries() -> Vec<AuditEntry> {
    vec![
        AuditEntry::new("mem_read")
            .path("source/context.md")
            .bytes(120),
        AuditEntry::new("mem_write")
            .path("scratch/draft.md")
            .bytes(150),
        // mem_list is chain noise: it separates the two spans below.
        AuditEntry::new("mem_list").path("notes/").bytes(2),
        AuditEntry::new("mem_write")
            .path("notes/independent.md")
            .bytes(40),
        AuditEntry::new("mem_append")
            .path("notes/independent.md")
            .bytes(10),
        AuditEntry::new("mem_read").path("notes/other.md").bytes(80),
        AuditEntry::new("mem_list").path("notes/").bytes(2),
        AuditEntry::new("mem_promote")
            .path("scratch/draft.md -> saved/draft.md")
            .bytes(150),
    ]
}

/// Bodies of every `facts/episodic/*.md` the store holds after consolidation.
fn episodic_fact_bodies(svc: &MemoryService) -> Vec<String> {
    let dir = svc.mount.root.join("facts").join("episodic");
    let entries = std::fs::read_dir(&dir).unwrap_or_else(|e| panic!("{}: {e}", dir.display()));
    let mut bodies = Vec::new();
    for entry in entries {
        let path = entry.unwrap().path();
        if path.extension().is_some_and(|ext| ext == "md") {
            bodies.push(std::fs::read_to_string(&path).unwrap());
        }
    }
    bodies
}

#[test]
fn consolidate_keeps_a_disjoint_task_inside_a_promote_span() {
    let (_store_tmp, _session_tmp, svc) = setup_service();
    let session = svc.session.as_ref().expect("session ready");
    for entry in promote_span_audit_entries() {
        session.append_log(entry).unwrap();
    }

    let written = svc.consolidate();
    assert!(written > 0, "consolidation should have written facts");

    let bodies = episodic_fact_bodies(&svc);
    assert!(
        bodies
            .iter()
            .any(|b| b.contains("title: 情景: promote: scratch/draft.md")),
        "the promote episode must be on disk, got {} episodic facts: {bodies:?}",
        bodies.len()
    );
    assert!(
        bodies
            .iter()
            .any(|b| b.contains("title: 情景: task chain: 3 tools")),
        "the independent task (calls 3-5) shares no call with the promote episode, so it must be \
         on disk too; got {} episodic facts: {bodies:?}",
        bodies.len()
    );
}

#[test]
fn consolidate_keeps_a_recovery_episode_inside_a_promote_span() {
    let (_store_tmp, _session_tmp, svc) = setup_service();
    let session = svc.session.as_ref().expect("session ready");
    let mut entries = promote_span_audit_entries();
    // Replace the independent task with a failed write and its retry.
    entries[3] = AuditEntry::new("mem_write")
        .path("notes/independent.md")
        .error("already exists");
    entries[4] = AuditEntry::new("mem_write")
        .path("notes/independent.md")
        .bytes(40);
    for entry in entries {
        session.append_log(entry).unwrap();
    }

    let written = svc.consolidate();
    assert!(written > 0, "consolidation should have written facts");

    let bodies = episodic_fact_bodies(&svc);
    assert!(
        bodies
            .iter()
            .any(|b| b.contains("title: 情景: error recovery: mem_write")),
        "the recovery episode must be on disk -- the Lesson fact records the failure, not the \
         retry that resolved it; got {} episodic facts: {bodies:?}",
        bodies.len()
    );
    assert!(
        bodies
            .iter()
            .any(|b| b.contains("title: 情景: promote: scratch/draft.md")),
        "the promote episode must be on disk, got {} episodic facts: {bodies:?}",
        bodies.len()
    );
}
