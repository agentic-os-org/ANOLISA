use std::os::unix::fs::PermissionsExt;
use std::path::Path;
use std::time::Duration;

use tokio::sync::Mutex;
use ws_ckpt_daemon::backends::btrfs_common::{diff_against_live, diff_between_snapshots};

static ENV_LOCK: Mutex<()> = Mutex::const_new(());

fn read_pid(path: &Path) -> Option<u32> {
    std::fs::read_to_string(path).ok()?.trim().parse().ok()
}

fn process_state(pid: u32) -> Option<String> {
    let stat = std::fs::read_to_string(format!("/proc/{pid}/stat")).ok()?;
    let tail = stat.rsplit_once(')')?.1.trim_start();
    tail.split_whitespace().next().map(str::to_string)
}

#[tokio::test(flavor = "multi_thread")]
async fn uncancelled_pipeline_completes_and_preserves_sender_failure() {
    let _env_guard = ENV_LOCK.lock().await;
    let shim_dir = tempfile::tempdir().unwrap();
    let shim = shim_dir.path().join("btrfs");
    std::fs::write(
        &shim,
        "#!/bin/sh\n\
         if [ \"$1\" = send ]; then exit 0; fi\n\
         if [ \"$1\" = receive ]; then cat >/dev/null; exit 0; fi\n\
         exit 42\n",
    )
    .unwrap();
    std::fs::set_permissions(&shim, std::fs::Permissions::from_mode(0o755)).unwrap();
    let old_path = std::env::var_os("PATH").unwrap_or_default();
    let mut paths = vec![shim_dir.path().to_path_buf()];
    paths.extend(std::env::split_paths(&old_path));
    std::env::set_var("PATH", std::env::join_paths(paths).unwrap());

    let result = diff_between_snapshots(Path::new("from"), Path::new("to")).await;
    std::env::set_var("PATH", old_path);
    assert!(result.unwrap().is_empty());

    drop(_env_guard);
    let _env_guard = ENV_LOCK.lock().await;
    let old_path = std::env::var_os("PATH").unwrap_or_default();
    let mut paths = vec![shim_dir.path().to_path_buf()];
    paths.extend(std::env::split_paths(&old_path));
    std::env::set_var("PATH", std::env::join_paths(paths).unwrap());
    std::fs::write(
        &shim,
        "#!/bin/sh\n\
         if [ \"$1\" = send ]; then echo broken >&2; exit 7; fi\n\
         if [ \"$1\" = receive ]; then cat >/dev/null; exit 0; fi\n\
         exit 42\n",
    )
    .unwrap();
    let result = diff_between_snapshots(Path::new("from"), Path::new("to")).await;
    std::env::set_var("PATH", old_path);
    let error = result.expect_err("sender failure must be preserved");
    assert!(error.to_string().contains("btrfs send failed"), "{error:#}");
}

#[tokio::test(flavor = "multi_thread")]
async fn cancelled_diff_reaps_both_children() {
    let _env_guard = ENV_LOCK.lock().await;
    let shim_dir = tempfile::tempdir().unwrap();
    let pid_dir = tempfile::tempdir().unwrap();
    let shim = shim_dir.path().join("btrfs");
    std::fs::write(
        &shim,
        "#!/bin/sh\n\
         if [ \"$1\" = send ]; then echo $$ > \"$CKPT_PROBE_PID_DIR/send.pid\"; exec /bin/sleep 30; fi\n\
         if [ \"$1\" = receive ]; then echo $$ > \"$CKPT_PROBE_PID_DIR/receive.pid\"; exec /bin/cat >/dev/null; fi\n\
         exit 42\n",
    )
    .unwrap();
    std::fs::set_permissions(&shim, std::fs::Permissions::from_mode(0o755)).unwrap();

    let old_path = std::env::var_os("PATH").unwrap_or_default();
    let mut paths = vec![shim_dir.path().to_path_buf()];
    paths.extend(std::env::split_paths(&old_path));
    std::env::set_var("PATH", std::env::join_paths(paths).unwrap());
    std::env::set_var("CKPT_PROBE_PID_DIR", pid_dir.path());

    let send_pid_path = pid_dir.path().join("send.pid");
    let recv_pid_path = pid_dir.path().join("receive.pid");
    let task =
        tokio::spawn(async { diff_between_snapshots(Path::new("from"), Path::new("to")).await });

    for _ in 0..300 {
        if send_pid_path.exists() && recv_pid_path.exists() {
            break;
        }
        tokio::time::sleep(Duration::from_millis(10)).await;
    }
    let send_pid = read_pid(&send_pid_path).expect("sender pid");
    let recv_pid = read_pid(&recv_pid_path).expect("receiver pid");

    task.abort();
    let _ = task.await;

    let mut send_state = process_state(send_pid);
    let mut recv_state = process_state(recv_pid);
    for _ in 0..200 {
        if send_state.is_none() && recv_state.is_none() {
            break;
        }
        tokio::time::sleep(Duration::from_millis(10)).await;
        send_state = process_state(send_pid);
        recv_state = process_state(recv_pid);
    }

    let _ = std::process::Command::new("/bin/kill")
        .arg("-9")
        .arg(send_pid.to_string())
        .status();
    let _ = std::process::Command::new("/bin/kill")
        .arg("-9")
        .arg(recv_pid.to_string())
        .status();
    std::env::set_var("PATH", old_path);
    std::env::remove_var("CKPT_PROBE_PID_DIR");

    assert!(
        send_state.is_none() && recv_state.is_none(),
        "cancelled diff left children alive: send={send_state:?} recv={recv_state:?}"
    );
}

