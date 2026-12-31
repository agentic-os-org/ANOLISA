//! Integration tests for the 10 Tier A file tools.
//!
//! Each tool gets at least one happy-path case and one error-path case
//! (path-sandbox, missing file, etc.).

use tempfile::tempdir;
use tracing_subscriber::util::SubscriberInitExt;

use agent_memory::config::{AppConfig, Profile};
use agent_memory::error::MemoryError;
use agent_memory::service::MemoryService;
use agent_memory::tools::{GrepOptions, ListOptions};

fn setup() -> (tempfile::TempDir, MemoryService) {
    let tmp = tempdir().unwrap();
    let mut cfg = AppConfig::default();
    cfg.global.user_id = "tester".into();
    cfg.memory.profile = Profile::Advanced;
    cfg.memory.paths.base_dir = tmp.path().to_string_lossy().into();
    cfg.memory.mount.strategy = agent_memory::mount::MountStrategyKind::Userland;
    let svc = MemoryService::new(cfg).unwrap();
    (tmp, svc)
}

fn setup_with_read_cap(cap: u64) -> (tempfile::TempDir, MemoryService) {
    let tmp = tempdir().unwrap();
    let mut cfg = AppConfig::default();
    cfg.global.user_id = "tester".into();
    cfg.memory.profile = Profile::Advanced;
    cfg.memory.paths.base_dir = tmp.path().to_string_lossy().into();
    cfg.memory.mount.strategy = agent_memory::mount::MountStrategyKind::Userland;
    cfg.memory.max_read_bytes = cap;
    let svc = MemoryService::new(cfg).unwrap();
    (tmp, svc)
}

// ---------- mem_write / mem_read ----------

#[test]
fn write_then_read() {
    let (_t, svc) = setup();
    svc.write("notes/foo.md", "hello world", false).unwrap();
    let body = svc.read("notes/foo.md").unwrap();
    assert_eq!(body, "hello world");
}

#[test]
fn read_missing_file_returns_not_found() {
    let (_t, svc) = setup();
    let err = svc.read("nope.md").unwrap_err();
    assert!(matches!(err, MemoryError::NotFound(_)), "got: {err:?}");
}

#[test]
fn read_rejects_file_exceeding_cap() {
    let (tmp, svc) = setup_with_read_cap(10);
    svc.write("big.md", "this content is way more than ten bytes", false)
        .unwrap();
    let err = svc.read("big.md").unwrap_err();
    assert!(matches!(err, MemoryError::InvalidArgument(_)));
    assert!(
        err.to_string().contains("exceeds read limit"),
        "expected read limit error, got: {err}"
    );
    // File still exists on disk — cap only blocks the read, not the write.
    assert!(tmp.path().join("user-tester").join("big.md").exists());
}

#[test]
fn read_allows_file_within_cap() {
    let (_t, svc) = setup_with_read_cap(100);
    svc.write("small.md", "hello", false).unwrap();
    let body = svc.read("small.md").unwrap();
    assert_eq!(body, "hello");
}

#[test]
fn write_then_overwrite_requires_flag() {
    let (_t, svc) = setup();
    svc.write("a.md", "v1", false).unwrap();
    let err = svc.write("a.md", "v2", false).unwrap_err();
    assert!(matches!(err, MemoryError::AlreadyExists(_)));
    svc.write("a.md", "v2", true).unwrap();
    assert_eq!(svc.read("a.md").unwrap(), "v2");
}

// ---------- path sandbox ----------

#[test]
fn rejects_parent_dir_escape() {
    let (_t, svc) = setup();
    let err = svc.read("../../etc/passwd").unwrap_err();
    assert!(
        matches!(err, MemoryError::PathOutsideMount(_)),
        "got: {err:?}"
    );
}

#[test]
fn rejects_absolute_path() {
    let (_t, svc) = setup();
    let err = svc.write("/tmp/escape", "x", false).unwrap_err();
    assert!(matches!(err, MemoryError::PathOutsideMount(_)));
}

