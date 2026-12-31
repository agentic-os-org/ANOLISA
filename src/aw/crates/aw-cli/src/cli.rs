//! Native launch commands share the daemon client; Agent arguments remain literal.

mod adapter;
mod attachment;
mod bridge;
pub(crate) mod connection;
mod dispatch;
mod hook;
mod hook_chain;
pub(crate) mod instance;
mod native;
mod native_setup;
mod policy;
pub(crate) mod profile_launch;
mod qoder_bootstrap;
mod readiness;
mod run;
mod scope;
mod sdk_control;
pub(crate) mod state_paths;
mod update;

use crate::configuration::{self, Binding};
use std::{
    collections::BTreeMap,
    fs::{File, Metadata},
    io::Read,
    os::unix::fs::{MetadataExt, OpenOptionsExt},
    path::{Path, PathBuf},
    time::Instant,
};

pub(crate) type Result<T> = std::result::Result<T, Box<dyn std::error::Error>>;

#[derive(Default)]
pub(crate) struct Arguments {
    pub flags: BTreeMap<String, String>,
    pub native: Vec<String>,
}

impl Arguments {
    pub fn parse_protocol(args: impl Iterator<Item = String>) -> Result<Self> {
        let mut args = args.peekable();
        let mut parsed = Self::default();
        while let Some(flag) = args.next() {
            if flag == "--" {
                parsed.native.extend(args);
                break;
            }
            if !flag.starts_with("--") {
                return Err("expected a named option (Agent arguments follow --)".into());
            }
            let value = if matches!(flag.as_str(), "--json" | "--reloadable" | "--remove") {
                "true".into()
            } else {
                args.next().ok_or("option requires a value")?
            };
            if parsed.flags.insert(flag, value).is_some() {
                return Err("duplicate option".into());
            }
        }
        Ok(parsed)
    }

    pub fn check(&self, allowed: &[&str], native: bool) -> Result<()> {
        if self
            .flags
            .keys()
            .any(|key| !allowed.contains(&key.as_str()))
        {
            return Err("unknown option".into());
        }
        if !native && !self.native.is_empty() {
            return Err("native arguments require aw run or aw instance exec".into());
        }
        Ok(())
    }

    pub fn required(&self, name: &str) -> Result<&str> {
        self.flags
            .get(name)
            .map(String::as_str)
            .ok_or_else(|| format!("missing {name}").into())
    }
}

pub(crate) use aw_adapter::NativeExit as Exit;

pub(crate) fn finish(exit: Exit) -> ! {
    match exit {
        Exit::Code(code) => std::process::exit(code),
        Exit::Signal(signal) => {
            // SAFETY: native signal numbers are checked before construction;
            // reset our launcher handler and deliver the original status.
            unsafe {
                libc::signal(signal, libc::SIG_DFL);
                let mut set = std::mem::zeroed::<libc::sigset_t>();
                libc::sigemptyset(&mut set);
                libc::sigaddset(&mut set, signal);
                libc::pthread_sigmask(libc::SIG_UNBLOCK, &set, std::ptr::null_mut());
                libc::raise(signal);
            }
            std::process::exit(128 + signal)
        }
    }
}

fn lease_executable() -> Result<(PathBuf, aw_exec::PackageLeases)> {
    let executable = std::env::current_exe()?;
    let leases = aw_exec::PackageLeases::for_paths([executable.clone()])?;
    if !executable.metadata()?.is_file() {
        return Err("current AW executable is no longer available".into());
    }
    Ok((executable, leases))
}

fn private_regular_file(metadata: &Metadata) -> bool {
    // SAFETY: geteuid only reads the process identity.
    metadata.is_file()
        && metadata.uid() == unsafe { libc::geteuid() }
        && metadata.mode() & 0o7777 == 0o600
}

pub(crate) fn open_record(path: &Path) -> std::io::Result<File> {
    File::options()
        .read(true)
        .custom_flags(libc::O_NOFOLLOW | libc::O_NONBLOCK)
        .open(path)
}

pub(crate) fn read_file(path: impl AsRef<Path>, limit: usize) -> Result<Vec<u8>> {
    read_bounded(File::open(path)?, limit, "file exceeds byte limit")
}

fn read_bounded(reader: impl Read, limit: usize, oversized: &'static str) -> Result<Vec<u8>> {
    let mut bytes = Vec::new();
    reader.take(limit as u64 + 1).read_to_end(&mut bytes)?;
    if bytes.len() > limit {
        return Err(oversized.into());
    }
    Ok(bytes)
}

pub(crate) fn connect_service(args: &Arguments, deadline: Instant) -> Result<aw_service::Client> {
    connect_endpoint(args, deadline, false)
}

pub(crate) fn connect_endpoint(
    args: &Arguments,
    deadline: Instant,
    binding_selects_service: bool,
) -> Result<aw_service::Client> {
    let paths = if let Some(config) = args.flags.get("--config").map(Path::new) {
        if args.flags.contains_key("--socket") {
            return Err("choose --config or --socket".into());
        }
        let resolve = || -> Result<_> {
            let binding = args.flags.get("--binding").map(Path::new);
            let selection = if binding_selects_service {
                Binding::Selectable(binding)
            } else {
                Binding::Shared(binding)
            };
            let loaded = configuration::load_with(config, selection)?;
            let runtime = std::env::var_os("XDG_RUNTIME_DIR").filter(|value| !value.is_empty());
            Ok(aw_service::launch_service::resolve(
                &loaded.bytes,
                runtime.as_deref().map(Path::new),
            )?)
        };
        // An explicit service binding must agree with the recorded launch.
        // Other commands can use the record even after the policy changes.
        let expected = binding_selects_service.then(resolve).transpose()?;
        if let Some(client) = connection::connect_recorded(config, expected.as_ref(), deadline)? {
            return Ok(client);
        }
        Some(match expected {
            Some(paths) => paths,
            None => resolve()?,
        })
    } else {
        None
    };
    let socket = match &paths {
        Some(paths) => paths.socket.clone(),
        None => args.required("--socket")?.into(),
    };
    let client = aw_service::Client::connect(socket, deadline)?;
    if paths
        .as_ref()
        .is_some_and(|paths| paths.config_revision != client.identity().config_revision)
    {
        return Err("service configuration does not match the supplied file".into());
    }
    Ok(client)
}

pub(crate) fn dispatch(command: &str, args: &Arguments) -> Result<Exit> {
    match command {
        "run" => run::launch(args),
        "qoder-bootstrap" => qoder_bootstrap::callback(args),
        "native-exec" => native_setup::exec(args),
        "native-setup" => native_setup::setup(args),
        "native-prepare" => native::prepare(args),
        "native-release" => native::release(args),
        "update" => update::update(args),
        "bridge" => bridge::lifecycle(args),
        "scope" => scope::run(args),
        "sdk-control" => sdk_control::run(args),
        "install" => adapter::install(args),
        "hook" => Ok(hook::callback(args)),
        "codex-hook" => hook_chain::callback(args, "codex", "AW_CODEX_CONFIG"),
        "policy" => {
            args.check(&[], false)?;
            policy::run()?;
            Ok(Exit::Code(0))
        }
        _ => Err("unknown launch command".into()),
    }
}