#[tokio::test(flavor = "multi_thread")]
async fn cancelled_live_diff_cleans_temporary_snapshot() {
    let _env_guard = ENV_LOCK.lock().await;
    let root = tempfile::tempdir().unwrap();
    let shim_dir = tempfile::tempdir().unwrap();
    let pid_dir = tempfile::tempdir().unwrap();
    let live = root.path().join("live");
    std::fs::create_dir(&live).unwrap();
    let tmp_dir = root.path().join(".diff-tmp");
    let shim = shim_dir.path().join("btrfs");
    std::fs::write(
        &shim,
        "#!/bin/sh\n\
         if [ \"$1\" = filesystem ] && [ \"$2\" = usage ]; then\n\
           printf 'Device size: 1073741824\\nUsed: 1024\\nMetadata, Size: 1073741824, Used: 1024\\n'; exit 0; fi\n\
         if [ \"$1\" = subvolume ] && [ \"$2\" = snapshot ]; then\n\
           for last; do :; done; mkdir -p \"$last\"; exit 0; fi\n\
         if [ \"$1\" = subvolume ] && [ \"$2\" = delete ]; then\n\
           for last; do :; done; rm -rf \"$last\"; exit 0; fi\n\
         if [ \"$1\" = send ]; then echo $$ > \"$CKPT_PROBE_PID_DIR/send.pid\"; exec /bin/sleep 30; fi\n\
         if [ \"$1\" = receive ]; then echo $$ > \"$CKPT_PROBE_PID_DIR/receive.pid\"; exec /bin/cat >/dev/null; fi\n\
         exit 42\n",
    )
    .unwrap();
    std::fs::set_permissions(&shim, std::fs::Permissions::from_mode(0o755)).unwrap();

    let old_path = std::env::var_os("PATH").unwrap_or_default();
    let mut paths = vec![shim_dir.path().to_path_buf()];
    paths.extend(std::env::split_paths(&old_path));
    std::env::set_var("PATH", std::env::join_paths(paths).unwrap());
    std::env::set_var("CKPT_PROBE_PID_DIR", pid_dir.path());

    let send_pid_path = pid_dir.path().join("send.pid");
    let recv_pid_path = pid_dir.path().join("receive.pid");
    let task_live = live.clone();
    let task_tmp_dir = tmp_dir.clone();
    let task_root = root.path().to_path_buf();
    let task = tokio::spawn(async move {
        diff_against_live(Path::new("from"), &task_live, &task_tmp_dir, &task_root).await
    });

    for _ in 0..300 {
        if send_pid_path.exists()
            && recv_pid_path.exists()
            && root.path().join(".diff-tmp").exists()
        {
            break;
        }
        if task.is_finished() {
            let result = task.await.unwrap();
            panic!("live diff ended before children started: {result:?}");
        }
        tokio::time::sleep(Duration::from_millis(10)).await;
    }
    let send_pid = read_pid(&send_pid_path).expect("sender pid");
    let recv_pid = read_pid(&recv_pid_path).expect("receiver pid");
    assert!(
        root.path().join(".diff-tmp").exists(),
        "temp snapshot was not created"
    );

    task.abort();
    let _ = task.await;

    let mut send_state = process_state(send_pid);
    let mut recv_state = process_state(recv_pid);
    for _ in 0..200 {
        if send_state.is_none() && recv_state.is_none() && !root.path().join(".diff-tmp").exists() {
            break;
        }
        tokio::time::sleep(Duration::from_millis(10)).await;
        send_state = process_state(send_pid);
        recv_state = process_state(recv_pid);
    }

    let _ = std::process::Command::new("/bin/kill")
        .arg("-9")
        .arg(send_pid.to_string())
        .status();
    let _ = std::process::Command::new("/bin/kill")
        .arg("-9")
        .arg(recv_pid.to_string())
        .status();
    std::env::set_var("PATH", old_path);
    std::env::remove_var("CKPT_PROBE_PID_DIR");

    assert!(
        send_state.is_none() && recv_state.is_none(),
        "cancelled live diff left children alive: send={send_state:?} recv={recv_state:?}"
    );
    assert!(
        !root.path().join(".diff-tmp").exists(),
        "cancelled live diff left its temporary snapshot directory behind"
    );
}

