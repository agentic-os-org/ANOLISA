//! Generate one SDK profile without starting a Service or installing wrappers.

use crate::cli::{Exit, Result};
use aw_contracts::instrumentation::{builtin, InstrumentationProfile, VERSION};
use aw_exec::{CleanupMode, CommandSpec, Limits};
use clap::Args;
use serde::Deserialize;
use serde_json::{json, Value};
use std::{
    env,
    fs::Permissions,
    io::Write,
    os::unix::fs::PermissionsExt,
    path::{Path, PathBuf},
    sync::atomic::AtomicBool,
    time::{Duration, Instant},
};

#[derive(Args, Debug, PartialEq)]
#[command(
    after_help = "Use the application's interpreter and installed AW SDK. Importing a module runs its initializers. Use only trusted packages. The probe does not call the tool or install Hooks."
)]
pub(super) struct Options {
    /// Runtime in which the application uses the tool
    #[arg(long, value_parser = ["python", "js"])]
    runtime: String,
    /// Python import name or npm package specifier, including any subpath
    #[arg(long)]
    module: String,
    /// Dotted Python function or JavaScript export path
    #[arg(long)]
    target: String,
    /// Unique custom profile ID (defaults to the target path)
    #[arg(long)]
    id: Option<String>,
    /// Python distribution name if it differs from the top-level import
    #[arg(long)]
    package: Option<String>,
    /// Call shape at the application boundary
    #[arg(long, default_value = "sync", value_parser = ["sync", "async", "sync_iter", "async_iter"])]
    call: String,
    /// Repeat to include both Hooks
    #[arg(long, default_value = "tool.before", value_parser = ["tool.before", "tool.after"])]
    event: Vec<String>,
    /// Literal tool name (defaults to the last target segment)
    #[arg(long, conflicts_with = "tool_name_from")]
    tool_name: Option<String>,
    /// Read the tool name as text from a field path such as arg.0
    #[arg(long)]
    tool_name_from: Option<String>,
    /// Read JSON input from this field path
    #[arg(long, default_value = "arg.0")]
    input_from: String,
    /// Application directory or entry file (defaults to the current directory)
    #[arg(long, value_name = "PATH")]
    resolve_from: Option<PathBuf>,
    /// Application interpreter (defaults to python3 or node on PATH)
    #[arg(long, value_name = "BIN")]
    interpreter: Option<PathBuf>,
    /// Atomically create a new private file (defaults to JSON on stdout)
    #[arg(long, value_name = "FILE")]
    output: Option<PathBuf>,
}

impl Options {
    fn package_name(&self) -> Result<&str> {
        if self.runtime == "python" {
            return Ok(self.package.as_deref().unwrap_or_else(|| {
                self.module
                    .split_once('.')
                    .map_or(&self.module, |(name, _)| name)
            }));
        }
        if self.package.is_some() {
            return Err("--package applies only to Python distributions".into());
        }
        // A scoped npm name includes its first slash.
        let separator = usize::from(self.module.starts_with('@'));
        Ok(self
            .module
            .match_indices('/')
            .nth(separator)
            .map_or(&self.module, |(index, _)| &self.module[..index]))
    }

    fn draft(&self) -> Result<Value> {
        let name = self
            .target
            .rsplit_once('.')
            .map_or(self.target.as_str(), |(_, name)| name);
        let tool = match &self.tool_name_from {
            Some(path) => json!({"from": path, "codec": "text"}),
            None => json!({"const": self.tool_name.as_deref().unwrap_or(name)}),
        };
        let mut fields = json!({
            "tool_name": tool,
            "input": {"from": self.input_from, "codec": "json"},
        });
        let mut hooks = json!({});
        for event in &self.event {
            if event == "tool.before" {
                hooks[event] = json!({
                    "mode": "control", "effects": ["observe", "block"],
                    "failure_actions": ["report", "block"],
                });
            } else {
                hooks[event] = json!({
                    "mode": "observe", "effects": ["observe"], "failure_actions": ["report"],
                });
                fields["result"] = json!({"from": "result", "codec": "json"});
            }
        }
        let id = self.id.as_ref().unwrap_or(&self.target);
        if builtin::contains(id)? {
            return Err("choose a custom --id outside the builtin catalogue".into());
        }
        // Check all user-supplied fields before allowing either interpreter to import code.
        let draft = json!({
            "version": VERSION, "origin": "custom", "runtime": self.runtime, "id": id,
            "package": {"name": self.package_name()?, "versions": ">=0"},
            "targets": [{
                "id": id, "module": self.module, "qualname": self.target, "call": self.call,
                "hooks": hooks, "fields": fields, "code_sha256": "0".repeat(64),
            }],
        });
        InstrumentationProfile::from_value(draft.clone())?;
        Ok(draft)
    }
}