#[test]
fn rejects_reserved_segment_access() {
    let (_t, svc) = setup();
    let err = svc.write(".anolisa/audit.log", "x", true).unwrap_err();
    assert!(matches!(err, MemoryError::TargetIsReserved(_)));
    let err = svc.read(".anolisa/audit.log").unwrap_err();
    assert!(matches!(err, MemoryError::TargetIsReserved(_)));
    // .gitignore and .git are also reserved.
    let err = svc.write(".gitignore", "", true).unwrap_err();
    assert!(matches!(err, MemoryError::TargetIsReserved(_)));
    let err = svc.write(".git/config", "x", true).unwrap_err();
    assert!(matches!(err, MemoryError::TargetIsReserved(_)));
}

// ---------- mem_append ----------

#[test]
fn append_creates_and_appends() {
    let (_t, svc) = setup();
    svc.append("log.txt", "line1\n").unwrap();
    svc.append("log.txt", "line2\n").unwrap();
    assert_eq!(svc.read("log.txt").unwrap(), "line1\nline2\n");
}

// ---------- mem_edit ----------

#[test]
fn edit_replaces_unique_occurrence() {
    let (_t, svc) = setup();
    svc.write("doc.md", "title: foo\nbody: hello", false)
        .unwrap();
    svc.edit("doc.md", "hello", "world").unwrap();
    assert_eq!(svc.read("doc.md").unwrap(), "title: foo\nbody: world");
}

#[test]
fn edit_rejects_zero_or_multi_match() {
    let (_t, svc) = setup();
    svc.write("doc.md", "abc abc abc", false).unwrap();
    let err = svc.edit("doc.md", "abc", "x").unwrap_err();
    assert!(
        matches!(err, MemoryError::InvalidArgument(ref m) if m.contains("multiple occurrences"))
    );

    let err = svc.edit("doc.md", "missing", "x").unwrap_err();
    assert!(matches!(err, MemoryError::InvalidArgument(ref m) if m.contains("not found")));
}

// ---------- mem_mkdir / mem_remove ----------

#[test]
fn mkdir_idempotent() {
    let (_t, svc) = setup();
    svc.mkdir("a/b/c").unwrap();
    svc.mkdir("a/b/c").unwrap();
}

#[test]
fn mkdir_symlink_failure_is_audited() {
    let (_t, svc) = setup();
    let outside = tempdir().unwrap();
    std::os::unix::fs::symlink(outside.path(), svc.mount.root.join("link")).unwrap();

    let err = svc.mkdir("link/sub").unwrap_err();

    assert!(
        matches!(err, MemoryError::PathOutsideMount(_)),
        "expected path-outside error, got {err:?}"
    );
    let entries: Vec<serde_json::Value> = svc
        .session
        .as_ref()
        .unwrap()
        .read_log()
        .unwrap()
        .lines()
        .map(|line| serde_json::from_str(line).unwrap())
        .filter(|entry: &serde_json::Value| entry["tool"] == "mem_mkdir")
        .collect();
    assert_eq!(entries.len(), 1);
    assert_eq!(entries[0]["ok"], false);
    assert_eq!(entries[0]["path"], "link/sub");
}

#[test]
fn remove_file_then_dir() {
    let (_t, svc) = setup();
    svc.write("d/x.md", "x", false).unwrap();
    svc.remove("d/x.md", false).unwrap();
    let err = svc.read("d/x.md").unwrap_err();
    assert!(matches!(err, MemoryError::NotFound(_)));

    // dir is non-empty after recreating; recursive=false rejects
    svc.write("d/y.md", "y", false).unwrap();
    let err = svc.remove("d", false).unwrap_err();
    assert!(matches!(err, MemoryError::InvalidArgument(_)));
    svc.remove("d", true).unwrap();
}

// ---------- mem_list ----------

#[test]
fn list_root_includes_readme() {
    let (_t, svc) = setup();
    let entries = svc.list("", ListOptions::default()).unwrap();
    let names: Vec<&str> = entries.iter().map(|e| e.path.as_str()).collect();
    assert!(names.contains(&"README.md"), "got: {names:?}");
}

