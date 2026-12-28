//! Public command discovery is generated without reading configuration or runtime state.

use std::process::Stdio;

const PUBLIC: &[&str] = &[
    "aw",
    "aw run",
    "aw connect",
    "aw disconnect",
    "aw update",
    "aw service",
    "aw service serve",
    "aw service status",
    "aw service stop",
    "aw config",
    "aw config init",
    "aw config validate",
    "aw config show",
    "aw config profile",
    "aw config descriptor",
    "aw install",
    "aw uninstall",
    "aw list",
    "aw doctor",
    "aw recover",
    "aw plan",
    "aw inspect",
    "aw audit-export",
    "aw instance",
    "aw instance setup",
    "aw instance exec",
    "aw instance list",
    "aw completion",
];

const HIDDEN: &[&str] = &[
    "commands",
    "request",
    "policy",
    "instance prepare",
    "instance release",
    "config native-sources",
    "config add-native-source",
    "config remove-native-source",
    "config add-provider",
    "config remove-provider",
    "config add-event",
    "config add-hook",
    "config remove-hook",
];

fn invoke(arguments: &[&str], directory: &std::path::Path) -> std::process::Output {
    super::aw()
        .args(arguments)
        .current_dir(directory)
        .env("XDG_RUNTIME_DIR", directory.join("absent-runtime"))
        .output()
        .unwrap()
}

#[test]
fn metadata_and_human_inventory_describe_public_syntax_only() {
    let directory = tempfile::tempdir().unwrap();
    let output = invoke(&["commands", "--json"], directory.path());
    assert!(output.status.success(), "{:?}", output);
    assert!(output.stderr.is_empty());
    let metadata: serde_json::Value = serde_json::from_slice(&output.stdout).unwrap();
    assert_eq!(metadata["format"], 1);
    assert_eq!(metadata["name"], "aw");
    assert_eq!(metadata["version"], env!("CARGO_PKG_VERSION"));
    let commands = metadata["commands"].as_array().unwrap();
    let names: Vec<_> = commands
        .iter()
        .map(|entry| entry["command"].as_str().unwrap())
        .collect();
    assert_eq!(names, PUBLIC);
    let binding_commands: Vec<_> = commands
        .iter()
        .filter(|entry| {
            entry["arguments"]
                .as_array()
                .unwrap()
                .iter()
                .any(|arg| arg["long"] == "binding")
        })
        .map(|entry| entry["command"].as_str().unwrap())
        .collect();
    assert_eq!(
        binding_commands,
        [
            "aw run",
            "aw connect",
            "aw disconnect",
            "aw update",
            "aw service serve",
            "aw service status",
            "aw service stop",
            "aw config validate",
            "aw config show",
            "aw config descriptor",
            "aw plan",
            "aw inspect",
            "aw instance setup",
            "aw instance exec",
            "aw instance list",
        ]
    );
    let profile = commands
        .iter()
        .find(|entry| entry["command"] == "aw config profile")
        .unwrap();
    let required: Vec<_> = profile["arguments"]
        .as_array()
        .unwrap()
        .iter()
        .filter(|arg| arg["required"] == true)
        .map(|arg| arg["long"].as_str().unwrap())
        .collect();
    assert_eq!(required, ["runtime", "module", "target"]);
    let install = commands
        .iter()
        .find(|entry| entry["command"] == "aw install")
        .unwrap();
    let options = install["arguments"].as_array().unwrap();
    let bundle = options
        .iter()
        .find(|argument| argument["long"] == "bundle")
        .unwrap();
    assert_eq!(bundle["takes_values"], true);
    assert_eq!(bundle["value_names"], serde_json::json!(["ABS_DIR"]));
    assert_eq!(bundle["required"], true);
    assert!(!options.iter().any(|argument| matches!(
        argument["long"].as_str(),
        Some("config" | "agent" | "native-profile" | "pid" | "remove")
    )));
    let human = invoke(&["commands"], directory.path());
    assert!(human.status.success() && human.stderr.is_empty());
    let text = String::from_utf8(human.stdout).unwrap();
    let human_names: Vec<_> = text
        .lines()
        .map(|line| line.split_once("  ").unwrap().0)
        .collect();
    assert_eq!(human_names, PUBLIC);
    assert_eq!(std::fs::read_dir(directory.path()).unwrap().count(), 0);
}

