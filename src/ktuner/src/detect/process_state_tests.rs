use super::process_has_exited;

#[test]
fn exit_requires_a_terminal_state_and_no_other_threads() {
    for state in ["Z (zombie)", "X (dead)"] {
        let status = format!("Name:\tpostgres\nState:\t{state}\nPid:\t12\nThreads:\t1\n");
        assert!(process_has_exited(&status));
    }
    assert!(!process_has_exited("State:\tZ (zombie)\nThreads:\t2\n"));
    assert!(!process_has_exited("State:\tS (sleeping)\nThreads:\t1\n"));
    assert!(!process_has_exited("State:\tT (stopped)\nThreads:\t1\n"));
}

#[test]
fn incomplete_status_keeps_the_process_visible() {
    for status in [
        "",
        "Threads:\t1\n",
        "State:\tZ (zombie)\n",
        "State:\tZ (zombie)\nThreads:\t?\n",
        "Name:\tZ (zombie)\nThreads:\t1\n",
    ] {
        assert!(!process_has_exited(status), "{status:?}");
    }
}
