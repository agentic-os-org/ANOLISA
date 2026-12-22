//! Exercise the real CLI and stdio child with a local mcpfs process stand-in.

use std::fs;
use std::os::unix::fs::{PermissionsExt, symlink};
use std::path::Path;
use std::process::Command;

use tempfile::TempDir;

fn executable(path: &Path, body: &str) {
    fs::write(path, body).unwrap();
    fs::set_permissions(path, fs::Permissions::from_mode(0o755)).unwrap();
}

fn fixture() -> TempDir {
    let dir = TempDir::new().unwrap();
    let root = dir.path().join("my plugin");
    fs::create_dir(&root).unwrap();
    fs::create_dir(dir.path().join("tools")).unwrap();
    fs::write(
        root.join("plugin.json"),
        r#"{"$schema":"https://agent-plugins.org/schemas/1.0.0/plugin.schema.json","name":"reports"}"#,
    )
    .unwrap();
    fs::write(
        root.join("mcp.json"),
        r#"{
            "$schema":"https://agent-plugins.org/schemas/1.0.0/mcp.schema.json",
            "mcpServers":{
                "docs":{"type":"stdio","command":"./my server","cwd":"${PLUGIN_DATA}",
                        "args":["a b","$HOME","${PLUGIN_ROOT}/file","--server"],
                        "env":{"PATH":"/unused","REPORT":"${PLUGIN_DATA}/${UNKNOWN}"}},
                "local":{"type":"stdio","command":"local-service"},
                "empty":{"type":"stdio","command":"local-service","env":{"":"x"}},
                "equals":{"type":"stdio","command":"local-service","env":{"A=B":"x"}},
                "nul":{"type":"stdio","command":"local-service","env":{"A\u0000B":"x"}},
                "bad":{"type":"stdio","command":"local-service","oops":true},
                "web":{"type":"streamable-http","url":"https://example.org/mcp"},
                "escape":{"type":"stdio","command":"local-service","cwd":"${PLUGIN_DATA}/escape"}
            }
        }"#,
    )
    .unwrap();
    executable(
        &dir.path().join("mcpfs-fusefs"),
        r#"#!/bin/sh
set -eu
test "$1:$2:$3:$4" = "mount:stdio://:$PWD/tools:--"
test -z "${REPORT:-}"
shift 4
exec "$@"
"#,
    );
    executable(
        &root.join("my server"),
        r#"#!/bin/sh
set -eu
test "$PWD" = "$PLUGIN_DATA"
test "$REPORT" = "$PLUGIN_DATA/"'${UNKNOWN}'
test "$PATH" = /unused
test "$#" = 4
test "$1" = 'a b'
test "$2" = '$HOME'
test "$3" = "$PLUGIN_ROOT/file"
test "$4" = '--server'
echo ok >> "$PLUGIN_DATA/started"
"#,
    );
    executable(
        &dir.path().join("local-service"),
        "#!/bin/sh\ntest \"$PWD\" = \"$PLUGIN_ROOT\"\n",
    );
    dir
}

fn tools(dir: &TempDir, server: &str) -> Command {
    let mut cmd = Command::new(env!("CARGO_BIN_EXE_skillfs"));
    cmd.current_dir(dir.path())
        .env("PATH", dir.path())
        .env_remove("REPORT")
        .args(["tools", "my plugin", server, "tools", "--data-dir"]);
    cmd
}

#[test]
fn expands_once_and_keeps_the_plugin_environment_out_of_the_backend() {
    let dir = fixture();
    let data = "state ${PLUGIN_ROOT}";
    for server in ["docs", "local", "docs"] {
        let out = tools(&dir, server).arg(data).output().unwrap();
        assert!(
            out.status.success(),
            "{}",
            String::from_utf8_lossy(&out.stderr)
        );
    }
    assert_eq!(
        fs::read_to_string(dir.path().join(data).join("started")).unwrap(),
        "ok\nok\n"
    );
}