#[test]
fn list_recursive_with_glob() {
    let (_t, svc) = setup();
    svc.write("notes/a.md", "a", false).unwrap();
    svc.write("notes/b.md", "b", false).unwrap();
    svc.write("notes/c.txt", "c", false).unwrap();

    let opts = ListOptions {
        recursive: true,
        glob: Some("**/*.md".into()),
    };
    let entries = svc.list("", opts).unwrap();
    let mds: Vec<&str> = entries
        .iter()
        .filter(|e| e.path.ends_with(".md"))
        .map(|e| e.path.as_str())
        .collect();
    assert!(mds.contains(&"notes/a.md"));
    assert!(mds.contains(&"notes/b.md"));
    // c.txt should NOT pass the glob filter
    assert!(!entries.iter().any(|e| e.path == "notes/c.txt"));
}

#[test]
fn list_hides_meta_dir() {
    let (_t, svc) = setup();
    let entries = svc
        .list(
            "",
            ListOptions {
                recursive: true,
                glob: None,
            },
        )
        .unwrap();
    assert!(!entries.iter().any(|e| e.path.starts_with(".anolisa")));
}

#[test]
fn list_and_grep_hide_reserved_git_internals_but_keep_github() {
    let tmp = tempdir().unwrap();
    let mut cfg = AppConfig::default();
    cfg.global.user_id = "tester".into();
    cfg.memory.profile = Profile::Advanced;
    cfg.memory.paths.base_dir = tmp.path().to_string_lossy().into();
    cfg.memory.mount.strategy = agent_memory::mount::MountStrategyKind::Userland;
    cfg.memory.git.enabled = true;
    cfg.memory.git.auto_commit = true;
    let svc = MemoryService::new(cfg).unwrap();

    svc.write("notes/alpha.md", "ordinary note", false).unwrap();
    svc.write(".github/workflow.md", "github marker ref: ok", false)
        .unwrap();
    std::fs::write(svc.mount.root.join(".gitattributes"), "* text=auto\n").unwrap();
    assert!(svc.mount.root.join(".git/HEAD").is_file());
    assert!(svc.mount.root.join(".gitignore").is_file());

    let flat = svc.list("", ListOptions::default()).unwrap();
    assert!(
        !flat.iter().any(|e| {
            e.path.starts_with(".anolisa")
                || e.path == ".git"
                || e.path.starts_with(".git/")
                || e.path == ".gitignore"
                || e.path == ".gitattributes"
        }),
        "unexpected reserved entry in flat list: {flat:?}"
    );
    assert!(flat.iter().any(|e| e.path == ".github"));

    let recursive = svc
        .list(
            "",
            ListOptions {
                recursive: true,
                glob: None,
            },
        )
        .unwrap();
    assert!(
        !recursive.iter().any(|e| {
            e.path.starts_with(".anolisa")
                || e.path == ".git"
                || e.path.starts_with(".git/")
                || e.path == ".gitignore"
                || e.path == ".gitattributes"
        }),
        "unexpected reserved entry in recursive list: {recursive:?}"
    );
    assert!(recursive.iter().any(|e| e.path == ".github/workflow.md"));

    let ref_hits = svc.grep("ref:", GrepOptions::default()).unwrap();
    assert!(
        !ref_hits.iter().any(|h| h.path.starts_with(".git/")
            || h.path == ".gitignore"
            || h.path == ".gitattributes"),
        "grep leaked .git internals: {ref_hits:?}"
    );
    assert!(ref_hits.iter().any(|h| h.path == ".github/workflow.md"));

    let gitignore_hits = svc.grep("text=auto", GrepOptions::default()).unwrap();
    assert!(
        gitignore_hits.is_empty(),
        "grep leaked .gitattributes: {gitignore_hits:?}"
    );

    let dotgit_list = svc
        .list(
            ".git",
            ListOptions {
                recursive: true,
                glob: None,
            },
        )
        .unwrap_err();
    assert!(matches!(dotgit_list, MemoryError::TargetIsReserved(_)));

    let dotgit_grep = svc
        .grep(
            "ref:",
            GrepOptions {
                dir: ".git".into(),
                ..Default::default()
            },
        )
        .unwrap_err();
    assert!(matches!(dotgit_grep, MemoryError::TargetIsReserved(_)));
}

