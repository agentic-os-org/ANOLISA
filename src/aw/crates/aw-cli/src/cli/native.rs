//! Application-owned startup reuses native preparation and independent registration.

use super::{adapter::HookBinding, Arguments, Exit, Result};
use aw_adapter::{LaunchContext, LaunchFiles, LaunchInput, NativeOptions};
use aw_exec::{CommandSpec, PackageLeases};
use aw_service::{
    launch_service, Client, Operation, ProcessIdentity, RegistrationCommand, RegistrationHandle,
    RegistrationKey, RegistrationOwner,
};
use serde::{Deserialize, Serialize};
use serde_json::json;
use std::{
    collections::BTreeMap,
    fs::{self, DirBuilder},
    io::Write,
    os::unix::fs::{DirBuilderExt, MetadataExt},
    path::{Path, PathBuf},
    time::{Duration, Instant},
};

#[derive(Clone, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub(super) struct Registration {
    handle: RegistrationHandle,
    policy_revision: String,
    #[serde(default)]
    pub(super) native_fallback: bool,
}

struct Files {
    path: PathBuf,
    retained: bool,
}

impl LaunchFiles for Files {
    fn directory(&self) -> &Path {
        &self.path
    }
}

impl Drop for Files {
    fn drop(&mut self) {
        if !self.retained {
            let _ = fs::remove_dir_all(&self.path);
        }
    }
}

pub(super) fn prepare(args: &Arguments) -> Result<Exit> {
    prepare_with(args, None, &mut |value| {
        let mut stdout = std::io::stdout().lock();
        serde_json::to_writer(&mut stdout, value)?;
        writeln!(stdout)?;
        stdout.flush()?;
        Ok(())
    })
}

