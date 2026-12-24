//! Unified CLI generates configurations without a Provider package.

use serde_json::{json, Value};
use std::{fs, os::unix::fs::PermissionsExt, path::PathBuf, process::Command};

struct Fixture {
    directory: tempfile::TempDir,
    prefix: PathBuf,
}

impl Fixture {
    fn new() -> Self {
        // Keep Unix socket paths within their byte limit regardless of checkout depth.
        let directory = tempfile::Builder::new()
            .prefix("standalone-cli-")
            .tempdir_in("/tmp")
            .unwrap();
        fs::set_permissions(directory.path(), fs::Permissions::from_mode(0o700)).unwrap();
        let root = directory.path().canonicalize().unwrap();
        let prefix = root.join("prefix");
        Self { directory, prefix }
    }
    fn command(&self) -> Command {
        let root = self.directory.path().canonicalize().unwrap();
        let mut command = Command::new(env!("CARGO_BIN_EXE_aw"));
        command
            .args(["config", "init"])
            .arg("--prefix")
            .arg(&self.prefix)
            .arg("--config")
            .arg(root.join("aw.yaml"))
            .arg("--state-dir")
            .arg(root.join("state"))
            .args(["--qoder", "/bin/true"]);
        command
    }
    fn config(&self) -> PathBuf {
        self.directory.path().join("aw.yaml")
    }
    fn read(&self) -> Value {
        aw_config::Validator::new()
            .unwrap()
            .parse(&fs::read(self.config()).unwrap())
            .unwrap()
            .as_value()
            .clone()
    }
}

#[test]
fn core_configuration_defaults_to_no_policy_and_refuses_overwrite() {
    let f = Fixture::new();
    assert!(f.command().output().unwrap().status.success());
    assert_eq!(f.read()["spec"]["providers"], json!({}));
    assert_eq!(f.read()["spec"]["events"], json!({}));
    let original = fs::read(f.config()).unwrap();
    assert!(!f.command().output().unwrap().status.success());
    assert_eq!(fs::read(f.config()).unwrap(), original);
    for arguments in [
        vec!["validate"],
        vec!["remove-provider", "--name", "absent"],
    ] {
        let output = Command::new(env!("CARGO_BIN_EXE_aw"))
            .arg("config")
            .args(arguments)
            .arg("--config")
            .arg(f.config().canonicalize().unwrap())
            .output()
            .unwrap();
        assert!(
            output.status.success(),
            "{}",
            String::from_utf8_lossy(&output.stderr)
        );
        assert_eq!(fs::read(f.config()).unwrap(), original);
    }
    assert!(!f.prefix.join("libexec").exists());
}

#[test]
fn command_options_generate_policy_and_preserve_argument_boundaries() {
    let f = Fixture::new();
    let literal = "literal ; $(touch NEVER) $HOME";
    let output = f
        .command()
        .args([
            "--provider",
            "command",
            "--check",
            "/bin/true",
            "--effect",
            "block",
            "--reason-code",
            "parameter_match",
            "--",
            literal,
            "--socket",
        ])
        .output()
        .unwrap();
    assert!(
        output.status.success(),
        "{}",
        String::from_utf8_lossy(&output.stderr)
    );
    let value = f.read();
    assert_eq!(
        value["spec"]["providers"]["command"]["transport"]["argv"],
        json!(["/bin/true", literal, "--socket"])
    );
    assert_eq!(
        value["spec"]["events"]["tool.before"]["steps"][0]["effects"],
        json!(["block"])
    );
}

#[test]
fn command_reason_codes_match_in_both_config_formats() -> Result<(), Box<dyn std::error::Error>> {
    for short in [false, true] {
        for (code, valid) in [
            ("-x", true),
            ("_x", true),
            (".x", true),
            ("", false),
            (&"x".repeat(129), false),
            ("a b", false),
            ("a/b", false),
            ("é", false),
        ] {
            let f = Fixture::new();
            let mut init = f.command();
            init.args([
                "--provider",
                "command",
                "--check",
                "/bin/true",
                "--effect",
                "block",
            ])
            .arg(format!("--reason-code={code}"))
            .arg("--json");
            if short {
                init.arg("--short");
            }
            let output = init.output()?;
            assert_eq!(output.status.success(), valid, "{init:?}: {output:?}");
            let binding = f.config().with_extension("deployment.json");
            if !valid {
                assert!(!f.config().exists() && !binding.exists());
                continue;
            }
            let config = aw_config::parse_value(&fs::read(f.config())?)?;
            let step = if short {
                &config["hooks"]["tool.before"][0]
            } else {
                &config["spec"]["events"]["tool.before"]["steps"][0]
            };
            assert_eq!(step["reason_code"], code);
            let mut validate = Command::new(env!("CARGO_BIN_EXE_aw"));
            validate
                .args(["config", "validate", "--json", "--config"])
                .arg(f.config());
            if short {
                validate.arg("--binding").arg(binding);
            }
            let checked = validate.output()?;
            assert!(checked.status.success(), "{validate:?}: {checked:?}");
        }
    }
    Ok(())
}