/// A `tracing_subscriber` writer that captures formatted output into a
/// shared buffer, so the truncation warning is assertable.
struct CaptureWriter(std::sync::Arc<std::sync::Mutex<Vec<u8>>>);

impl std::io::Write for CaptureWriter {
    fn write(&mut self, buf: &[u8]) -> std::io::Result<usize> {
        self.0.lock().unwrap().extend_from_slice(buf);
        Ok(buf.len())
    }
    fn flush(&mut self) -> std::io::Result<()> {
        Ok(())
    }
}

#[test]
fn list_caps_entries_at_max() {
    // Regression: a listing over the cap must return exactly the cap and
    // not silently look complete at an arbitrary count, must say so in the
    // log with the mount root rendered as '.', and an under-cap listing
    // must stay silent.
    let (_t, svc) = setup();
    let mount_root = _t.path().join("user-tester");
    let bulk = mount_root.join("bulk");
    std::fs::create_dir_all(&bulk).unwrap();
    for i in 0..(5000 + 10) {
        std::fs::File::create(bulk.join(format!("f{i:05}.md"))).unwrap();
    }

    // Thread-local subscriber: the warning fires on this thread during the
    // recursive listing, while concurrently running tests keep whatever
    // default was installed.
    let captured = std::sync::Arc::new(std::sync::Mutex::new(Vec::new()));
    let sink = captured.clone();
    let _guard = tracing_subscriber::fmt()
        .with_writer(move || CaptureWriter(sink.clone()))
        .with_ansi(false)
        .set_default();
    let entries = svc
        .list(
            "",
            ListOptions {
                recursive: true,
                glob: None,
            },
        )
        .unwrap();
    drop(_guard);
    assert_eq!(entries.len(), 5000, "listing must stop at the cap");
    let logged = String::from_utf8(std::mem::take(&mut *captured.lock().unwrap())).unwrap();
    assert!(
        logged.contains("listing truncated"),
        "the over-cap cut must be visible in the log: {logged}"
    );
    assert!(
        logged.contains("under '.'"),
        "the mount root must render as '.', not an empty path: {logged}"
    );

    // An under-cap listing must not warn.
    let quiet = std::sync::Arc::new(std::sync::Mutex::new(Vec::new()));
    let sink = quiet.clone();
    let _guard = tracing_subscriber::fmt()
        .with_writer(move || CaptureWriter(sink.clone()))
        .with_ansi(false)
        .set_default();
    let entries = svc
        .list(
            "",
            ListOptions {
                recursive: false,
                glob: None,
            },
        )
        .unwrap();
    drop(_guard);
    assert!(
        entries.len() < 5000,
        "the non-recursive top-level listing is far under the cap"
    );
    assert!(
        quiet.lock().unwrap().is_empty(),
        "an under-cap listing must not warn"
    );
}