#[test]
fn direct_stdio_resolves_relative_data_before_changing_to_the_server_cwd() {
    let dir = fixture();
    let out = Command::new(env!("CARGO_BIN_EXE_skillfs"))
        .current_dir(dir.path())
        .args(["tools-stdio", "my plugin", "docs", "--data-dir", "state"])
        .output()
        .unwrap();
    assert!(
        out.status.success(),
        "{}",
        String::from_utf8_lossy(&out.stderr)
    );
    assert_eq!(
        fs::read_to_string(dir.path().join("state/started")).unwrap(),
        "ok\n"
    );
}

#[test]
fn validate_and_tools_skip_the_same_invalid_env_names() {
    let dir = fixture();
    let out = Command::new(env!("CARGO_BIN_EXE_skillfs"))
        .current_dir(dir.path())
        .args(["validate", "--package", "my plugin", "--format", "json"])
        .output()
        .unwrap();
    assert!(out.status.success());
    let report: serde_json::Value = serde_json::from_slice(&out.stdout).unwrap();
    let servers = report["servers"].as_array().unwrap();
    let diagnostics = report["diagnostics"].as_array().unwrap();
    assert!(servers.iter().any(|s| s["name"] == "local"));
    for (server, key) in [("empty", ""), ("equals", "A=B"), ("nul", "A\0B")] {
        assert!(!servers.iter().any(|s| s["name"] == server), "{server}");
        let pointer = format!("/mcpServers/{server}/env/{key}");
        assert!(
            diagnostics
                .iter()
                .any(|d| { d["severity"] == "skip-server" && d["json_pointer"] == pointer })
        );
        let out = tools(&dir, server).arg("data").output().unwrap();
        assert!(!out.status.success());
        assert!(String::from_utf8_lossy(&out.stderr).contains("no usable stdio server"));
    }
    assert!(!dir.path().join("data").exists());
}

#[test]
fn refuses_skipped_unknown_and_remote_entries_and_external_cwd() {
    let dir = fixture();
    fs::create_dir(dir.path().join("data")).unwrap();
    symlink(dir.path(), dir.path().join("data/escape")).unwrap();
    for server in ["bad", "unknown", "web", "escape"] {
        let out = tools(&dir, server).arg("data").output().unwrap();
        assert!(!out.status.success());
        assert!(String::from_utf8_lossy(&out.stderr).contains("no usable stdio server"));
    }
}

#[test]
fn rejects_overlaps_and_nonempty_targets_before_starting_the_backend() {
    let dir = fixture();
    symlink("my plugin", dir.path().join("alias")).unwrap();
    for data in ["alias/state", "tools", "."] {
        let output = tools(&dir, "docs").arg(data).output().unwrap();
        assert!(!output.status.success());
        assert!(String::from_utf8_lossy(&output.stderr).contains("overlaps"));
    }
    assert!(!dir.path().join("my plugin/state").exists());
    fs::write(dir.path().join("tools/existing"), "keep").unwrap();
    let output = tools(&dir, "local").arg("data").output().unwrap();
    assert!(!output.status.success());
    assert!(String::from_utf8_lossy(&output.stderr).contains("must be empty"));
    assert!(!dir.path().join("data").exists());
}

#[test]
fn rejects_an_unwritable_data_directory_even_if_the_server_never_writes() {
    let dir = fixture();
    let data = dir.path().join("data");
    fs::create_dir(&data).unwrap();
    fs::set_permissions(&data, fs::Permissions::from_mode(0o500)).unwrap();
    // A privileged test runner may still have write access.
    if fs::write(data.join("probe"), "").is_ok() {
        return;
    }
    let output = tools(&dir, "local").arg(&data).output().unwrap();
    assert!(!output.status.success());
    assert!(String::from_utf8_lossy(&output.stderr).contains("cannot write to --data-dir"));
}