#[derive(Deserialize)]
struct Fingerprint {
    digest: String,
    release: String,
}

fn probe(options: &Options, draft: &Value) -> Result<Fingerprint> {
    let resolve_from = match &options.resolve_from {
        Some(path) => path.canonicalize()?,
        None => env::current_dir()?,
    };
    let mut cwd = resolve_from.clone();
    if cwd.is_file() {
        cwd.pop();
    }
    let (default, args): (_, &[&str]) = if options.runtime == "python" {
        ("python3", &["-B", "-c", include_str!("profile/probe.py")])
    } else {
        (
            "node",
            &[
                "--experimental-import-meta-resolve",
                "--input-type=module",
                "-e",
                include_str!("profile/probe.mjs"),
            ],
        )
    };
    let interpreter = options.interpreter.as_deref().unwrap_or(Path::new(default));
    // Resolve explicit relative executables before changing the child's directory.
    // Preserve virtual environment symlinks, which select the Python installation.
    let program = if interpreter.components().count() > 1 {
        std::path::absolute(interpreter)?
    } else {
        interpreter.to_owned()
    };
    let directory = tempfile::Builder::new()
        .permissions(Permissions::from_mode(0o700))
        .tempdir()?;
    let result = std::path::absolute(directory.path())?.join("result");
    let mut command = CommandSpec {
        program,
        args: args.iter().map(Into::into).collect(),
        cwd,
        environment: env::vars_os().collect(),
    };
    command
        .environment
        .remove(std::ffi::OsStr::new("AW_PROFILE_BOOTSTRAP"));
    command
        .environment
        .remove(std::ffi::OsStr::new("NODE_OPTIONS"));
    if options.runtime == "js" {
        command.args.push(resolve_from.into_os_string());
    }
    command.args.push(result.clone().into_os_string());
    // Imports can log arbitrary text. Only accept the probe's private result.
    let (output, bytes) = aw_exec::run_with_result_pipe(
        &command,
        &serde_json::to_vec(draft)?,
        Limits {
            input_bytes: 16 * 1024,
            stdout_bytes: 64 * 1024,
            stderr_bytes: 64 * 1024,
        },
        Instant::now() + Duration::from_secs(15),
        &AtomicBool::new(false),
        CleanupMode::Immediate,
        &result,
    )?;
    if bytes == b"unwritable_export" {
        return Err("the SDK cannot wrap this export. Select a writable named tool export".into());
    }
    if bytes == b"incompatible_exports" {
        return Err("the SDK needs a writable target with the same function fingerprint for import and require(). Select a specific package subpath with --module".into());
    }
    if !output.status.success() || bytes.is_empty() {
        return Err(format!(
            "{} profile probe failed. Check the installed AW SDK, package version, module, target and call shape in the selected environment.",
            options.runtime
        ).into());
    }
    Ok(serde_json::from_slice(&bytes)?)
}

pub(super) fn run(options: Options) -> Result<Exit> {
    let mut document = options.draft()?;
    let fingerprint = probe(&options, &document)?;
    document["package"]["versions"] = json!(format!("=={}", fingerprint.release));
    document["targets"][0]["code_sha256"] = json!(fingerprint.digest);
    let mut bytes = serde_json::to_vec_pretty(&document)?;
    bytes.push(b'\n');
    InstrumentationProfile::parse(&bytes)?;
    if let Some(path) = options.output {
        let path = std::path::absolute(path)?;
        let mut file =
            tempfile::NamedTempFile::new_in(path.parent().ok_or("invalid output path")?)?;
        file.as_file()
            .set_permissions(Permissions::from_mode(0o600))?;
        file.write_all(&bytes)?;
        file.persist_noclobber(path)?;
    } else {
        std::io::stdout().lock().write_all(&bytes)?;
    }
    Ok(Exit::Code(0))
}
