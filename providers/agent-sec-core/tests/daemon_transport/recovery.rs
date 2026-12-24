//! Missing daemon sockets during an admitted tool result scan.

use super::*;
use std::time::Instant;

fn invoke(socket: &Path, request: Value, timeout: Duration, wait: bool) -> Value {
    let mut output = Vec::new();
    run_with_transport(
        &mut request.to_string().as_bytes(),
        &mut output,
        Path::new(""),
        socket,
        timeout,
        wait,
        Transport::Daemon,
    )
    .unwrap();
    serde_json::from_slice(&output).unwrap()
}

#[test]
fn only_representable_output_socket_paths_get_the_default_wait() {
    let dir = temp_dir("grace-path");
    let timeout = Duration::from_secs(1);
    for (length, explicit, code) in [
        (107, false, "deadline_exceeded"),
        (108, false, "daemon_transport_error"),
        (108, true, "deadline_exceeded"),
    ] {
        let socket = dir.join("x".repeat(length - dir.as_os_str().len() - 1));
        let request = support::scan_tool_output_pii_request("private", 120);
        let reply = invoke(&socket, request, timeout, explicit);
        assert_eq!(
            reply["error_code"], code,
            "{length} bytes, explicit={explicit}"
        );
        assert!(reply.get("effects").is_none());
    }
    fs::remove_dir_all(dir).unwrap();
}

#[test]
fn missing_output_socket_has_a_short_grace_inside_both_deadlines() {
    let dir = temp_dir("grace");
    let socket = dir.join("missing.sock");
    let output = |budget| support::scan_tool_output_pii_request("private", budget);
    let long = Duration::from_secs(3);
    let request = output(3000);
    let before = Instant::now();
    let reply = invoke(&socket, request, long, false);
    let elapsed = before.elapsed();
    assert_eq!(reply["error_code"], "daemon_transport_error", "{reply}");
    assert!(reply.get("effects").is_none());
    assert!(elapsed >= Duration::from_millis(190), "{elapsed:?}");
    assert!(elapsed < Duration::from_secs(1), "{elapsed:?}");

    for (budget, timeout) in [(50, long), (3000, Duration::from_millis(50))] {
        let reply = invoke(&socket, output(budget), timeout, false);
        assert_eq!(reply["error_code"], "deadline_exceeded", "{reply}");
        assert!(reply.get("effects").is_none());
    }
    let reply = invoke(&socket, output(350), long, true);
    assert_eq!(reply["error_code"], "deadline_exceeded", "{reply}");
    fs::remove_dir_all(dir).unwrap();
}

#[test]
fn output_grace_is_specific_to_missing_sockets_and_selected_scans() {
    let dir = temp_dir("grace-scope");
    let socket = dir.join("missing.sock");
    let timeout = Duration::from_secs(1);
    let input = support::scan_tool_input_pii_request("safe", 150);
    let reply = invoke(&socket, input, timeout, false);
    assert_eq!(reply["error_code"], "daemon_transport_error", "{reply}");

    let mut output = support::scan_tool_output_pii_request("private", 150);
    output.as_object_mut().unwrap().remove("input_digest");
    output["allowed_effects"] = json!(["observe"]);
    let reply = invoke(&socket, support::bind_req(output), timeout, false);
    assert_eq!(reply["error_code"], "effect_not_admitted", "{reply}");

    fs::write(&socket, "invalid").unwrap();
    let output = support::scan_tool_output_pii_request("private", 150);
    let reply = invoke(&socket, output, timeout, false);
    assert_eq!(reply["error_code"], "daemon_transport_error", "{reply}");
    fs::remove_dir_all(dir).unwrap();
}
