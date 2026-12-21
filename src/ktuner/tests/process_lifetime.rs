use ktuner_engine::gather_system_info;
use std::fs;
use std::io::{BufRead, BufReader};
use std::process::{Command, Stdio};
use std::time::{Duration, Instant};

#[test]
fn a_process_disappears_from_the_workload_before_its_parent_reaps_it() {
    // Use a unique comm so the test is independent of other services on the host.
    let name = format!("ktproc{}", std::process::id());
    let mut child = Command::new("/bin/sh")
        .args([
            "-c",
            r#"printf %s "$0" > /proc/self/comm || exit 1
               echo ready
               read -r line || exit 0"#,
            &name,
        ])
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .spawn()
        .unwrap();
    let status = format!("/proc/{}/status", child.id());
    let mut ready = String::new();
    BufReader::new(child.stdout.take().unwrap())
        .read_line(&mut ready)
        .unwrap();
    let live = gather_system_info();

    // Closing stdin lets the process exit. try_wait would reap it.
    drop(child.stdin.take());
    let deadline = Instant::now() + Duration::from_secs(3);
    let exited = loop {
        if fs::read_to_string(&status)
            .is_ok_and(|s| s.lines().any(|line| line.starts_with("State:\tZ")))
        {
            break true;
        }
        if Instant::now() >= deadline {
            break false;
        }
        std::thread::sleep(Duration::from_millis(2));
    };
    let pending = gather_system_info();
    let exit = child.wait().unwrap();

    assert_eq!(ready, "ready\n");
    assert!(exited && exit.success());
    assert!(live.unwrap().has_process_exact(&name));
    assert!(!pending.unwrap().has_process_exact(&name));
}