pub(super) fn prepare_with(
    args: &Arguments,
    command_override: Option<(CommandSpec, &[u8])>,
    publish: &mut dyn FnMut(&serde_json::Value) -> Result<()>,
) -> Result<Exit> {
    args.check(
        &[
            "--config",
            "--agent",
            "--binding",
            "--native-settings",
            "--native-profile",
            "--native-state-dir",
            "--gateway-revision",
            "--gateway-hook-timeout",
        ],
        false,
    )?;
    let configuration = Path::new(args.required("--config")?).canonicalize()?;
    let bytes = super::state_paths::launch_at(args, &configuration)?;
    let config = aw_config::Validator::new()?.parse(&bytes)?;
    let target = args.required("--agent")?;
    let agent = &config.as_value()["spec"]["agents"][target];
    let name = agent["adapter"]
        .as_str()
        .ok_or("configured Agent target not found")?;
    let gateway = args.flags.get("--gateway-revision");
    if gateway.is_some() && name != "hermes" {
        return Err("Gateway preparation requires the Hermes adapter".into());
    }
    let native = matches!(name, "openclaw" | "hermes" | "qoder");
    if !native
        && !matches!(
            name,
            "qoder-sdk" | "agentscope" | "pi" | "claude-sdk" | "qwenpaw"
        )
    {
        return Err("native factory preparation requires a supported SDK adapter".into());
    }
    let argv = agent["argv"].as_array().ok_or("Agent argv missing")?;
    let cwd = std::env::current_dir()?.canonicalize()?;
    let environment: BTreeMap<_, _> = std::env::vars_os().collect();
    let mut command = CommandSpec {
        program: argv
            .first()
            .and_then(|value| value.as_str())
            .ok_or("Agent executable missing")?
            .into(),
        args: argv
            .iter()
            .skip(1)
            .map(|value| {
                value
                    .as_str()
                    .map(Into::into)
                    .ok_or("invalid Agent argument")
            })
            .collect::<std::result::Result<_, _>>()?,
        cwd: cwd.clone(),
        environment: environment.clone(),
    };
    if name == "qoder" {
        let (native, expected) = command_override
            .ok_or("Qoder preparation requires its installed native startup Hook")?;
        if bytes != expected {
            return Err("Qoder startup configuration changed during preparation".into());
        }
        command = native;
    } else if command_override.is_some() {
        return Err("native command override is Qoder-only".into());
    }
    super::run::install_signals()?;
    let executable = std::env::current_exe()?;
    let _core_lease = PackageLeases::for_paths([executable.clone()])?;
    let _agent_lease = PackageLeases::acquire([&mut command])?;
    // The CLI transport is a direct child; a controller cannot nominate another PID.
    let pid = unsafe { libc::getppid() } as u32;
    let owner = ProcessIdentity::read(pid)?;
    let input = LaunchInput {
        document: config.as_value().clone(),
        target: target.into(),
        options: NativeOptions {
            resident_policy_reload: !native,
            reloadable: native,
            settings: args.flags.get("--native-settings").cloned(),
            profile: args.flags.get("--native-profile").cloned(),
            state_dir: args.flags.get("--native-state-dir").cloned(),
        },
        command,
    };
    let mut prepared = if let Some(revision) = gateway {
        let executable = fs::read_link(format!("/proc/{pid}/exe"))?;
        let timeout = args.required("--gateway-hook-timeout")?.parse()?;
        aw_adapter::prepare_hermes_gateway(input, &executable, revision, timeout)?
    } else if name == "qoder" {
        aw_adapter::attachment::bootstrap::prepare(input, &super::run::CANCELLED)?
    } else {
        aw_adapter::select(name)?.prepare(input, &super::run::CANCELLED)?
    };
    let capabilities = prepared.capabilities();
    if native {
        aw_adapter::reload::supported(&capabilities)?;
    } else {
        aw_adapter::reload::resident_supported(&capabilities)?;
    }
    let steps = aw_core::admission::preflight(&config, target, &capabilities)?;
    prepared.validate_steps(&steps)?;
    let deadline = Instant::now() + Duration::from_secs(30);
    let service = super::connection::connect_or_start(
        &configuration,
        &bytes,
        deadline,
        || ensure_service(&bytes, &executable, deadline, gateway.is_some()),
        |client| {
            if name == "qoder"
                && client.call(Operation::Status, deadline)?["session_hook_protocol"]
                    != aw_service::SESSION_HOOK_VERSION
            {
                return Err("Qoder startup requires a service with session hook support; restart the service with the matching AW build".into());
            }
            Ok(())
        },
    )?;
    let (client, socket) = service.parts();
    let state_dir = socket.parent().ok_or("native service directory missing")?;
    let request_id = fs::read_to_string("/proc/sys/kernel/random/uuid")?
        .trim()
        .to_owned();
    let mut files = Files {
        path: state_dir.join(format!("native-{request_id}")),
        retained: false,
    };
    DirBuilder::new().mode(0o700).create(&files.path)?;
    let binding_path = files.path.join("binding.json");
    let plan = prepared.configure(&LaunchContext {
        files: &files,
        binding_path: &binding_path,
        executable: &executable,
        steps: &steps,
    })?;
    owner.check()?;
    let command = RegistrationCommand::Register {
        config: Some(String::from_utf8(bytes)?),
        key: RegistrationKey {
            request_id,
            owner: RegistrationOwner {
                pid,
                start_ticks: owner.metadata()["start_ticks"]
                    .as_str()
                    .ok_or("missing process start identity")?
                    .into(),
            },
        },
        target: target.into(),
        capabilities: capabilities.into(),
        cwd: cwd.to_str().ok_or("non-UTF-8 working directory")?.into(),
        environment: plan.provider_environment,
    };
    let command = if native {
        let RegistrationCommand::Register {
            key,
            target,
            capabilities,
            cwd,
            environment,
            config,
        } = command
        else {
            unreachable!()
        };
        RegistrationCommand::RegisterNative {
            key,
            target,
            capabilities,
            cwd,
            environment,
            config,
        }
    } else {
        command
    };
    let snapshot = client.call(Operation::Registration { command }, deadline)?;
    let registration = Registration {
        native_fallback: snapshot["native_fallback"] == true,
        handle: serde_json::from_value(snapshot["handle"].clone())?,
        policy_revision: snapshot["policy_revision"]
            .as_str()
            .ok_or("missing registered policy revision")?
            .into(),
    };
    let result = (|| -> Result<()> {
        client.call(
            Operation::EnableReload {
                instance_id: registration.handle.binding.instance_id.clone(),
            },
            deadline,
        )?;
        let binding = HookBinding {
            adapter: name.into(),
            reloadable: native,
            resident_policy_reload: !native,
            binding: registration.handle.binding.clone(),
            registration: Some(registration.clone()),
            socket: aw_config::service_paths::semantic_socket(socket),
            cwd,
            events: plan.events,
        };
        files.write("binding.json", &serde_json::to_vec(&binding)?)?;
        // Return only bridge mutations, never echo the application's complete environment.
        let changes: BTreeMap<_, _> = plan
            .command
            .environment
            .iter()
            .filter(|(key, value)| environment.get(*key) != Some(*value))
            .map(|(key, value)| {
                Ok((
                    key.to_str().ok_or("non-UTF-8 native environment key")?,
                    value.to_str().ok_or("non-UTF-8 native environment value")?,
                ))
            })
            .collect::<Result<_>>()?;
        publish(&json!({"instance_id":binding.binding.instance_id,
            "environment":changes,"binding":binding_path,
            "command":{"program":plan.command.program,"args":plan.command.args.iter().map(|arg| arg.to_str().ok_or("non-UTF-8 native argument")).collect::<std::result::Result<Vec<_>, _>>()?},"state":"pending_ready"}))?;
        Ok(())
    })();
    if result.is_err() {
        let _ = client.call(
            Operation::Registration {
                command: RegistrationCommand::Release {
                    handle: registration.handle,
                },
            },
            Instant::now() + Duration::from_secs(5),
        );
    }
    result?;
    files.retained = true;
    Ok(Exit::Code(0))
}

