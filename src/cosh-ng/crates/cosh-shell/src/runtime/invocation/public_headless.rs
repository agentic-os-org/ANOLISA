use std::ffi::{OsStr, OsString};
use std::io::Read;
use std::path::Path;
use std::process::Stdio;
use std::time::{Duration, Instant};

use wait_timeout::ChildExt;

use super::Invocation;

const ALIYUN_CLI_CREDENTIALS_FLAG: &str = "--__aliyun-cli-credentials-v1";

#[derive(Debug, Clone, PartialEq, Eq)]
pub(crate) struct PublicHeadlessPlan {
    pub(crate) args: Vec<OsString>,
}

pub(super) fn plan(argv0: &OsStr, args: &[OsString]) -> Option<Invocation> {
    if !super::is_cosh_entry(argv0) {
        return None;
    }
    match args.first()?.to_str()? {
        "--headless" => Some(Invocation::PublicHeadless(PublicHeadlessPlan {
            args: args[1..].to_vec(),
        })),
        ALIYUN_CLI_CREDENTIALS_FLAG if args.len() == 1 => Some(Invocation::AliyunCliCredentials),
        ALIYUN_CLI_CREDENTIALS_FLAG => Some(Invocation::UsageError(
            "credential process does not accept arguments",
        )),
        _ => None,
    }
}

pub(crate) fn exec(plan: PublicHeadlessPlan) -> i32 {
    if plan.args.len() == 1 && plan.args[0] == "--help" {
        print!("{PUBLIC_HEADLESS_HELP}");
        return 0;
    }
    exec_core(
        ["--headless", "--execution-profile=public-headless-v1"]
            .map(OsString::from)
            .into_iter()
            .chain(plan.args),
    )
}

pub(crate) fn exec_aliyun_cli_credentials() -> i32 {
    exec_core([ALIYUN_CLI_CREDENTIALS_FLAG.into()])
}

fn exec_core(args: impl IntoIterator<Item = OsString>) -> i32 {
    use std::os::unix::process::CommandExt;

    let core = std::env::current_exe()
        .ok()
        .and_then(|executable| executable.parent().map(|parent| parent.join("cosh-core")));
    let Some(core) = core else {
        eprintln!("cosh: cannot resolve the installed cosh-core sibling");
        return 126;
    };
    if !core.is_file() {
        eprintln!("cosh: installed cosh-core is missing: {}", core.display());
        return 127;
    }
    if let Err(error) = verify_core_version(&core) {
        eprintln!("cosh: {error}");
        return 126;
    }
    let error = std::process::Command::new(&core)
        .args(args)
        .arg0("cosh-core")
        .exec();
    eprintln!("cosh: cannot execute {}: {error}", core.display());
    if error.kind() == std::io::ErrorKind::NotFound {
        127
    } else {
        126
    }
}

fn verify_core_version(core: &Path) -> Result<(), String> {
    let deadline = Instant::now() + Duration::from_secs(5);
    let mut child = std::process::Command::new(core)
        .arg("--version")
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::null())
        .spawn()
        .map_err(|error| format!("cannot inspect installed cosh-core version: {error}"))?;
    let stdout = child
        .stdout
        .take()
        .ok_or_else(|| "cannot capture installed cosh-core version".to_string())?;
    let (sender, receiver) = std::sync::mpsc::channel();
    std::thread::spawn(move || {
        let mut bytes = Vec::new();
        let result = stdout
            .take(4097)
            .read_to_end(&mut bytes)
            .map(|_| bytes)
            .map_err(|error| format!("cannot read installed cosh-core version: {error}"));
        let _ = sender.send(result);
    });
    let status = match child.wait_timeout(deadline.saturating_duration_since(Instant::now())) {
        Ok(Some(status)) => status,
        Ok(None) => {
            let _ = child.kill();
            let _ = child.wait();
            return Err("installed cosh-core version check timed out".to_string());
        }
        Err(error) => {
            let _ = child.kill();
            let _ = child.wait();
            return Err(format!(
                "cannot wait for installed cosh-core version: {error}"
            ));
        }
    };
    let bytes = receiver
        .recv_timeout(deadline.saturating_duration_since(Instant::now()))
        .map_err(|_| "installed cosh-core version read timed out".to_string())??;
    if !status.success() {
        return Err("installed cosh-core version check failed".to_string());
    }
    if bytes.len() > 4096 {
        return Err("installed cosh-core version output is too large".to_string());
    }
    let actual = std::str::from_utf8(&bytes)
        .map_err(|_| "installed cosh-core version is not UTF-8".to_string())?
        .trim();
    let expected = concat!("cosh-core ", env!("CARGO_PKG_VERSION"));
    if actual != expected {
        return Err(format!(
            "incompatible cosh-core version: expected {expected}, found {actual}"
        ));
    }
    Ok(())
}

const PUBLIC_HEADLESS_HELP: &str = concat!(
    "Run one bounded, non-interactive Cosh Core task.\n\n",
    "Usage: cosh --headless [OPTIONS] PROMPT\n",
    "       cosh --headless [OPTIONS] -\n\n",
    "Options:\n",
    "  --output text|json|jsonl  Output format, jsonl streams events (default: text)\n",
    "  --workspace PATH         Existing workspace for authorized tools\n",
    "  --file-tools MODE        none, read, or write (default: none)\n",
    "  --exec=host              Allow model-selected commands as the calling user\n",
    "                           (not a Cosh sandbox; host permissions still apply)\n",
    "  --retain-command-output  Keep truncated command output for this task\n",
    "  --mcp SERVER             Enable a configured MCP server (repeatable)\n",
    "  --skill NAME             Load an installed Skill (repeatable)\n",
    "  --max-turns N            Provider generations, positive integer (default: 12)\n",
    "  --max-tool-calls N       Cumulative task tool calls, positive integer (default: 30)\n",
    "  --timeout DURATION       Task timeout in positive seconds or minutes\n",
    "  --help                   Show this help without contacting a provider\n",
);
