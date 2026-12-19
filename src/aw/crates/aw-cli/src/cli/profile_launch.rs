//! Prepare SDK profile startup for managed and application-owned processes.

use super::{readiness, run, Exit, Result};
use aw_adapter::Readiness;
use aw_contracts::{
    deployment::{Availability, DeploymentDescriptor},
    instrumentation::Runtime,
};
use aw_core::admission::{AdmissionInput, PolicyCandidate};
use aw_exec::{CommandSpec, PackageLeases};
use serde_json::{json, Value};
use std::{
    collections::BTreeMap,
    ffi::OsString,
    fs::OpenOptions,
    io::Write,
    os::unix::{fs::OpenOptionsExt, process::ExitStatusExt},
    path::{Path, PathBuf},
    sync::atomic::AtomicBool,
    time::{Duration, Instant},
};

const BOOTSTRAP: &str = "AW_PROFILE_BOOTSTRAP";
const PRELOAD: &str = r#"--import="@anolisa/aw-sdk/profile-preload""#;
const STARTUP_TIMEOUT: Duration = Duration::from_secs(15);

pub(crate) struct Deployment {
    pub(crate) descriptor: DeploymentDescriptor,
    candidate: PolicyCandidate,
}

pub(crate) fn compile(input: AdmissionInput, availability: Availability) -> Result<Deployment> {
    let source = input
        .profiles()
        .source()
        .ok_or("missing instrumentation profiles")?;
    let capabilities = aw_adapter::deployment::sdk_capabilities(source)?;
    let candidate = input.preflight(capabilities)?;
    let descriptor = compile_for_service(&candidate, availability)?;
    Ok(Deployment {
        descriptor,
        candidate,
    })
}

pub(crate) fn compile_for_service(
    candidate: &PolicyCandidate,
    availability: Availability,
) -> Result<DeploymentDescriptor> {
    let runtime = std::env::var_os("XDG_RUNTIME_DIR").filter(|value| !value.is_empty());
    let paths = aw_service::launch_service::resolve_candidate(
        candidate,
        runtime.as_deref().map(Path::new),
    )?;
    Ok(aw_core::descriptor::from_candidate(
        candidate,
        availability,
        Default::default(),
        Some(&paths.socket),
    )?)
}

pub(super) enum Startup<'a> {
    Cooperative,
    Direct,
    Managed(&'a Readiness),
}

impl Deployment {
    pub(super) fn service(
        &self,
        configuration: &Path,
        bytes: &[u8],
    ) -> Result<aw_service::launch_service::EnsuredService> {
        let service = super::connection::launch(
            configuration,
            bytes,
            &std::env::current_exe()?,
            false,
            Instant::now() + Duration::from_secs(30),
        )?;
        if service.paths.semantic_socket() != Path::new(self.descriptor.endpoint()) {
            return Err("selected service differs from the profile endpoint".into());
        }
        Ok(service)
    }