#[test]
fn list_warns_only_when_matching_entries_exceed_cap() {
    for glob in [None, Some("**/*.md".to_string())] {
        let (tmp, svc) = setup();
        let bulk = tmp.path().join("user-tester/bulk");
        std::fs::create_dir_all(&bulk).unwrap();
        for i in 0..4999 {
            std::fs::File::create(bulk.join(format!("f{i:05}.md"))).unwrap();
        }
        if glob.is_some() {
            // Extra filesystem entries do not imply extra matching results.
            std::fs::File::create(bulk.join("ignored.txt")).unwrap();
        }

        for count in 4999..=5001 {
            if count > 4999 {
                std::fs::File::create(bulk.join(format!("f{:05}.md", count - 1))).unwrap();
            }
            for recursive in [false, true] {
                let captured = std::sync::Arc::new(std::sync::Mutex::new(Vec::new()));
                let sink = captured.clone();
                let guard = tracing_subscriber::fmt()
                    .with_writer(move || CaptureWriter(sink.clone()))
                    .with_ansi(false)
                    .set_default();
                let entries = svc
                    .list(
                        "bulk",
                        ListOptions {
                            recursive,
                            glob: glob.clone(),
                        },
                    )
                    .unwrap();
                drop(guard);

                assert_eq!(entries.len(), count.min(5000));
                assert!(entries.iter().all(|entry| entry.path.ends_with(".md")));
                let logged =
                    String::from_utf8(std::mem::take(&mut *captured.lock().unwrap())).unwrap();
                assert_eq!(
                    logged.contains("listing truncated"),
                    count > 5000,
                    "count={count}, recursive={recursive}, glob={glob:?}: {logged}"
                );
                if count > 5000 {
                    assert!(logged.contains("under 'bulk'"), "{logged}");
                }
            }
        }
    }
}

// ---------- mem_grep ----------

#[test]
fn grep_finds_matches_with_line_numbers() {
    let (_t, svc) = setup();
    svc.write(
        "notes/a.md",
        "first line\nsecond hello world\nthird line\n",
        false,
    )
    .unwrap();
    svc.write("notes/b.md", "no match here", false).unwrap();

    let opts = GrepOptions::default();
    let hits = svc.grep("hello", opts).unwrap();
    assert_eq!(hits.len(), 1);
    assert_eq!(hits[0].path, "notes/a.md");
    assert_eq!(hits[0].line, 2);
    assert!(hits[0].text.contains("hello"));
}

#[test]
fn grep_skips_invalid_utf8_lines_and_keeps_physical_line_numbers() {
    let (_t, svc) = setup();
    let notes = svc.mount.root.join("notes");
    std::fs::create_dir_all(&notes).unwrap();
    let cases = [
        (
            b"alpha first\n\xff\xfe alpha bad\nomega last\n".as_slice(),
            vec![(1, "alpha first"), (3, "omega last")],
        ),
        (
            b"\xff alpha bad\r\n\xfe omega bad\r\n\r\nalpha first\r\nomega last".as_slice(),
            vec![(4, "alpha first"), (5, "omega last")],
        ),
        (
            b"alpha first\n\xe4\xb8".as_slice(),
            vec![(1, "alpha first")],
        ),
        (b"\xff alpha bad\n\xfe omega bad".as_slice(), vec![]),
        (
            "alpha 中文\n\nomega 最后".as_bytes(),
            vec![(1, "alpha 中文"), (3, "omega 最后")],
        ),
    ];

    for (content, expected) in cases {
        std::fs::write(notes.join("mixed.md"), content).unwrap();
        let hits = svc
            .grep(
                "alpha|omega",
                GrepOptions {
                    dir: "notes".into(),
                    ..Default::default()
                },
            )
            .unwrap();
        for hit in &hits {
            assert_eq!(hit.path, "notes/mixed.md");
        }
        let actual: Vec<_> = hits
            .iter()
            .map(|hit| (hit.line, hit.text.as_str()))
            .collect();
        assert_eq!(actual, expected, "input: {content:?}");
    }
}

#[test]
fn grep_respects_case_insensitive() {
    let (_t, svc) = setup();
    svc.write("a.md", "Hello World", false).unwrap();

    let hits = svc.grep("hello", GrepOptions::default()).unwrap();
    assert_eq!(hits.len(), 0);

    let hits = svc
        .grep(
            "hello",
            GrepOptions {
                case_insensitive: true,
                ..Default::default()
            },
        )
        .unwrap();
    assert_eq!(hits.len(), 1);
}

