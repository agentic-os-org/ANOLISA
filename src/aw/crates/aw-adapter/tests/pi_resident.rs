//! Run the resident Pi contract with the native bridge and a local SDK fixture.

use std::process::Command;

#[test]
fn pi_resident_cleanup_is_session_local() {
    let status = Command::new("timeout")
        .args([
            "20s",
            "node",
            "--test",
            "tests/fixtures/pi/resident.test.mjs",
        ])
        .status()
        .expect("run resident Pi tests");
    assert!(status.success(), "resident Pi tests failed with {status}");
}
