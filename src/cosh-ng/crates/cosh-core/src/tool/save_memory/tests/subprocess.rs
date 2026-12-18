use std::fs;
use std::path::{Path, PathBuf};
use std::process::{Child, Command, Stdio};
use std::thread;
use std::time::{Duration, Instant};

use nix::libc;
use wait_timeout::ChildExt;

use super::{context, SaveMemoryTool, Tool};

const FIXTURE_NAME: &str = "tool::save_memory::tests::subprocess::memory_subprocess_fixture";
const WORKSPACE_ENV: &str = "COSH_MEMORY_TEST_WORKSPACE";
const SCOPE_ENV: &str = "COSH_MEMORY_TEST_SCOPE";
const FACT_ENV: &str = "COSH_MEMORY_TEST_FACT";
const FAILURE_ENV: &str = "COSH_MEMORY_TEST_EXPECT_WRITE_ERROR";
const READY_ENV: &str = "COSH_MEMORY_TEST_READY";
const START_ENV: &str = "COSH_MEMORY_TEST_START";
const CHILD_TIMEOUT: Duration = Duration::from_secs(30);
const LIMITED_FILE_WRAPPER: &str = concat!(
    "import os, resource, signal, sys\n",
    "signal.signal(signal.SIGXFSZ, signal.SIG_IGN)\n",
    "resource.setrlimit(resource.RLIMIT_FSIZE, (1024, 1024))\n",
    "os.execv(sys.argv[1], sys.argv[1:])\n",
);

#[test]
fn failed_project_memory_save_preserves_context_and_can_retry() {
    assert_failed_save_preserves_context("project");
}

#[test]
fn failed_global_memory_save_preserves_context_and_can_retry() {
    assert_failed_save_preserves_context("global");
}

fn assert_failed_save_preserves_context(scope: &str) {
    let temporary = tempfile::tempdir().unwrap();
    let home = temporary.path().join("home");
    let workspace = temporary.path().join("workspace");
    fs::create_dir_all(&home).unwrap();
    fs::create_dir_all(&workspace).unwrap();
    let context_root = if scope == "global" { &home } else { &workspace };
    let path = context_root.join(".copilot-shell/CONTEXT.md");
    fs::create_dir_all(path.parent().unwrap()).unwrap();
    let original = format!(
        "# Project rules\n{}",
        "Preserve this existing user instruction.\n".repeat(100)
    );
    assert_eq!(original.len(), 4116);
    fs::write(&path, &original).unwrap();
    let fact = "Remember the successful retry";
    let mut limited = memory_command(&workspace, &home, scope, fact, true);
    limited.env(FAILURE_ENV, "1");

    MemoryProcess::spawn(&mut limited).wait_success();

    assert_eq!(fs::read(&path).unwrap(), original.as_bytes(), "{scope}");
    assert_no_temporary_replacement(&path);
    MemoryProcess::spawn(&mut memory_command(&workspace, &home, scope, fact, false)).wait_success();
    let saved = fs::read_to_string(&path).unwrap();
    assert_eq!(saved, format!("{original}\n## Saved Memories\n- {fact}\n"));
    assert_no_temporary_replacement(&path);
    if scope == "global" {
        assert!(!workspace.join(".copilot-shell/CONTEXT.md").exists());
    }
}

#[test]
fn full_context_remains_visible_to_the_next_session_in_both_scopes() {
    for scope in ["project", "global"] {
        let temporary = tempfile::tempdir().unwrap();
        let home = temporary.path().join("home");
        let workspace = temporary.path().join("workspace");
        fs::create_dir_all(&home).unwrap();
        fs::create_dir_all(&workspace).unwrap();
        let root = if scope == "global" { &home } else { &workspace };
        let path = root.join(".copilot-shell/CONTEXT.md");
        fs::create_dir_all(path.parent().unwrap()).unwrap();
        let fact = "Keep the shared rule";
        let suffix = format!("\n\n## Saved Memories\n- {fact}\n");
        let original = "x".repeat(65_536 - suffix.len());
        fs::write(&path, &original).unwrap();
        MemoryProcess::spawn(&mut memory_command(&workspace, &home, scope, fact, false))
            .wait_success();
        assert_eq!(
            fs::read_to_string(&path).unwrap(),
            format!("{original}{suffix}")
        );

        // The second process loads the saved context before invoking the tool.
        let mut next = memory_command(&workspace, &home, scope, fact, false);
        next.env("COSH_MEMORY_TEST_RELOAD", "1");
        MemoryProcess::spawn(&mut next).wait_success();
        assert_eq!(fs::metadata(&path).unwrap().len(), 65_536);
    }
}

