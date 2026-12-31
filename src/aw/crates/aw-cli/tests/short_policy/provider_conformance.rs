//! A standalone stdio Provider and one short policy across two real AW entrypoints.

use super::support::{Fixture, Service};
use serde_json::{json, Value};
use std::{fs, os::unix::fs::PermissionsExt, path::Path, process::Command};

const PROVIDER: &str = r#"import json
import sys
from pathlib import Path

log = Path(sys.argv[1])
log.touch()
request = json.load(sys.stdin)
reply = dict(api_version="aw-provider/v1alpha2", request_id=request["request_id"], status="ok")
method = request["method"]
if method == "describe":
    reply["operations"] = [
        dict(name="guard", events=["tool.before"], effects=["block"]),
        dict(name="mask", events=["tool.after"], effects=["replace_result"]),
    ]
elif method == "validate_config":
    if request["config"] != {"deny": "denied", "mask": "private-mask"}:
        reply.update(status="error", error_code="invalid_config")
elif method == "invoke":
    event = request["event"]
    tool = event["tool"]
    command = tool["input"]["command"]
    with log.open("a") as stream:
        print(event["agent"]["adapter"], event["name"], command, file=stream)
    reply.update(input_digest=request["input_digest"], effects=[])
    if request["operation"] == "guard":
        if command == request["config"]["deny"]:
            reply["effects"] = [dict(type="block", reason_code="denied_by_guard")]
    elif request["operation"] == "mask":
        text = tool["result_projection"]["text"]
        masked = text.replace(request["config"]["mask"], "[masked]")
        reply["effects"] = [dict(type="replace_result", text=masked)]
    else:
        reply.update(status="error", error_code="unknown_operation")
else:
    reply.update(status="error", error_code="unknown_method")
print(json.dumps(reply))
"#;

const POLICY: &str = "apiVersion: aw/v1alpha2
providers:
  example:
    checked_tool: enforce
";

const TOOL: &str = r#"import sys
from pathlib import Path

def tool(args: dict) -> str:
    with Path("executions").open("a") as stream:
        print(args["command"], file=stream)
    return "result: private-mask"

if __name__ == "__main__":
    print(tool({"command": sys.argv[1]}), end="")
"#;

const APPLICATION: &str = r#"import asyncio
import json
from pathlib import Path
from aw_sdk.sources import LanguageSource, SourceDenied
from tool import tool

async def main() -> None:
    async with LanguageSource.create(
        endpoint=str(Path("state/aw.sock").resolve()), target="app",
        replace_result=True, withhold_result=True,
    ) as source, source.session() as session:
        invoke = session.wrap_tool(tool, name="test")
        result = await invoke({"command": "allowed"})
        try:
            await invoke({"command": "denied"})
        except SourceDenied as denied:
            print(json.dumps([result, denied.event]))
        else:
            raise RuntimeError("denied call returned")

asyncio.run(main())
"#;

const PI_APPLICATION: &str = r#"import { execFileSync } from "node:child_process";

export function createSession({ sdk }) {
  return { session: new sdk.AgentSession(process.cwd()) };
}

export async function run({ agent }) {
  const results = [];
  for (const command of ["allowed", "denied"]) {
    const toolCall = { id: command, name: "test" };
    const context = { toolCall, args: { command } };
    if ((await agent.beforeToolCall(context))?.block) {
      results.push("tool.before");
      continue;
    }
    const text = execFileSync("python3", ["tool.py", command], { encoding: "utf8", timeout: 2000 });
    const result = { content: [{ type: "text", text }], details: {} };
    const checked = await agent.afterToolCall({ ...context, result, isError: false });
    results.push((checked ?? result).content[0].text);
  }
  console.log(JSON.stringify(results));
}
"#;

// Exercise AW's Pi launcher and native callback bridge with a minimal SDK host.
fn pi_host(f: &Fixture) {
    for (name, source) in [
        (
            "pi-agent-core",
            "export class Agent { subscribe(){ return ()=>{}; } async processEvents(){} }",
        ),
        (
            "pi-coding-agent",
            include_str!("../fixtures/pi/submission-sdk.mjs"),
        ),
    ] {
        let module = f.root.join("node_modules/@earendil-works").join(name);
        fs::create_dir_all(module.join("dist")).unwrap();
        let package = json!({"name":format!("@earendil-works/{name}"),"version":"0.84.2",
            "type":"module","exports":{".":{"import":"./dist/index.js"}}});
        fs::write(module.join("package.json"), package.to_string()).unwrap();
        fs::write(module.join("dist/index.js"), source).unwrap();
    }
    fs::write(f.root.join("app.mjs"), PI_APPLICATION).unwrap();
}