fn ensure_service(
    bytes: &[u8],
    executable: &Path,
    deadline: Instant,
    gateway: bool,
) -> Result<launch_service::EnsuredService> {
    loop {
        match launch_service::ensure_service_cancellable(
            bytes,
            executable,
            deadline,
            &super::run::CANCELLED,
        ) {
            Err(aw_service::Error::Io(error))
                if gateway
                    && matches!(
                        error.kind(),
                        std::io::ErrorKind::NotFound | std::io::ErrorKind::ConnectionRefused
                    )
                    && Instant::now() < deadline
                    && !super::run::CANCELLED.load(std::sync::atomic::Ordering::Acquire) =>
            {
                std::thread::sleep(Duration::from_millis(20));
            }
            result => return Ok(result?),
        }
    }
}

pub(super) fn ready(root: &HookBinding, pid: u32, deadline: Instant) -> Result<()> {
    let Some(registration) = &root.registration else {
        return Ok(());
    };
    if registration.handle.key.owner.pid != pid
        || serde_json::to_value(&registration.handle.binding)?
            != serde_json::to_value(&root.binding)?
    {
        return Err("native factory owner or binding mismatch".into());
    }
    let client = Client::from_identity(&root.socket, root.binding.identity.clone());
    let snapshot = client.call(
        Operation::Registration {
            command: RegistrationCommand::Query {
                key: registration.handle.key.clone(),
            },
        },
        deadline,
    )?;
    if snapshot["state"] == "pending_ready" {
        client.call(
            Operation::Registration {
                command: RegistrationCommand::Ready {
                    handle: registration.handle.clone(),
                    policy_revision: registration.policy_revision.clone(),
                },
            },
            deadline,
        )?;
    } else if snapshot["state"] != "ready" {
        return Err("native registration is unavailable".into());
    }
    match client.call(
        Operation::AssociateProcess {
            instance_id: root.binding.instance_id.clone(),
            pid,
        },
        deadline,
    ) {
        Err(aw_service::Error::Rejected(code)) if code == "process_already_associated" => {}
        result => {
            result?;
        }
    }
    if root.reloadable {
        client.call(
            Operation::StartObservation {
                instance_id: root.binding.instance_id.clone(),
            },
            deadline,
        )?;
        client.call(
            Operation::ReportRun {
                instance_id: root.binding.instance_id.clone(),
                outcome: aw_service::RunOutcome::Started { pid },
            },
            deadline,
        )?;
    }
    Ok(())
}