#[test]
fn creates_first_global_memory_in_the_child_home() {
    let temporary = tempfile::tempdir().unwrap();
    let home = temporary.path().join("home");
    let workspace = temporary.path().join("workspace");
    fs::create_dir_all(&home).unwrap();
    fs::create_dir_all(&workspace).unwrap();
    let path = home.join(".copilot-shell/CONTEXT.md");
    assert!(!path.exists());

    MemoryProcess::spawn(&mut memory_command(
        &workspace,
        &home,
        "global",
        "Use the shared preference",
        false,
    ))
    .wait_success();

    assert_eq!(
        fs::read_to_string(path).unwrap(),
        "## Saved Memories\n- Use the shared preference\n"
    );
    assert!(!workspace.join(".copilot-shell/CONTEXT.md").exists());
}

#[test]
fn preserves_memories_saved_by_concurrent_processes() {
    let temporary = tempfile::tempdir().unwrap();
    // Both scopes address the same context when the workspace is the home directory.
    let home = temporary.path().join("home");
    let path = home.join(".copilot-shell/CONTEXT.md");
    fs::create_dir_all(path.parent().unwrap()).unwrap();
    let original = "# Existing project instructions\nKeep this text.\n";
    fs::write(&path, original).unwrap();
    let start = temporary.path().join("start");
    let mut processes = Vec::new();
    let mut ready = Vec::new();
    for index in 0..8 {
        let ready_path = temporary.path().join(format!("ready-{index}"));
        let mut command = memory_command(
            &home,
            &home,
            if index % 2 == 0 { "project" } else { "global" },
            &format!("cross-process fact {index}"),
            false,
        );
        command.env(READY_ENV, &ready_path).env(START_ENV, &start);
        processes.push(MemoryProcess::spawn(&mut command));
        ready.push(ready_path);
    }
    let deadline = Instant::now() + CHILD_TIMEOUT;
    while !ready.iter().all(|path| path.exists()) {
        for process in &mut processes {
            assert!(
                process
                    .child
                    .as_mut()
                    .unwrap()
                    .try_wait()
                    .unwrap()
                    .is_none(),
                "memory child exited before the concurrent-start barrier"
            );
        }
        assert!(
            Instant::now() < deadline,
            "memory children did not become ready"
        );
        thread::sleep(Duration::from_millis(10));
    }
    fs::write(&start, b"start").unwrap();
    for process in processes {
        process.wait_success();
    }

    let saved = fs::read_to_string(&path).unwrap();
    assert!(saved.starts_with(original));
    for index in 0..8 {
        let expected = format!("- cross-process fact {index}");
        assert_eq!(saved.lines().filter(|line| *line == expected).count(), 1);
    }
    assert_no_temporary_replacement(&path);
}

fn assert_no_temporary_replacement(path: &Path) {
    let temporary: Vec<_> = fs::read_dir(path.parent().unwrap())
        .unwrap()
        .map(|entry| entry.unwrap().file_name())
        .filter(|name| name.to_string_lossy().starts_with(".cosh-tmp-"))
        .collect();
    assert!(
        temporary.is_empty(),
        "temporary replacements remain: {temporary:?}"
    );
}