#[test]
fn help_lists_only_public_children_in_inventory_order() {
    let directory = tempfile::tempdir().unwrap();
    for parent in ["aw", "aw service", "aw config", "aw instance"] {
        let mut args: Vec<_> = parent.split_whitespace().skip(1).collect();
        args.push("--help");
        let output = invoke(&args, directory.path());
        assert!(output.status.success() && output.stderr.is_empty());
        let help = String::from_utf8(output.stdout).unwrap();
        let children: Vec<_> = help
            .split_once("Commands:\n")
            .unwrap()
            .1
            .lines()
            .take_while(|line| !line.is_empty())
            .map(|line| line.split_whitespace().next().unwrap())
            .collect();
        let prefix = format!("{parent} ");
        let expected: Vec<_> = PUBLIC
            .iter()
            .filter_map(|name| name.strip_prefix(&prefix))
            .filter(|name| !name.contains(' '))
            .collect();
        assert_eq!(children, expected, "{parent}");
    }
}

#[test]
fn hidden_commands_still_accept_direct_help_without_runtime_work() {
    let directory = tempfile::tempdir().unwrap();
    for command in HIDDEN {
        let mut args: Vec<_> = command.split_whitespace().collect();
        args.push("--help");
        let output = invoke(&args, directory.path());
        assert_eq!(output.status.code(), Some(0), "{command}");
        assert!(output.stderr.is_empty(), "{command}");
        let help = String::from_utf8(output.stdout).unwrap();
        assert!(help.contains(&format!("Usage: aw {command}")), "{help}");
    }
    assert_eq!(std::fs::read_dir(directory.path()).unwrap().count(), 0);
}

#[test]
fn every_shell_uses_public_tree_and_does_not_install_a_script() {
    let directory = tempfile::tempdir().unwrap();
    for shell in ["bash", "zsh", "fish", "powershell", "elvish"] {
        let output = invoke(&["completion", shell], directory.path());
        assert!(output.status.success(), "{shell}: {:?}", output);
        assert!(output.stderr.is_empty());
        let text = String::from_utf8(output.stdout).unwrap();
        assert!(
            text.contains("config") && text.contains("completion"),
            "{shell}"
        );
        assert!(text.contains("prefix"), "{shell}");
        // Match command candidates, since descriptions and flags also use
        // words such as "policy" and "request".
        for command in HIDDEN
            .iter()
            .copied()
            .chain(["run", "config init", "instance setup"])
        {
            let name = command.split_whitespace().last().unwrap();
            let candidate = match shell {
                "bash" => format!(",{name})"),
                "zsh" => format!("'{name}:"),
                "fish" => format!("-a \"{name}\""),
                "powershell" => format!("::new('{name}',"),
                "elvish" => format!("cand {name} "),
                _ => unreachable!(),
            };
            assert_eq!(
                text.contains(&candidate),
                !HIDDEN.contains(&command),
                "{shell}: {command}"
            );
        }
        for hidden in [
            "aw__hook",
            "aw__bridge",
            "aw,hook",
            "aw,bridge",
            "--adapter",
            "native-prepare",
            "native-setup",
            "native-release",
            "aw__agent",
            "aw,agent",
            "aw__instance__update",
            "aw,instance,update",
        ] {
            assert!(!text.contains(hidden), "{shell}: exposed {hidden}");
        }
        assert_eq!(std::fs::read_dir(directory.path()).unwrap().count(), 0);
    }
}

#[test]
fn discovery_rejects_unsupported_options_and_shells_before_work() {
    let directory = tempfile::tempdir().unwrap();
    for arguments in [
        vec!["completion", "tcsh"],
        vec!["completion", "bash", "extra"],
        vec!["commands", "--all"],
        vec!["commands", "--json", "--json"],
    ] {
        let output = invoke(&arguments, directory.path());
        assert_eq!(output.status.code(), Some(1));
        assert!(output.stdout.is_empty() && !output.stderr.is_empty());
    }
    assert_eq!(std::fs::read_dir(directory.path()).unwrap().count(), 0);
}

#[test]
fn closed_stdout_fails_without_a_generator_panic() {
    for arguments in [vec!["completion", "bash"], vec!["commands", "--json"]] {
        let mut child = super::aw()
            .args(arguments)
            .stdout(Stdio::piped())
            .stderr(Stdio::piped())
            .spawn()
            .unwrap();
        drop(child.stdout.take());
        let output = child.wait_with_output().unwrap();
        assert_eq!(output.status.code(), Some(1));
        assert!(!String::from_utf8_lossy(&output.stderr).contains("panicked"));
    }
}