#[tokio::test(flavor = "multi_thread")]
async fn cancelled_live_diff_setup_serializes_an_immediate_retry() {
    let _env_guard = ENV_LOCK.lock().await;
    let root = tempfile::tempdir().unwrap();
    let shim_dir = tempfile::tempdir().unwrap();
    let live = root.path().join("live");
    std::fs::create_dir(&live).unwrap();
    let tmp_dir = root.path().join(".diff-tmp");
    let events = root.path().join("events");
    let release = root.path().join("release");
    let shim = shim_dir.path().join("btrfs");
    std::fs::write(
        &shim,
        "#!/bin/sh\n\
         if [ \"$1\" = filesystem ] && [ \"$2\" = usage ]; then\n\
           printf 'Device size: 1073741824\\nUsed: 1024\\nMetadata, Size: 1073741824, Used: 1024\\n'; exit 0; fi\n\
         if [ \"$1\" = subvolume ] && [ \"$2\" = snapshot ]; then\n\
           if [ ! -e \"$CKPT_EVENTS\" ]; then\n\
             echo start-first >> \"$CKPT_EVENTS\"; touch \"$CKPT_EVENTS.started\";\n\
             while [ ! -e \"$CKPT_RELEASE\" ]; do /bin/sleep 0.01; done;\n             for last; do :; done; mkdir -p \"$last\"; echo created-first >> \"$CKPT_EVENTS\"; exit 0; fi\n\
           echo start-retry >> \"$CKPT_EVENTS\";\n           for last; do :; done; mkdir -p \"$last\"; exit 0; fi\n\
         if [ \"$1\" = subvolume ] && [ \"$2\" = delete ]; then\n\
           echo delete >> \"$CKPT_EVENTS\"; for last; do :; done; rm -rf \"$last\"; exit 0; fi\n\
         if [ \"$1\" = send ]; then printf 'stream'; exit 0; fi\n\
         if [ \"$1\" = receive ]; then /bin/cat >/dev/null; printf 'snapshot ./s uuid=abc transid=1\\n'; exit 0; fi\n\
         exit 42\n",
    )
    .unwrap();
    std::fs::set_permissions(&shim, std::fs::Permissions::from_mode(0o755)).unwrap();
    let old_path = std::env::var_os("PATH").unwrap_or_default();
    let mut paths = vec![shim_dir.path().to_path_buf()];
    paths.extend(std::env::split_paths(&old_path));
    std::env::set_var("PATH", std::env::join_paths(paths).unwrap());
    std::env::set_var("CKPT_EVENTS", &events);
    std::env::set_var("CKPT_RELEASE", &release);

    let first = tokio::spawn({
        let live = live.clone();
        let tmp_dir = tmp_dir.clone();
        let root = root.path().to_path_buf();
        async move { diff_against_live(Path::new("from"), &live, &tmp_dir, &root).await }
    });
    for _ in 0..300 {
        if root.path().join("events.started").exists() {
            break;
        }
        tokio::time::sleep(Duration::from_millis(10)).await;
    }
    assert!(root.path().join("events.started").exists());
    first.abort();
    let _ = first.await;
    std::fs::write(&release, b"go").unwrap();

    let retry = tokio::spawn({
        let live = live.clone();
        let tmp_dir = tmp_dir.clone();
        let root = root.path().to_path_buf();
        async move { diff_against_live(Path::new("from"), &live, &tmp_dir, &root).await }
    });
    let result = tokio::time::timeout(Duration::from_secs(30), retry)
        .await
        .expect("retry must not deadlock with cancelled setup cleanup")
        .unwrap();
    assert!(result.is_ok(), "retry failed: {result:?}");
    let events = std::fs::read_to_string(events).unwrap();
    let lines: Vec<_> = events.lines().collect();
    let created = lines
        .iter()
        .position(|line| *line == "created-first")
        .unwrap();
    let deleted = lines.iter().position(|line| *line == "delete").unwrap();
    let retried = lines
        .iter()
        .position(|line| *line == "start-retry")
        .unwrap();
    assert!(created < deleted && deleted < retried, "events: {events}");
    assert!(!tmp_dir.exists());
    std::env::set_var("PATH", old_path);
    std::env::remove_var("CKPT_EVENTS");
    std::env::remove_var("CKPT_RELEASE");
}