fn memory_command(
    workspace: &Path,
    home: &Path,
    scope: &str,
    fact: &str,
    limit_file_size: bool,
) -> Command {
    let executable = std::env::current_exe().unwrap();
    let mut command = if limit_file_size {
        // Python is a repository test prerequisite; exec keeps the resource
        // limit and signal disposition confined to the disposable test child.
        let mut wrapper = Command::new("python3");
        wrapper
            .args(["-I", "-B", "-c", LIMITED_FILE_WRAPPER])
            .arg(executable);
        wrapper
    } else {
        Command::new(executable)
    };
    command
        .args(["--exact", FIXTURE_NAME, "--ignored", "--nocapture"])
        .env(WORKSPACE_ENV, workspace)
        .env("HOME", home)
        .env(SCOPE_ENV, scope)
        .env(FACT_ENV, fact)
        .env_remove(FAILURE_ENV)
        .env_remove("COSH_MEMORY_TEST_RELOAD")
        .env_remove(READY_ENV)
        .env_remove(START_ENV)
        .current_dir(workspace)
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped());
    command
}

struct MemoryProcess {
    child: Option<Child>,
}

impl MemoryProcess {
    fn spawn(command: &mut Command) -> Self {
        Self {
            child: Some(command.spawn().expect("spawn isolated memory test")),
        }
    }

    fn wait_success(mut self) {
        if self
            .child
            .as_mut()
            .unwrap()
            .wait_timeout(CHILD_TIMEOUT)
            .expect("wait for memory test child")
            .is_none()
        {
            self.child.as_mut().unwrap().kill().unwrap();
            let output = self.child.take().unwrap().wait_with_output().unwrap();
            panic!("memory test child timed out: {output:?}");
        }
        let output = self.child.take().unwrap().wait_with_output().unwrap();
        assert!(
            output.status.success(),
            "memory test child failed: {output:?}"
        );
        let stdout = String::from_utf8_lossy(&output.stdout);
        assert!(
            stdout.contains("test result: ok. 1 passed; 0 failed; 0 ignored;"),
            "required memory fixture did not execute: {stdout}"
        );
    }
}

impl Drop for MemoryProcess {
    fn drop(&mut self) {
        if let Some(mut child) = self.child.take() {
            let _ = child.kill();
            let _ = child.wait();
        }
    }
}

#[test]
#[ignore = "executed and verified by the parent memory subprocess tests"]
fn memory_subprocess_fixture() {
    let workspace = PathBuf::from(std::env::var_os(WORKSPACE_ENV).expect("isolated workspace"));
    let scope = std::env::var(SCOPE_ENV).expect("memory scope");
    let fact = std::env::var(FACT_ENV).expect("memory fact");
    if let Some(start) = std::env::var_os(START_ENV) {
        fs::write(
            std::env::var_os(READY_ENV).expect("readiness path"),
            b"ready",
        )
        .unwrap();
        let deadline = Instant::now() + CHILD_TIMEOUT;
        while !Path::new(&start).exists() {
            assert!(Instant::now() < deadline, "memory start barrier timed out");
            thread::sleep(Duration::from_millis(10));
        }
    }
    if std::env::var_os("COSH_MEMORY_TEST_RELOAD").is_some() {
        let prompt =
            crate::context::ContextBuilder::build_system_prompt(&workspace, &[], &[], "auto", None);
        assert!(prompt.contains(&format!("## Saved Memories\n- {fact}")));
    }
    let runtime = tokio::runtime::Builder::new_current_thread()
        .enable_all()
        .build()
        .unwrap();
    let result = runtime.block_on(SaveMemoryTool.invoke(
        serde_json::json!({"scope": scope, "fact": fact}),
        &context(&workspace),
    ));
    if std::env::var_os(FAILURE_ENV).is_some() {
        let error = match result {
            Err(error) => error,
            Ok(result) if result.is_error => result.output,
            Ok(result) => panic!(
                "limited memory write unexpectedly succeeded: {}",
                result.output
            ),
        };
        let expected = std::io::Error::from_raw_os_error(libc::EFBIG).to_string();
        assert!(error.contains(&expected), "{error}");
    } else {
        let result = result.expect("save memory in isolated child");
        assert!(!result.is_error, "{}", result.output);
    }
}
