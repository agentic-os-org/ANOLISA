//! Direct launch owns only the helper, including when its ready pipe stalls.

use super::*;
use std::os::unix::fs::PermissionsExt;

#[test]
fn helper_loss_needs_confirmation_even_with_automatic_reaping() {
    use std::process::ExitStatus;

    let killed = ExitStatus::from_raw(libc::SIGKILL);
    for status in [Some(killed), Some(ExitStatus::from_raw(0)), None] {
        for reply in ["", "rea", "ready\nextra", "rejected: reason\nextra\n"] {
            let error = helper::check_reply(reply, status).unwrap_err();
            assert!(error.is::<CleanupUnconfirmed>(), "{error}");
        }
    }
    assert!(helper::check_reply(SERVICE_READY, Some(killed)).is_err());
    assert!(helper::check_reply(SERVICE_READY, None).is_ok());
    for status in [Some(ExitStatus::from_raw(1 << 8)), None] {
        let error = helper::check_reply("rejected: unavailable\n", status).unwrap_err();
        assert_eq!(error.to_string(), "unavailable");
    }
}

#[test]
fn helper_deadline_covers_reply_and_exit() {
    let dir = tempfile::tempdir().unwrap();
    let executable = dir.path().join("helper");
    let pid = dir.path().join("pid");
    for output in ["", "echo ready", "echo ready; exec 1>&- 2>&-"] {
        std::fs::write(
            &executable,
            format!("#!/bin/sh\necho $$ > \"$3\"\n{output}\nexec sleep 3\n"),
        )
        .unwrap();
        std::fs::set_permissions(&executable, std::fs::Permissions::from_mode(0o700)).unwrap();
        let started = Instant::now();
        let error = start_service_helper(
            &executable,
            &pid,
            &pid,
            "revision",
            started + Duration::from_millis(300),
        )
        .unwrap_err();
        assert!(error.to_string().contains("deadline"), "{error}");
        assert!(error.is::<CleanupUnconfirmed>());
        assert!(error.to_string().contains("cleanup unconfirmed"), "{error}");
        assert!(started.elapsed() < Duration::from_secs(2));
        let child = std::fs::read_to_string(&pid).unwrap();
        assert!(!Path::new("/proc").join(child.trim()).exists());
        std::fs::remove_file(&pid).unwrap();
    }
}

#[test]
fn helper_reaps_an_unready_service_before_the_outer_deadline() {
    // Run the real helper in a separate process with a service that ignores TERM.
    if let Ok(deadline) = std::env::var("AW_TEST_HELPER_DEADLINE") {
        let root = std::env::current_dir().unwrap();
        let config = root.join("aw.yaml");
        let revision = launch_service::config_revision(&std::fs::read(&config).unwrap());
        if let Err(error) = ensure_service(
            &root.join("service"),
            &config,
            &config,
            &revision,
            deadline.parse().unwrap(),
        ) {
            eprintln!("{error}");
        }
        return;
    }

    let dir = tempfile::tempdir_in("/tmp").unwrap();
    let root = dir.path();
    std::fs::set_permissions(root, std::fs::Permissions::from_mode(0o700)).unwrap();
    let config = json!({"apiVersion":"aw/v1alpha1","kind":"AWConfiguration","metadata":{"name":"launch"},"spec":{
        "daemon":{"startup":"on_demand","endpoint":"auto","state_dir":root.join("state")},
        "execution":{"guarantee":"native_hook","default_event_budget_ms":1000},
        "audit":{"enabled":true,"payload":"metadata_only"},
        "agents":{"qoder":{"adapter":"qoder","argv":["qodercli"]}},"providers":{},"events":{}}});
    std::fs::write(root.join("aw.yaml"), config.to_string()).unwrap();
    for (name, script) in [
        (
            "helper",
            r#"cd "$4" && AW_TEST_HELPER_DEADLINE="$6" exec "$3" --exact "$5" --nocapture"#,
        ),
        (
            "service",
            "trap '' TERM; echo $$ > service.pid; exec sleep 10",
        ),
    ] {
        let path = root.join(name);
        std::fs::write(&path, format!("#!/bin/sh\n{script}\n")).unwrap();
        std::fs::set_permissions(path, std::fs::Permissions::from_mode(0o700)).unwrap();
    }
    let error = start_service_helper(
        &root.join("helper"),
        &std::env::current_exe().unwrap(),
        root,
        std::thread::current().name().unwrap(),
        Instant::now() + Duration::from_secs(4),
    )
    .unwrap_err();
    assert!(
        error.to_string().contains("service_startup_deadline"),
        "{error}"
    );
    let pid = std::fs::read_to_string(root.join("state/service.pid")).unwrap();
    assert!(!Path::new("/proc").join(pid.trim()).exists());
}