#[test]
fn grep_respects_glob_filter() {
    let (_t, svc) = setup();
    svc.write("notes/a.md", "match", false).unwrap();
    svc.write("logs/a.txt", "match", false).unwrap();

    let hits = svc
        .grep(
            "match",
            GrepOptions {
                r#type: Some("notes/**".into()),
                ..Default::default()
            },
        )
        .unwrap();
    assert_eq!(hits.len(), 1);
    assert_eq!(hits[0].path, "notes/a.md");
}

// ---------- mem_diff ----------

#[test]
fn diff_shows_changes() {
    let (_t, svc) = setup();
    svc.write("a.md", "line1\nline2\n", false).unwrap();
    svc.write("b.md", "line1\nline2 changed\n", false).unwrap();
    let patch = svc.diff("a.md", "b.md").unwrap();
    assert!(patch.contains("--- a.md"));
    assert!(patch.contains("+++ b.md"));
    assert!(patch.contains("line2 changed"));
}

#[test]
fn diff_missing_file_errors() {
    let (_t, svc) = setup();
    svc.write("a.md", "x", false).unwrap();
    let err = svc.diff("a.md", "nope.md").unwrap_err();
    assert!(matches!(err, MemoryError::NotFound(_)));
}

// mem_promote happy / error paths are exercised in tests/session_test.rs
// (promote_copies_scratch_to_store, promote_missing_scratch_file_returns_not_found,
//  session_log_degrades_gracefully_when_session_dir_unavailable).

#[test]
fn diff_output_round_trips_as_a_unified_patch() {
    let (_tmp, svc) = setup();
    let original = "first\noriginal\nlast\n";
    let modified = "first\nmodified\nlast\n";
    svc.write("notes/original.md", original, false).unwrap();
    svc.write("notes/modified.md", modified, false).unwrap();
    let output = svc.diff("notes/original.md", "notes/modified.md").unwrap();
    let patch =
        diffy::Patch::from_str(&output).expect("mem_diff must return a valid unified patch");
    assert_eq!(patch.original(), Some("notes/original.md"));
    assert_eq!(patch.modified(), Some("notes/modified.md"));
    assert_eq!(diffy::apply(original, &patch).unwrap(), modified);
}

#[test]
fn diff_preserves_escaped_relative_filenames() {
    let (_tmp, svc) = setup();
    let original_path = "笔记/旧 \"名\"\t行\n.md";
    let modified_path = "笔记/新\\名\r.md";
    let original = "keep \\\n\t\r\nold\n";
    let modified = "keep \\\n\t\r\nnew\n";
    svc.write(original_path, original, false).unwrap();
    svc.write(modified_path, modified, false).unwrap();
    let output = svc.diff(original_path, modified_path).unwrap();
    let patch = diffy::Patch::from_str(&output).expect("escaped filenames must remain parseable");
    assert_eq!(patch.original(), Some(original_path));
    assert_eq!(patch.modified(), Some(modified_path));
    assert_eq!(diffy::apply(original, &patch).unwrap(), modified);
}

#[test]
fn diff_preserves_identical_and_unterminated_contents() {
    let (_tmp, svc) = setup();
    for (index, (original, modified)) in [
        ("same\n", "same\n"),
        ("before", "after"),
        ("", "first"),
        ("second", ""),
    ]
    .into_iter()
    .enumerate()
    {
        let original_path = format!("original-{index}.md");
        let modified_path = format!("modified-{index}.md");
        svc.write(&original_path, original, false).unwrap();
        svc.write(&modified_path, modified, false).unwrap();
        let output = svc.diff(&original_path, &modified_path).unwrap();
        let patch = diffy::Patch::from_str(&output)
            .unwrap_or_else(|error| panic!("case {index}: invalid patch: {error}"));
        let applied = diffy::apply(original, &patch)
            .unwrap_or_else(|error| panic!("case {index}: cannot apply patch: {error}"));
        assert_eq!(applied, modified, "case {index}");
        assert_eq!(
            patch.hunks().is_empty(),
            original == modified,
            "case {index}"
        );
    }
}

// ---------- audit log smoke ----------

