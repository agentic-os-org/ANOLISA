//! Linux process-tree regression for raw CLI timeout cleanup.

use std::fs;
use std::path::Path;
use std::process::{Child, Command};
use std::thread;
use std::time::{Duration, Instant};

use nix::libc;
use wait_timeout::ChildExt;

use crate::support::raw_cli::{descendant_pids, RawCliProcesses};

fn wait_for_pid_file(path: &Path) -> i32 {
    let deadline = Instant::now() + Duration::from_secs(5);
    loop {
        if let Ok(value) = fs::read_to_string(path) {
            if let Ok(pid) = value.trim().parse::<i32>() {
                return pid;
            }
        }
        assert!(Instant::now() < deadline, "timed out waiting for {path:?}");
        thread::sleep(Duration::from_millis(10));
    }
}

fn pid_is_alive(pid: i32) -> bool {
    if let Ok(output) = Command::new("ps")
        .args(["-p", &pid.to_string(), "-o", "stat="])
        .output()
    {
        let state = String::from_utf8_lossy(&output.stdout);
        if state.trim().starts_with('Z') {
            return false;
        }
    }
    let result = unsafe { libc::kill(pid, 0) };
    result == 0 || std::io::Error::last_os_error().raw_os_error() != Some(libc::ESRCH)
}

fn stop_child(child: &mut Child) {
    let _ = child.kill();
    let _ = child.wait();
}

#[test]
fn timeout_cleanup_terminates_only_the_intended_descendant_session() {
    let root = tempfile::Builder::new()
        .prefix("cosh-raw-timeout-cleanup-")
        .tempdir()
        .unwrap();
    let pid_file = root.path().join("child.pid");
    let child_script = root.path().join("child.sh");
    fs::write(
        &child_script,
        "trap '' TERM\necho $$ > \"$1\"\nexec sleep 30\n",
    )
    .unwrap();
    let mut parent = Command::new("sh")
        .args(["-c", "setsid sh \"$2\" \"$1\" & wait", "sh"])
        .arg(&pid_file)
        .arg(&child_script)
        .spawn()
        .unwrap();
    let child_pid = wait_for_pid_file(&pid_file);
    assert!(
        descendant_pids(parent.id()).contains(&child_pid),
        "cleanup did not discover the detached session descendant"
    );
    let mut control = Command::new("sleep").arg("30").spawn().unwrap();
    let processes = RawCliProcesses::capture(parent.id());

    processes.terminate(libc::SIGTERM);
    assert!(
        parent
            .wait_timeout(Duration::from_secs(5))
            .unwrap()
            .is_some(),
        "parent process survived SIGTERM"
    );
    assert!(
        pid_is_alive(child_pid),
        "detached descendant did not ignore SIGTERM as configured"
    );

    // The parent is already reaped, so a fresh PPID snapshot cannot find
    // the reparented child. The retained descendant set must still kill it.
    processes.terminate(libc::SIGKILL);
    let deadline = Instant::now() + Duration::from_secs(5);
    while pid_is_alive(child_pid) && Instant::now() < deadline {
        thread::sleep(Duration::from_millis(10));
    }
    assert!(
        !pid_is_alive(child_pid),
        "descendant session {child_pid} survived"
    );
    assert!(
        control.try_wait().unwrap().is_none(),
        "unrelated control process was terminated"
    );
    stop_child(&mut control);
}
