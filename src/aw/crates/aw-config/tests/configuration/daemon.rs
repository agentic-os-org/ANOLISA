use super::{example, parse, Error};
use serde_json::json;

#[test]
fn daemon_paths_allow_automatic_and_matching_explicit_locations() {
    let mut value = example();
    for (state, endpoint) in [
        ("auto", "auto"),
        ("/abs/dir", "auto"),
        ("auto", "/abs/dir/aw.sock"),
        ("/abs/dir", "/abs/dir/aw.sock"),
        ("/abs/./dir", "auto"),
        ("/abs/dir", "/abs/./dir/aw.sock"),
    ] {
        value["spec"]["daemon"]["state_dir"] = json!(state);
        value["spec"]["daemon"]["endpoint"] = json!(endpoint);
        assert_eq!(parse(&value).unwrap().as_value(), &value);
    }
}

#[test]
fn daemon_paths_identify_the_invalid_field() {
    let mut value = example();
    let long_state = format!("/{}", "x".repeat(99));
    let long_socket = format!("{long_state}/aw.sock");
    for (state, endpoint, field) in [
        ("/tmp/aw", "rel/aw.sock", "endpoint"),
        ("rel/state", "auto", "state_dir"),
        ("auto", "/tmp/../aw/aw.sock", "endpoint"),
        ("/tmp/../aw", "auto", "state_dir"),
        ("auto", "/tmp/aw/other.sock", "endpoint"),
        ("/tmp/a", "/tmp/b/aw.sock", "endpoint"),
        (&long_state, "auto", "state_dir"),
        ("auto", &long_socket, "endpoint"),
    ] {
        value["spec"]["daemon"]["state_dir"] = json!(state);
        value["spec"]["daemon"]["endpoint"] = json!(endpoint);
        assert!(
            matches!(parse(&value), Err(Error::Invariant { path, .. })
                if path == format!("/spec/daemon/{field}")),
            "{state}, {endpoint}"
        );
    }
}