#[test]
fn audit_log_records_operations() {
    let (_t, svc) = setup();
    svc.write("notes/a.md", "x", false).unwrap();
    svc.read("notes/a.md").unwrap();
    let _ = svc.read("missing.md");

    let log = std::fs::read_to_string(svc.mount.audit_log_path()).unwrap();
    let lines: Vec<&str> = log.lines().filter(|l| !l.is_empty()).collect();
    assert!(
        lines.len() >= 3,
        "expected ≥3 audit lines, got {}",
        lines.len()
    );

    // Each line must be valid JSON with required fields
    for l in &lines {
        let v: serde_json::Value = serde_json::from_str(l).expect("not JSON");
        assert!(v["ts"].is_string());
        assert!(v["tool"].is_string());
        assert!(v["ok"].is_boolean());
    }
}

// ---------- chinese filename support ----------

#[test]
fn supports_chinese_paths() {
    let (_t, svc) = setup();
    svc.write("笔记/想法.md", "你好世界", false).unwrap();
    let body = svc.read("笔记/想法.md").unwrap();
    assert_eq!(body, "你好世界");

    let hits = svc.grep("你好", GrepOptions::default()).unwrap();
    assert_eq!(hits.len(), 1);
    assert_eq!(hits[0].path, "笔记/想法.md");
}

// ---------- symlink TOCTOU sandboxing (B2 regression) ----------

#[cfg(target_os = "linux")]
mod symlink_attacks {
    use super::*;
    use std::os::unix::fs::symlink;

    /// Plant a symlink under the mount root and verify each tool refuses
    /// to traverse it. The targets in `outside` represent the attacker's
    /// goal (read secrets, write to /etc, remove user dirs). Pre-fix all
    /// of these would have succeeded; post-fix every one returns
    /// PathOutsideMount via the openat2 BENEATH/NO_SYMLINKS guard.
    fn link_into_mount(svc: &MemoryService, link_rel: &str, target_abs: &std::path::Path) {
        let link = svc.mount.root.join(link_rel);
        if let Some(parent) = link.parent() {
            std::fs::create_dir_all(parent).unwrap();
        }
        symlink(target_abs, link).unwrap();
    }

    #[test]
    fn read_refuses_symlink_to_outside_file() {
        let (_t, svc) = setup();
        let outside = tempdir().unwrap();
        let secret = outside.path().join("secret.txt");
        std::fs::write(&secret, "TOP_SECRET").unwrap();
        link_into_mount(&svc, "notes/leak", &secret);

        let err = svc.read("notes/leak").unwrap_err();
        assert!(
            matches!(err, MemoryError::PathOutsideMount(_)),
            "got {err:?}"
        );
    }

    #[test]
    fn write_refuses_symlink_target() {
        let (_t, svc) = setup();
        let outside = tempdir().unwrap();
        let victim = outside.path().join("victim.txt");
        std::fs::write(&victim, "original").unwrap();
        link_into_mount(&svc, "notes/clobber", &victim);

        let err = svc.write("notes/clobber", "PWNED", true).unwrap_err();
        assert!(matches!(err, MemoryError::PathOutsideMount(_)));
        assert_eq!(std::fs::read_to_string(&victim).unwrap(), "original");
    }

    #[test]
    fn write_refuses_symlink_parent_dir() {
        let (_t, svc) = setup();
        let outside = tempdir().unwrap();
        std::fs::create_dir(outside.path().join("victimdir")).unwrap();
        link_into_mount(&svc, "notes", outside.path().join("victimdir").as_path());

        let err = svc.write("notes/escape.md", "evil", false).unwrap_err();
        assert!(matches!(err, MemoryError::PathOutsideMount(_)));
        assert!(!outside.path().join("victimdir/escape.md").exists());
    }

    #[test]
    fn remove_refuses_symlink_target() {
        let (_t, svc) = setup();
        let outside = tempdir().unwrap();
        let victim = outside.path().join("important.txt");
        std::fs::write(&victim, "do-not-delete").unwrap();
        link_into_mount(&svc, "trap", &victim);

        let err = svc.remove("trap", false).unwrap_err();
        assert!(matches!(err, MemoryError::PathOutsideMount(_)));
        assert!(victim.exists(), "victim file should still exist");
    }