fn install(f: &Fixture, prefix: &Path) -> Value {
    let bindings = json!([
        {"id":"before","event":"tool.before","operation":"guard","effects":["block"]},
        {"id":"after","event":"tool.after","operation":"mask","effects":["replace_result"]}
    ]);
    let manifest = json!({
        "apiVersion":"aw-provider-capabilities/v1alpha1","version":"v1",
        "config":{"deny":"denied"},
        "capabilities":{"checked_tool":{
            "tool_class":"all","modes":["enforce"],"bindings":bindings,
            "mode_config":{"enforce":{"mask":"private-mask"}}
        }}
    });
    let bundle = f.root.join("bundle");
    let relative = "share/aw/providers/example/capabilities.json";
    let mut package = json!({"schema_version":1,"package_id":"external.example",
        "version":"1.0.0","os":"linux","arch":std::env::consts::ARCH,
        "files":{},"dependencies":[],"provider":{"protocol":"aw-provider/v1alpha2"}});
    for (name, contents) in [
        (relative, manifest.to_string()),
        ("bin/example.py", PROVIDER.into()),
    ] {
        let path = bundle.join("payload").join(name);
        fs::create_dir_all(path.parent().unwrap()).unwrap();
        fs::write(&path, contents).unwrap();
        fs::set_permissions(&path, fs::Permissions::from_mode(0o644)).unwrap();
        package["files"][name] = json!({"mode":0o644,"sha256":aw_package::digest(&path).unwrap()});
    }
    fs::write(bundle.join("package.json"), package.to_string()).unwrap();
    fs::set_permissions(f.root.join("home"), fs::Permissions::from_mode(0o700)).unwrap();
    let mut install = f.command();
    install
        .args(["install", "--bundle"])
        .arg(bundle)
        .arg("--prefix")
        .arg(prefix);
    let installed = f.run(install);
    assert!(installed.status.success(), "{installed:?}");
    let mut discover = f.command();
    discover
        .args([
            "list",
            "--installed",
            "--capabilities",
            "--json",
            "--prefix",
        ])
        .arg(prefix);
    let report = f.successful(discover);
    assert_eq!(
        report["result"]["providers"],
        json!([{
            "provider":"example","manifest_version":"v1","capabilities":[{
                "name":"checked_tool","tool_class":"all","modes":["enforce"],"bindings":bindings
            }]
        }])
    );
    serde_json::from_slice(&fs::read(prefix.join(relative)).unwrap()).unwrap()
}

fn configure(f: &Fixture, prefix: &Path, manifest: Value) {
    let mut config = f.document();
    config["spec"]["agents"] = json!({
        "app":{"adapter":"sdk","argv":[f.python, f.root.join("app.py")]},
        "pi":{"adapter":"pi","argv":[Fixture::node(),f.root.join("app.mjs")]},
        "limited":{"adapter":"qoder-sdk","argv":[f.python, f.root.join("tool.py"), "limited"]}
    });
    config["spec"]["providers"]["example"] = json!({
        "protocol":"aw-provider/v1alpha2","timeout_ms":3000,"max_output_bytes":4096,"config":{},
        "transport":{"type":"stdio","location":"agent",
            "argv":[f.python,prefix.join("bin/example.py"),f.root.join("invocations")]}
    });
    let binding = json!({"apiVersion":"aw-deployment/v1alpha1","configuration":config,
        "capabilities":{"example":manifest}});
    for (name, bytes) in [
        ("aw.json", POLICY.to_owned()),
        ("aw.deployment.json", binding.to_string()),
    ] {
        let path = f.root.join(name);
        fs::write(&path, bytes).unwrap();
        fs::set_permissions(path, fs::Permissions::from_mode(0o600)).unwrap();
    }
}

fn check_host(f: &Fixture, service: &Service, command: Command, adapter: &str) {
    let results = f.successful(command);
    assert_eq!(results, json!(["result: [masked]", "tool.before"]));
    let executions = f.root.join("executions");
    assert_eq!(fs::read_to_string(&executions).unwrap(), "allowed\n");
    let invocations = f.root.join("invocations");
    assert_eq!(fs::read_to_string(&invocations).unwrap(),
        format!("{adapter} tool.before allowed\n{adapter} tool.after allowed\n{adapter} tool.before denied\n"));
    service.released(f);
    fs::remove_file(executions).unwrap();
    fs::remove_file(invocations).unwrap();
}

#[test]
fn same_installed_provider_guards_and_transforms_across_entrypoints() {
    let f = Fixture::new();
    // Package leases require private ancestors even under umask 0002.
    let root = tempfile::tempdir_in("/tmp").unwrap();
    fs::set_permissions(root.path(), fs::Permissions::from_mode(0o700)).unwrap();
    let prefix = root.path().join("prefix");
    let manifest = install(&f, &prefix);
    configure(&f, &prefix, manifest);
    fs::write(f.root.join("tool.py"), TOOL).unwrap();
    let mut limited = f.command();
    limited
        .args(["config", "descriptor", "--config"])
        .arg(f.root.join("aw.json"))
        .args(["--agent", "limited", "--profile", "qoder-public-hooks"]);
    let rejected = f.run(limited);
    let error = String::from_utf8_lossy(&rejected.stderr);
    assert_eq!(rejected.status.code(), Some(1), "{error}");
    assert!(
        error.contains("policy admission rejected: failure action"),
        "{error}"
    );
    let profile = aw_adapter::deployment::profile("qoder-public-hooks", false).unwrap();
    assert!(profile.capabilities.events["tool.after"]
        .iter()
        .any(|effect| effect == "replace_result"));
    assert!(!profile
        .capabilities
        .failure_actions
        .contains_key("tool.after"));
    let mut show = f.command();
    show.args(["config", "show", "--config"])
        .arg(f.root.join("aw.json"))
        .args(["--event", "tool.after"]);
    assert_eq!(
        f.successful(show)["steps"][0]["on_error"],
        "withhold_result"
    );
    for path in ["state", "invocations", "executions"] {
        assert!(!f.root.join(path).exists());
    }

    fs::write(f.root.join("app.py"), APPLICATION).unwrap();
    pi_host(&f);
    let service = Service::start_saved(&f, &f.root.join("state"));
    let mut python = Command::new(&f.python);
    python
        .current_dir(&f.root)
        .env_clear()
        .arg("-B")
        .arg("app.py")
        .env(
            "PYTHONPATH",
            Path::new(env!("CARGO_MANIFEST_DIR")).join("../../sdk/python/src"),
        );
    check_host(&f, &service, python, "sdk");
    check_host(&f, &service, f.agent_command("run", "pi"), "pi");
}