    pub(super) fn files(
        &self,
        config: &[u8],
        startup: Startup<'_>,
        mut write: impl FnMut(&'static str, &[u8]) -> Result<PathBuf>,
    ) -> Result<(Runtime, Vec<PathBuf>)> {
        let descriptor = &self.descriptor;
        let binding = descriptor
            .instrumentation_profiles()
            .ok_or("missing instrumentation binding")?;
        let mut files = vec![
            write("configuration.yaml", config)?,
            write("deployment.json", &serde_json::to_vec(descriptor)?)?,
        ];
        // Payloads are bounded independently by the profile contract and verified
        // against the descriptor before either preload installs any wrappers.
        let mut bootstrap = json!({
            "configFile": files[0],
            "descriptorFile": files[1],
            "profiles": self.candidate.profiles().documents(),
            "cooperative": matches!(startup, Startup::Cooperative),
        });
        if matches!(startup, Startup::Direct) {
            // Both preloads check the service requirement before loading the descriptor.
            bootstrap["availability"] = json!(descriptor.availability());
        }
        if let Startup::Managed(ready) = startup {
            bootstrap["ready"] =
                json!({"path": ready.path, "token": ready.token, "hooks": ready.hooks});
        }
        let encoded = serde_json::to_vec(&bootstrap)?;
        if encoded.len() > 1024 * 1024 {
            return Err("instrumentation bootstrap exceeds 1 MiB".into());
        }
        if binding.runtime == Runtime::Python {
            files.push(write(
                "sitecustomize.py",
                aw_adapter::deployment::PYTHON_PROFILE_STARTUP,
            )?);
        }
        files.push(write("profile-bootstrap.json", &encoded)?);
        Ok((binding.runtime, files))
    }
}

pub(super) fn environment(
    runtime: Runtime,
    bootstrap: &Path,
    inherited: &BTreeMap<OsString, OsString>,
) -> Result<BTreeMap<OsString, OsString>> {
    let mut env = BTreeMap::from([(BOOTSTRAP.into(), bootstrap.as_os_str().into())]);
    match runtime {
        Runtime::Python => {
            let path = bootstrap
                .parent()
                .ok_or("missing profile bootstrap directory")?;
            let mut paths = vec![path.to_path_buf()];
            if let Some(value) = inherited
                .get(&OsString::from("PYTHONPATH"))
                .filter(|value| !value.is_empty())
            {
                paths.extend(std::env::split_paths(value));
            }
            env.insert("PYTHONPATH".into(), std::env::join_paths(paths)?);
        }
        Runtime::Js => {
            let mut options = inherited
                .get(&OsString::from("NODE_OPTIONS"))
                .cloned()
                .unwrap_or_default();
            if !options.is_empty() {
                options.push(" ");
            }
            options.push(PRELOAD);
            env.insert("NODE_OPTIONS".into(), options);
        }
    }
    Ok(env)
}

pub(super) fn launch(
    args: &super::Arguments,
    bytes: &[u8],
    input: AdmissionInput,
    mut command: CommandSpec,
    shutdown_grace: Duration,
) -> Result<Exit> {
    args.check(&["--config", "--agent", "--binding"], true)?;
    let deployment = compile(input, Availability::Required)?;
    let descriptor = &deployment.descriptor;
    let configuration = Path::new(args.required("--config")?);
    let service = deployment.service(configuration, bytes);
    if let Some(exit) = run::interrupted() {
        return Ok(exit);
    }
    let service = service?;
    let artifacts = run::Artifacts::create(&service.paths.state_dir)?;
    let dir = artifacts.0.canonicalize()?;
    let ready = Readiness {
        path: dir.join("profile-ready.json"),
        token: std::fs::read_to_string("/proc/sys/kernel/random/uuid")?
            .trim()
            .into(),
        adapter: descriptor.profile().adapter.clone(),
        hooks: descriptor
            .instrumentation_profiles()
            .map_or(0, |binding| binding.events.len()),
        timeout: STARTUP_TIMEOUT,
    };
    let (runtime, files) = deployment.files(bytes, Startup::Managed(&ready), |name, bytes| {
        let path = dir.join(name);
        let mut file = OpenOptions::new()
            .write(true)
            .create_new(true)
            .mode(0o400)
            .open(&path)?;
        file.write_all(bytes)?;
        Ok(path)
    })?;
    let bootstrap = files.last().ok_or("missing profile bootstrap")?;
    command
        .environment
        .extend(environment(runtime, bootstrap, &command.environment)?);
    let _leases = PackageLeases::acquire([&mut command])?;
    let failed = AtomicBool::new(false);
    let cleanup = Readiness {
        path: ready.path.with_extension("closed"),
        token: ready.token.clone(),
        adapter: ready.adapter.clone(),
        hooks: ready.hooks,
        timeout: ready.timeout,
    };
    let mut child_pid = None;
    let status = readiness::run(
        &command,
        &run::SIGNAL,
        &failed,
        shutdown_grace,
        false,
        Some(ready),
        |pid| {
            child_pid = Some(pid);
            !run::CANCELLED.load(std::sync::atomic::Ordering::Acquire)
        },
    )?;
    // aw-exec has reclaimed the entire process group before the files are removed.
    // Explicit process.exit, signals and forced cleanup may bypass SDK exit hooks.
    let confirmed = child_pid.is_some_and(|pid| {
        readiness::matching_receipt(&cleanup, &cleanup.path, pid).is_ok_and(|value| value.is_some())
    });
    if !confirmed {
        return Err("source_cleanup_unconfirmed".into());
    }
    artifacts.cleanup()?;
    Ok(match status.code() {
        Some(code) => Exit::Code(code),
        None => Exit::Signal(status.signal().ok_or("Agent exit has no status")?),
    })
}

pub(super) fn guidance(runtime: Runtime, files: Vec<PathBuf>) -> Result<Value> {
    let bootstrap = files.last().ok_or("missing profile bootstrap")?;
    let environment = environment(runtime, bootstrap, &std::env::vars_os().collect())?;
    let environment = environment
        .into_iter()
        .map(|(key, value)| {
            Ok((
                key.to_string_lossy().into_owned(),
                value
                    .into_string()
                    .map_err(|_| "bootstrap environment must be UTF-8")?,
            ))
        })
        .collect::<Result<BTreeMap<_, _>>>()?;
    Ok(json!({"environment":environment, "files":files}))
}