    #[test]
    fn remove_refuses_symlink_to_outside_dir() {
        let (_t, svc) = setup();
        let outside = tempdir().unwrap();
        let victim_dir = outside.path().join("victim");
        std::fs::create_dir(&victim_dir).unwrap();
        std::fs::write(victim_dir.join("important.md"), "x").unwrap();
        link_into_mount(&svc, "trap_dir", &victim_dir);

        let err = svc.remove("trap_dir", true).unwrap_err();
        assert!(matches!(err, MemoryError::PathOutsideMount(_)));
        assert!(victim_dir.join("important.md").exists());
    }

    #[test]
    fn mkdir_refuses_inside_symlinked_dir() {
        let (_t, svc) = setup();
        let outside = tempdir().unwrap();
        std::fs::create_dir(outside.path().join("escape")).unwrap();
        link_into_mount(&svc, "out", outside.path().join("escape").as_path());

        let err = svc.mkdir("out/inside").unwrap_err();
        assert!(matches!(err, MemoryError::PathOutsideMount(_)));
        assert!(!outside.path().join("escape/inside").exists());
    }
}

fn setup_edit_overlap() -> (tempfile::TempDir, MemoryService) {
    let tmp = tempfile::tempdir().unwrap();
    let mut cfg = AppConfig::default();
    cfg.memory.paths.base_dir = tmp.path().join("data").to_string_lossy().into_owned();
    cfg.memory.session.base_dir = tmp.path().join("sessions").to_string_lossy().into_owned();
    cfg.memory.mount.strategy = agent_memory::mount::MountStrategyKind::Userland;
    cfg.memory.index.enabled = false;
    cfg.memory.git.enabled = false;
    (tmp, MemoryService::new(cfg).unwrap())
}

#[test]
fn overlapping_edits_require_more_context_and_preserve_the_file() {
    let (_tmp, svc) = setup_edit_overlap();
    for (body, old) in [
        ("ababa", "aba"),
        ("哈哈哈", "哈哈"),
        ("   code", "  "),
        ("aaa", "aa"),
        ("prefix ababa", "aba"),
        ("前缀哈哈哈", "哈哈"),
        ("前缀ababa", "aba"),
    ] {
        svc.write("note.md", body, true).unwrap();
        let result = svc.edit("note.md", old, "replacement");
        assert!(
            matches!(result, Err(MemoryError::InvalidArgument(ref message))
            if message.contains("multiple occurrences")),
            "expected ambiguity for {body:?} / {old:?}, got {result:?}"
        );
        assert_eq!(svc.read("note.md").unwrap(), body);
    }
}

#[test]
fn unique_context_and_disjoint_repetition_keep_their_behavior() {
    let (_tmp, svc) = setup_edit_overlap();
    svc.write("note.md", "哈哈哈", false).unwrap();
    svc.edit("note.md", "哈哈哈", "done").unwrap();
    assert_eq!(svc.read("note.md").unwrap(), "done");
    svc.write("note.md", "aba aba", true).unwrap();
    assert!(svc.edit("note.md", "aba", "changed").is_err());
    assert_eq!(svc.read("note.md").unwrap(), "aba aba");
    assert!(svc.edit("note.md", "missing", "").is_err());
}

#[test]
fn unique_edits_after_multibyte_prefix_and_at_eof() {
    let (_tmp, svc) = setup_edit_overlap();
    for (body, old, expected) in [
        ("prefix aba", "aba", "prefix done"),
        ("前缀哈哈", "哈哈", "前缀done"),
        ("前缀aba", "aba", "前缀done"),
        ("前缀aba tail", "aba", "前缀done tail"),
    ] {
        svc.write("note.md", body, true).unwrap();
        svc.edit("note.md", old, "done").unwrap();
        assert_eq!(svc.read("note.md").unwrap(), expected);
    }
}
