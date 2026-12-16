//! Package-independent application consumer of the negotiated SDK extension.
#![cfg(target_os = "linux")]

#[allow(dead_code)]
#[path = "launcher/support.rs"]
mod support;

use std::{path::Path, process::Command, time::Duration};

#[test]
fn direct_sdk_consumer_registers_executes_and_exports_native_facts() {
    check_sdk_contract("direct_contract.py", support::TIMEOUT);
}

#[test]
fn trusted_identity_isolated_over_semantic_endpoint() {
    // Four service lifecycles and their peer processes share this outer deadline.
    check_sdk_contract("trusted_identity.py", Duration::from_secs(60));
}

#[test]
fn typescript_sdk_contracts_and_out_of_tree_package() {
    check_sdk_contract("typescript_package.py", Duration::from_secs(90));
}

#[test]
fn python_sdk_contracts_and_out_of_tree_wheel() {
    // The wheel suite builds and installs the core and the optional framework adapters.
    check_sdk_contract("python_package.py", Duration::from_secs(90));
}

fn check_sdk_contract(script: &str, timeout: Duration) {
    let fixture = support::Fixture::new();
    let script = Path::new(env!("CARGO_MANIFEST_DIR"))
        .join("../../sdk/tests")
        .join(script);
    let mut command = Command::new("python3");
    command.arg("-B").arg(script).arg(env!("CARGO_BIN_EXE_aw"));
    let output = support::Process::spawn(&fixture, command).finish_with_timeout(timeout);
    assert!(
        output.status.success(),
        "{}",
        String::from_utf8_lossy(&output.stderr)
    );
    let result: serde_json::Value = serde_json::from_slice(&output.stdout).unwrap();
    assert_eq!(result["status"], "passed");
}