#[test]
fn legacy_socket_and_mismatched_provider_options_never_silently_drop_security() {
    for args in [
        vec!["--socket", "/run/sec.sock"],
        vec!["--provider", "sec-core", "--socket", "/run/sec.sock"],
        vec!["--provider", "none", "--check", "/bin/true"],
        vec![
            "--provider",
            "command",
            "--check",
            "/bin/true",
            "--effect",
            "ask",
            "--reason-code",
            "check",
        ],
        vec!["--", "unexpected"],
    ] {
        let f = Fixture::new();
        assert!(!f.command().args(args).output().unwrap().status.success());
        assert!(!f.config().exists());
    }
}

#[test]
fn template_variables_require_a_template_before_writing_configuration() {
    for args in [
        vec!["--provider", "none"],
        vec!["--provider", "none", "--short"],
        vec![
            "--provider",
            "command",
            "--check",
            "/usr/bin/true",
            "--effect",
            "block",
            "--reason-code",
            "denied",
        ],
        vec![],
    ] {
        let f = Fixture::new();
        let output = f
            .command()
            .args(&args)
            .args(["--template-var", "PREFIX=x"])
            .output()
            .unwrap();
        assert!(!output.status.success(), "{args:?}");
        let stderr = String::from_utf8_lossy(&output.stderr);
        let expected = if args.is_empty() {
            "--template <ABS_FILE>"
        } else {
            "template variables require --template"
        };
        assert!(stderr.contains(expected), "{stderr}");
        assert!(!f.config().exists());
        assert!(!f.config().with_extension("deployment.json").exists());
        assert!(!f.prefix.exists());
    }
}

#[test]
fn orphan_template_variables_return_a_private_json_error() {
    let f = Fixture::new();
    let output = f
        .command()
        .args([
            "--provider",
            "none",
            "--template-var",
            "PREFIX=private-value",
            "--json",
        ])
        .output()
        .unwrap();
    assert!(!output.status.success());
    let value: Value = serde_json::from_slice(&output.stdout).unwrap();
    assert_eq!(value["status"], "failed");
    assert_eq!(value["error"]["code"], "package_contract");
    assert!(!String::from_utf8_lossy(&output.stdout).contains("private-value"));
    assert!(!String::from_utf8_lossy(&output.stderr).contains("private-value"));
    assert!(!f.config().exists());
}

#[test]
fn explicit_template_preserves_literal_variables_and_rejects_invalid_inputs() {
    let f = Fixture::new();
    let template = f.directory.path().join("provider-template.json");
    let definition = json!({"format":1,"providers":{"custom":{"transport":{"type":"stdio","location":"agent","argv":["/bin/true","${ARG}","${PREFIX}"]},"timeout_ms":1000,"max_output_bytes":32}},"events":{"tool.before":{"enabled":true,"required":true,"steps":[{"id":"custom","provider":"custom","effects":["observe"],"on_error":"report"}]}}});
    fs::write(&template, serde_json::to_vec(&definition).unwrap()).unwrap();
    let literal = "literal ; $(touch NEVER) ${STATE} = tail";
    let output = f
        .command()
        .arg("--template")
        .arg(&template)
        .arg("--template-var")
        .arg(format!("ARG={literal}"))
        .output()
        .unwrap();
    assert!(
        output.status.success(),
        "{}",
        String::from_utf8_lossy(&output.stderr)
    );
    assert_eq!(
        f.read()["spec"]["providers"]["custom"]["transport"]["argv"],
        json!(["/bin/true", literal, f.prefix])
    );
    fs::remove_file(f.config()).unwrap();
    for variables in [
        vec![],
        vec!["ARG=one", "ARG=two"],
        vec!["PREFIX=/other"],
        vec!["ARG"],
    ] {
        let mut command = f.command();
        command.arg("--template").arg(&template);
        for variable in variables {
            command.args(["--template-var", variable]);
        }
        assert!(!command.output().unwrap().status.success());
        assert!(!f.config().exists());
    }
    let mut bad = definition;
    bad["packages"] = json!(["other-provider"]);
    bad["file_hashes"] = json!({"HASH":{"package":"other-provider","path":"../outside"}});
    fs::write(&template, serde_json::to_vec(&bad).unwrap()).unwrap();
    assert!(!f
        .command()
        .arg("--template")
        .arg(template)
        .output()
        .unwrap()
        .status
        .success());
    assert!(!f.config().exists());
}

#[test]
fn native_or_unregistered_aw_initializes_without_package_database() {
    for existing in [false, true] {
        let f = Fixture::new();
        let root = f.directory.path().canonicalize().unwrap();
        let prefix = root.join("native-prefix");
        if existing {
            fs::create_dir(&prefix).unwrap();
        }
        let state_home = root.join("empty-state-home");
        let output = Command::new(env!("CARGO_BIN_EXE_aw"))
            .args(["config", "init", "--prefix"])
            .arg(&prefix)
            .arg("--config")
            .arg(root.join("aw.yaml"))
            .arg("--state-dir")
            .arg(root.join("state"))
            .args(["--qoder", "/bin/true"])
            .env("XDG_STATE_HOME", &state_home)
            .output()
            .unwrap();
        assert!(
            output.status.success(),
            "{}",
            String::from_utf8_lossy(&output.stderr)
        );
        assert_eq!(f.read()["spec"]["providers"], json!({}));
        assert!(!prefix.join(".local-packages").exists());
        assert!(!prefix.join(".local-install.lock").exists());
        assert!(!state_home.exists());
    }
}