pub(super) fn release(args: &Arguments) -> Result<Exit> {
    args.check(&["--binding"], false)?;
    let path = Path::new(args.required("--binding")?);
    let root = HookBinding::read(args.required("--binding")?)?;
    let directory = owned_directory(&root, path)?;
    let registration = root
        .registration
        .as_ref()
        .ok_or("not an application-owned binding")?;
    let deadline = Instant::now()
        + if registration.native_fallback {
            super::hook::TRANSPORT_ALLOWANCE
        } else {
            Duration::from_secs(10)
        };
    let client = Client::from_identity(&root.socket, root.binding.identity.clone());
    if let Err(error) = client.call(
        Operation::Registration {
            command: RegistrationCommand::Release {
                handle: registration.handle.clone(),
            },
        },
        deadline,
    ) {
        if !registration.native_fallback || !unavailable(&error) {
            return Err(error.into());
        }
        // An explicit release by the original worker ends local use. Service
        // still owns remote cleanup and monitors this process until it exits.
        let owner = &registration.handle.key.owner;
        // SAFETY: getppid reads the application that invoked this CLI.
        let pid = unsafe { libc::getppid() } as u32;
        if pid != owner.pid
            || ProcessIdentity::read(pid)?.metadata()["start_ticks"] != owner.start_ticks
        {
            return Err(error.into());
        }
        eprintln!("AW optional service release unconfirmed. Removing local assets only.");
    }
    fs::remove_dir_all(directory)?;
    Ok(Exit::Code(0))
}

fn unavailable(error: &aw_service::Error) -> bool {
    use std::io::ErrorKind;
    match error {
        aw_service::Error::Io(io) => matches!(
            io.kind(),
            ErrorKind::ConnectionRefused
                | ErrorKind::NotFound
                | ErrorKind::TimedOut
                | ErrorKind::WouldBlock
                | ErrorKind::ConnectionReset
                | ErrorKind::BrokenPipe
                | ErrorKind::UnexpectedEof
                | ErrorKind::ConnectionAborted
        ),
        aw_service::Error::Rejected(code) => {
            matches!(code.as_str(), "stale_service" | "deadline_exceeded")
        }
        _ => false,
    }
}

pub(super) fn owned_directory(root: &HookBinding, path: &Path) -> Result<PathBuf> {
    let registration = root
        .registration
        .as_ref()
        .ok_or("not an application-owned binding")?;
    if serde_json::to_value(&registration.handle.binding)? != serde_json::to_value(&root.binding)? {
        return Err("registration binding mismatch".into());
    }
    let directory = path.parent().ok_or("missing native asset directory")?;
    if path.file_name().is_none_or(|name| name != "binding.json")
        || directory.file_name().is_none_or(|name| {
            name != format!("native-{}", registration.handle.key.request_id).as_str()
        })
        || directory.canonicalize()? != directory
    {
        return Err("invalid native asset directory".into());
    }
    let metadata = fs::symlink_metadata(directory)?;
    if !metadata.is_dir()
        || metadata.mode() & 0o7777 != 0o700
        || metadata.uid() != unsafe { libc::geteuid() }
    {
        return Err("unsafe native asset directory".into());
    }
    Ok(directory.to_owned())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn local_release_requires_optional_policy_and_original_owner() {
        let root = tempfile::tempdir().unwrap();
        let directory = root.path().join("native-test");
        DirBuilder::new().mode(0o700).create(&directory).unwrap();
        let path = directory.join("binding.json");
        // SAFETY: the test process stands in for the CLI.
        let pid = unsafe { libc::getppid() } as u32;
        let ticks = ProcessIdentity::read(pid).unwrap().metadata()["start_ticks"].clone();
        let binding = json!({"identity":{"generation":"old","config_revision":"rev"},
            "instance_id":"instance","target":"target","audit_key":"audit"});
        let args = Arguments {
            flags: [("--binding".into(), path.to_string_lossy().into_owned())].into(),
            native: Vec::new(),
        };
        for (optional, start, allowed) in [
            (false, ticks.clone(), false),
            (true, json!("0"), false),
            (true, ticks, true),
        ] {
            let data = json!({
                "adapter":"agentscope","socket":root.path().join("missing.sock"),
                "cwd":root.path(),"events":{},"binding":binding,
                "registration":{"native_fallback":optional,"policy_revision":"rev",
                    "handle":{"binding":binding,"key":{"request_id":"test",
                        "owner":{"pid":pid,"start_ticks":start}}}}
            });
            use std::os::unix::fs::OpenOptionsExt;
            let file = fs::OpenOptions::new()
                .create(true)
                .write(true)
                .truncate(true)
                .mode(0o600)
                .open(&path)
                .unwrap();
            serde_json::to_writer(file, &data).unwrap();
            assert_eq!(release(&args).is_ok(), allowed);
            assert_eq!(directory.exists(), !allowed);
        }
        assert!(unavailable(&aw_service::Error::Io(
            std::io::ErrorKind::TimedOut.into()
        )));
        assert!(!unavailable(&aw_service::Error::Rejected(
            "registration_owner".into()
        )));
    }
}
