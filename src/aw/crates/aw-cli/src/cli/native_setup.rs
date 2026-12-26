//! Explicit startup installation creates only caller-selected, privately owned assets.

use super::{
    profile_launch::{self, Deployment, Startup},
    Arguments, Exit, Result,
};
use aw_adapter::attachment::bootstrap;
use aw_contracts::deployment::Availability;
use aw_core::admission::{AdmissionEngine, AdmissionInput};
use aw_exec::{CommandSpec, PackageLeases};
use serde_json::{json, Value};
use std::{
    borrow::Cow,
    collections::BTreeMap,
    fs::{self, DirBuilder, File, OpenOptions},
    io::Write,
    os::{
        fd::AsRawFd,
        unix::{
            fs::{DirBuilderExt, MetadataExt, OpenOptionsExt},
            process::CommandExt,
        },
    },
    path::{Path, PathBuf},
    process::Command,
};

struct Installation {
    directory: File,
    path: PathBuf,
    created_directory: bool,
    created: Vec<(&'static str, File)>,
    retained: bool,
}

impl Installation {
    fn open(path: &Path, python: bool) -> Result<Self> {
        if !path.is_absolute() {
            return Err("startup directory must be absolute".into());
        }
        let path = if python {
            const REQUIRE_VENV: &str =
                "Python setup requires an explicit dedicated venv site-packages directory";
            if path.file_name().and_then(|name| name.to_str()) != Some("site-packages") {
                return Err(REQUIRE_VENV.into());
            }
            let parent = path
                .parent()
                .ok_or("missing virtual environment")?
                .canonicalize()?;
            let canonical = parent.join("site-packages");
            let environment = canonical
                .ancestors()
                .nth(3)
                .ok_or("missing virtual environment")?;
            if !environment.join("pyvenv.cfg").is_file() {
                return Err(REQUIRE_VENV.into());
            }
            Cow::Owned(canonical)
        } else {
            Cow::Borrowed(path)
        };
        let created_directory = match DirBuilder::new().mode(0o700).create(&*path) {
            Ok(()) => true,
            Err(error) if error.kind() == std::io::ErrorKind::AlreadyExists => false,
            Err(error) => return Err(error.into()),
        };
        let directory = OpenOptions::new()
            .read(true)
            .custom_flags(libc::O_DIRECTORY | libc::O_NOFOLLOW)
            .open(&*path)?;
        let metadata = directory.metadata()?;
        if metadata.uid() != unsafe { libc::geteuid() } || metadata.mode() & 0o022 != 0 {
            return Err(
                "startup directory must be owned by the current user and not group/world writable"
                    .into(),
            );
        }
        Ok(Self {
            directory,
            path: path.canonicalize()?,
            created_directory,
            created: Vec::new(),
            retained: false,
        })
    }

    fn pinned(&self, name: &str) -> PathBuf {
        PathBuf::from(format!("/proc/self/fd/{}", self.directory.as_raw_fd())).join(name)
    }

    fn write(&mut self, name: &'static str, bytes: &[u8]) -> Result<PathBuf> {
        self.write_mode(name, bytes, 0o600)
    }

    fn write_mode(&mut self, name: &'static str, bytes: &[u8], mode: u32) -> Result<PathBuf> {
        let mut file = OpenOptions::new()
            .write(true)
            .create_new(true)
            .mode(mode)
            .custom_flags(libc::O_NOFOLLOW)
            .open(self.pinned(name))?;
        let result = file.write_all(bytes).and_then(|()| file.sync_all());
        // Keep the inode alive until cleanup so a replacement cannot reuse its number.
        self.created.push((name, file));
        result?;
        Ok(self.path.join(name))
    }

    fn record_fallback(&mut self, error: &(dyn std::error::Error + 'static)) {
        // Keep the diagnostic with the startup files. A blocked application
        // stderr or a failed diagnostic write must not prevent native exec.
        if let Some(failure) = error.downcast_ref::<profile_launch::CleanupUnconfirmed>() {
            let _ = self.write("service-cleanup-unconfirmed", failure.0.as_bytes());
        }
    }

    fn take_owned(&self, name: &str, file: &File) -> Result<tempfile::TempPath> {
        let owned = file.metadata()?;
        let path = self.pinned(name);
        // Move the actual entry out of the shared name before deciding whether to unlink it.
        let mut staged = tempfile::NamedTempFile::new_in(self.pinned(""))?.into_temp_path();
        fs::rename(&path, &staged)?;
        staged.disable_cleanup(true);
        if fs::symlink_metadata(&staged)
            .is_ok_and(|entry| entry.dev() == owned.dev() && entry.ino() == owned.ino())
        {
            return Ok(staged);
        }
        // A replacement belongs to another writer. Never overwrite a second replacement.
        if let Err(error) = staged.persist_noclobber(&path) {
            let saved = self
                .path
                .join(error.path.file_name().ok_or("missing recovery filename")?);
            return Err(format!(
                "Could not restore {name} ({}). Review the file at {}",
                error.error,
                saved.display()
            )
            .into());
        }
        Err(format!("{name} changed during cleanup. The replacement was restored").into())
    }

    fn publish(mut self, guidance: &Value) -> Result<Exit> {
        self.verify()?;
        let mut output = std::io::stdout().lock();
        serde_json::to_writer(&mut output, guidance)?;
        writeln!(output)?;
        output.flush()?;
        self.retained = true;
        Ok(Exit::Code(0))
    }

    fn verify(&self) -> Result<()> {
        let pinned = self.directory.metadata()?;
        let current = fs::symlink_metadata(&self.path)?;
        if pinned.dev() != current.dev() || pinned.ino() != current.ino() || !current.is_dir() {
            return Err("startup directory changed during installation".into());
        }
        self.directory.sync_all()?;
        Ok(())
    }
}

impl Drop for Installation {
    fn drop(&mut self) {
        if self.retained {
            return;
        }
        for (name, file) in self.created.iter().rev() {
            let cleanup = self
                .take_owned(name, file)
                .and_then(|staged| Ok(staged.close()?));
            if let Err(error) = cleanup {
                let _ = writeln!(std::io::stderr(), "aw: cleanup of {name} failed ({error})");
            }
        }
        if self.created_directory {
            let _ = fs::remove_dir(&self.path);
        }
    }
}

fn selected_path(args: &Arguments, flag: &str) -> Result<PathBuf> {
    let path = Path::new(args.required(flag)?);
    if !path.is_absolute() {
        return Err(format!("{flag} must be absolute").into());
    }
    Ok(path.canonicalize()?)
}

fn load(args: &Arguments, target: &str) -> Result<(PathBuf, Vec<u8>, AdmissionInput)> {
    let configuration = Path::new(args.required("--config")?).canonicalize()?;
    let bytes = super::state_paths::launch_at(args, &configuration)?;
    let input = AdmissionEngine::new()?.load(&bytes, target)?;
    Ok((configuration, bytes, input))
}

fn prepare_profiles(
    args: &Arguments,
    input: AdmissionInput,
    permission_mask: u32,
) -> Result<(Installation, Deployment)> {
    let requirements =
        aw_config::requirements::project(input.configuration(), args.required("--agent")?)?;
    let availability = aw_core::descriptor::availability(&requirements, true);
    let deployment = profile_launch::compile(input, availability)?;
    let installation = Installation::open(Path::new(args.required("--directory")?), false)?;
    if installation.directory.metadata()?.mode() & permission_mask != 0o700 {
        return Err("instrumentation startup directory must be private (0700)".into());
    }
    Ok((installation, deployment))
}

pub(super) fn exec(args: &Arguments) -> Result<Exit> {
    args.check(&["--config", "--agent", "--binding", "--directory"], true)?;
    let target = args.required("--agent")?;
    let (configuration, bytes, input) = load(args, target)?;
    if input.profiles().is_empty() {
        return Err("aw instance exec requires an SDK target with instrumentation profiles".into());
    }
    let agent = &input.configuration().as_value()["spec"]["agents"][target];
    let argv: Vec<String> = serde_json::from_value(agent["argv"].clone())?;
    let (program, configured) = argv.split_first().ok_or("Agent argv missing")?;
    let (executable, _core_package_leases) = super::lease_executable()?;
    let mut command = CommandSpec {
        program: program.into(),
        args: configured
            .iter()
            .chain(&args.native)
            .map(Into::into)
            .collect(),
        cwd: std::env::current_dir()?,
        environment: std::env::vars_os().collect(),
    };
    let _leases = PackageLeases::acquire([&mut command])?;
    let (mut installation, deployment) = prepare_profiles(args, input, 0o7777)?;
    let (runtime, files) = deployment.files(&bytes, Startup::Direct, |name, bytes| {
        installation.write_mode(name, bytes, 0o400)
    })?;
    profile_launch::check_direct_preload(runtime, &command)?;
    let snapshot = files.first().ok_or("missing profile configuration")?;
    let online = match deployment.direct_service(&executable, &configuration, &bytes, snapshot) {
        Ok(()) => true,
        Err(error) if deployment.descriptor.availability() == Availability::NativeFallback => {
            installation.record_fallback(error.as_ref());
            false
        }
        Err(error) => return Err(format!("required AW service unavailable: {error}").into()),
    };
    let mut application = Command::new(command.program);
    application.arg0(program).args(command.args);
    // A failed startup can leave an unusable socket path (e.g. ENOTDIR).
    // Retrying it in the preload can abort even a best-effort application.
    if online {
        let bootstrap = files.last().ok_or("missing profile bootstrap")?;
        application.envs(profile_launch::environment(
            runtime,
            bootstrap,
            &command.environment,
        )?);
    }
    installation.verify()?;
    // Successful exec skips Drop and retains the assets. A failed exec rolls them back.
    let error = application.exec();
    Err(format!("could not execute {program}: {error}").into())
}

pub(super) fn setup(args: &Arguments) -> Result<Exit> {
    args.check(
        &[
            "--config",
            "--agent",
            "--binding",
            "--directory",
            "--remove",
            "--native-settings",
            "--native-profile",
            "--native-state-dir",
        ],
        false,
    )?;
    let target = args.required("--agent")?;
    let (configuration, bytes, input) = load(args, target)?;
    let config = input.configuration();
    let name = config.as_value()["spec"]["agents"][target]["adapter"]
        .as_str()
        .ok_or("configured Agent target not found")?;
    if name == "qoder" {
        return qoder(args, &configuration, config.as_value(), target);
    }
    if args.flags.contains_key("--remove") {
        return Err("startup removal is available for Qoder only".into());
    }
    if !input.profiles().is_empty() {
        args.check(&["--config", "--agent", "--binding", "--directory"], false)?;
        let (mut installation, deployment) = prepare_profiles(args, input, 0o777)?;
        let (runtime, files) = deployment.files(&bytes, Startup::Cooperative, |name, bytes| {
            installation.write_mode(name, bytes, 0o400)
        })?;
        let guidance = profile_launch::guidance(runtime, files)?;
        return installation.publish(&guidance);
    }
    let asset = aw_adapter::startup::asset(name)?;
    let mut descriptor = json!({"binary":std::env::current_exe()?.canonicalize()?,
        "config":configuration,"agent":target});
    match name {
        "openclaw" => {
            if args.flags.contains_key("--native-profile") {
                return Err("OpenClaw setup does not accept --native-profile".into());
            }
            descriptor["settings"] = json!(selected_path(args, "--native-settings")?);
            descriptor["state_dir"] = json!(selected_path(args, "--native-state-dir")?);
        }
        "hermes" => {
            if args.flags.contains_key("--native-settings")
                || args.flags.contains_key("--native-state-dir")
            {
                return Err("Hermes setup accepts only --native-profile".into());
            }
            descriptor["profile"] = json!(selected_path(args, "--native-profile")?);
        }
        _ => {
            if args.flags.keys().any(|key| key.starts_with("--native-")) {
                return Err("QwenPaw setup retains its native profile arguments".into());
            }
        }
    }
    let mut installation =
        Installation::open(Path::new(args.required("--directory")?), asset.python)?;
    let descriptor = installation.write(
        "aw-native-bootstrap.json",
        &serde_json::to_vec(&descriptor)?,
    )?;
    let startup = installation.write(asset.filename, asset.bytes)?;
    let mut files = vec![descriptor.clone(), startup.clone()];
    let mut environment: BTreeMap<String, Value> =
        BTreeMap::from([("AW_INSTANCE_BOOTSTRAP".into(), json!(descriptor))]);
    if asset.python {
        files.push(installation.write(
            "aw-native-bootstrap.pth",
            b"import aw_native_startup; aw_native_startup.install()\n",
        )?);
    } else {
        let current = std::env::var("NODE_OPTIONS").unwrap_or_default();
        let import = serde_json::to_string(startup.to_str().ok_or("startup path must be UTF-8")?)?;
        environment.insert(
            "NODE_OPTIONS".into(),
            json!(format!("{current} --import={import}").trim()),
        );
    }
    installation.publish(&json!({"environment":environment,"files":files}))
}

fn qoder(args: &Arguments, configuration: &Path, config: &Value, target: &str) -> Result<Exit> {
    if args.flags.keys().any(|key| key.starts_with("--native-")) {
        return Err(
            "Qoder startup uses HOME/.qoder/settings.json; native overrides are unsupported".into(),
        );
    }
    let mut installation = Installation::open(Path::new(args.required("--directory")?), false)?;
    if installation.directory.metadata()?.mode() & 0o077 != 0 {
        return Err("Qoder startup directory must be private (0700)".into());
    }
    // Serialize setup and removal while the descriptor name can change.
    installation.directory.try_lock()?;
    let path = installation.path.join("aw-native-bootstrap.json");
    if args.flags.contains_key("--remove") {
        let (file, descriptor) = super::qoder_bootstrap::descriptor(&path)?;
        if descriptor["config"] != json!(configuration) || descriptor["agent"] != target {
            return Err(
                "startup installation does not match the selected configuration and target".into(),
            );
        }
        super::qoder_bootstrap::recover(&installation.path)?;
        let settings = Path::new(
            descriptor["settings"]
                .as_str()
                .ok_or("startup settings missing")?,
        );
        bootstrap::remove(settings, &descriptor["groups"])?;
        installation
            .take_owned("aw-native-bootstrap.json", &file)?
            .close()?;
        installation.retained = true;
        println!("{}", json!({"removed":true,"settings":settings}));
        return Ok(Exit::Code(0));
    }
    let home = PathBuf::from(std::env::var_os("HOME").ok_or("HOME missing")?);
    let profile = home.join(".qoder");
    let metadata = fs::symlink_metadata(&profile)?;
    if !metadata.is_dir()
        || metadata.uid() != unsafe { libc::geteuid() }
        || metadata.mode() & 0o077 != 0
        || profile.canonicalize()? != profile
    {
        return Err(
            "Qoder startup requires a canonical private HOME/.qoder directory (0700)".into(),
        );
    }
    let settings = profile.join("settings.json");
    let policy_binding = args
        .flags
        .get("--binding")
        .map(|path| Path::new(path).canonicalize())
        .transpose()?;
    let executable = std::env::current_exe()?.canonicalize()?;
    let groups = bootstrap::groups(
        &executable,
        &path,
        config["spec"]["agents"][target]["qoder"]["sequential"].as_bool(),
    )?;
    bootstrap::check_install(&settings, &groups)?;
    installation.write("aw-native-bootstrap.json", &serde_json::to_vec(&json!({
        "binary":executable,"config":configuration,"agent":target,"settings":settings,"groups":groups,
        "policy_binding":policy_binding
    }))?)?;
    if let Err(error) = bootstrap::install(&settings, &groups) {
        return install_failure(&mut installation, &settings, &groups, error);
    }
    let result = (|| -> Result<()> {
        installation.verify()?;
        let mut output = std::io::stdout().lock();
        serde_json::to_writer(
            &mut output,
            &json!({"environment":{},"files":[path],"settings":settings}),
        )?;
        writeln!(output)?;
        output.flush()?;
        Ok(())
    })();
    if let Err(error) = result {
        if let Err(rollback) = bootstrap::remove(&settings, &groups) {
            return publication_failure(
                &mut installation,
                &settings,
                &groups,
                format!("{error}. Hook rollback failed: {rollback}"),
            );
        }
        return Err(error);
    }
    installation.retained = true;
    Ok(Exit::Code(0))
}

fn install_failure(
    installation: &mut Installation,
    settings: &Path,
    groups: &Value,
    error: aw_adapter::Error,
) -> Result<Exit> {
    match error {
        aw_adapter::Error::AfterPublication(cause) => {
            publication_failure(installation, settings, groups, cause)
        }
        other => Err(other.into()),
    }
}

fn publication_failure(
    installation: &mut Installation,
    settings: &Path,
    groups: &Value,
    error: impl std::fmt::Display,
) -> Result<Exit> {
    // An exchange can succeed before a directory sync or concurrent-write check fails.
    if matches!(
        bootstrap::references_descriptor(settings, groups),
        Ok(false)
    ) {
        return Err(error.to_string().into());
    }
    installation.retained = true;
    Err(format!(
        "{error}. Native hooks may remain in {}. Kept {}. Review the settings and run `aw instance setup --remove` with the same setup arguments.",
        settings.display(),
        installation.path.join("aw-native-bootstrap.json").display()
    )
    .into())
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::os::unix::fs::{symlink, PermissionsExt};

    #[test]
    fn restored_settings_do_not_adopt_the_new_descriptor_on_create_conflict() {
        let root = tempfile::tempdir().unwrap();
        let settings = root.path().join("settings.json");
        let mut installation = Installation::open(&root.path().join("startup"), false).unwrap();
        let path = installation.path.join("aw-native-bootstrap.json");
        let groups = bootstrap::groups(Path::new("/aw"), &path, None).unwrap();
        bootstrap::check_install(&settings, &groups).unwrap();
        installation
            .write("aw-native-bootstrap.json", br#"{"config":"second.yaml"}"#)
            .unwrap();

        // Both Qoder installers use the same no-clobber settings transaction.
        let create = aw_adapter::attachment::Registration::Qoder {
            settings: settings.clone(),
            created: true,
            groups: groups.clone(),
            confirmation: root.path().join("confirm.json"),
            token: String::new(),
            ready: root.path().join("ready.json"),
        };
        let restored = serde_json::to_vec(&groups).unwrap();
        fs::write(&settings, &restored).unwrap();
        let error = create.install().unwrap_err();
        assert!(
            matches!(&error, aw_adapter::Error::Io(e) if e.kind() == std::io::ErrorKind::AlreadyExists)
        );
        assert!(install_failure(&mut installation, &settings, &groups, error).is_err());
        drop(installation);
        assert!(!path.exists());
        assert_eq!(fs::read(settings).unwrap(), restored);
    }

    #[test]
    fn failed_publication_keeps_the_descriptor_when_settings_cannot_be_checked() {
        let root = tempfile::tempdir().unwrap();
        let settings = root.path().join("settings.json");
        let mut installation = Installation::open(&root.path().join("startup"), false).unwrap();
        let path = installation
            .write("aw-native-bootstrap.json", b"{}")
            .unwrap();
        symlink(root.path().join("missing"), &settings).unwrap();
        let groups = bootstrap::groups(Path::new("/aw"), &path, None).unwrap();
        let failure = aw_adapter::Error::AfterPublication(Box::new("sync failed".into()));
        let error = install_failure(&mut installation, &settings, &groups, failure)
            .err()
            .unwrap()
            .to_string();
        drop(installation);
        assert!(path.is_file());
        assert!(error.contains("sync failed"));
        assert!(error.contains("aw instance setup --remove"));
    }

    #[test]
    fn replacement_after_the_identity_check_survives_unlink() {
        let root = tempfile::tempdir().unwrap();
        let mut installation = Installation::open(&root.path().join("startup"), false).unwrap();
        let path = installation
            .write("aw-native-bootstrap.json", b"original")
            .unwrap();
        let (name, file) = installation.created.pop().unwrap();
        let staged = installation.take_owned(name, &file).unwrap();
        fs::write(&path, b"replacement").unwrap();
        staged.close().unwrap();
        assert_eq!(fs::read(path).unwrap(), b"replacement");
    }

    #[test]
    fn cleanup_restores_a_replacement_descriptor_without_changing_its_inode() {
        let root = tempfile::tempdir().unwrap();
        let mut installation = Installation::open(&root.path().join("startup"), false).unwrap();
        let path = installation
            .write("aw-native-bootstrap.json", b"original")
            .unwrap();
        let replacement = root.path().join("replacement");
        fs::write(&replacement, b"new descriptor").unwrap();
        let inode = fs::metadata(&replacement).unwrap().ino();
        fs::rename(replacement, &path).unwrap();
        drop(installation);
        assert_eq!(fs::metadata(&path).unwrap().ino(), inode);
        assert_eq!(fs::read(path).unwrap(), b"new descriptor");
    }

    #[test]
    fn installation_preserves_existing_files_and_rolls_back_only_owned_assets() {
        let root = tempfile::tempdir().unwrap();
        let site = root.path().join("site");
        DirBuilder::new().mode(0o700).create(&site).unwrap();
        fs::write(site.join("sitecustomize.py"), "user configuration").unwrap();
        fs::write(site.join("aw-native-bootstrap.pth"), "existing startup").unwrap();
        {
            let mut installation = Installation::open(&site, false).unwrap();
            installation
                .write("aw-native-bootstrap.json", b"{}")
                .unwrap();
            installation.write("aw_native_startup.py", b"pass").unwrap();
            assert!(installation
                .write("aw-native-bootstrap.pth", b"replacement")
                .is_err());
        }
        assert_eq!(
            fs::read_to_string(site.join("sitecustomize.py")).unwrap(),
            "user configuration"
        );
        assert_eq!(
            fs::read_to_string(site.join("aw-native-bootstrap.pth")).unwrap(),
            "existing startup"
        );
        assert!(!site.join("aw-native-bootstrap.json").exists());
        assert!(!site.join("aw_native_startup.py").exists());
    }

    #[test]
    fn setup_rejects_unsafe_directory_links_and_global_python_locations() {
        let root = tempfile::tempdir().unwrap();
        let unsafe_directory = root.path().join("unsafe");
        fs::create_dir(&unsafe_directory).unwrap();
        fs::set_permissions(&unsafe_directory, fs::Permissions::from_mode(0o777)).unwrap();
        assert!(Installation::open(&unsafe_directory, false).is_err());
        let link = root.path().join("link");
        symlink(root.path(), &link).unwrap();
        assert!(Installation::open(&link, false).is_err());
        assert!(Installation::open(&root.path().join("site-packages"), true).is_err());
        assert!(!root.path().join("site-packages").exists());
    }

    #[test]
    fn only_unconfirmed_cleanup_leaves_a_native_fallback_diagnostic() {
        let root = tempfile::tempdir().unwrap();
        let mut installation = Installation::open(&root.path().join("startup"), false).unwrap();
        let diagnostic = installation.path.join("service-cleanup-unconfirmed");
        installation.record_fallback(&std::io::Error::other("unavailable"));
        assert!(!diagnostic.exists());
        installation.record_fallback(&profile_launch::CleanupUnconfirmed("unconfirmed".into()));
        assert_eq!(fs::read_to_string(diagnostic).unwrap(), "unconfirmed");
    }

    #[test]
    fn startup_writes_private_files_without_replacing_native_configuration() {
        let root = tempfile::tempdir().unwrap();
        let path = root.path().join("startup");
        let mut installation = Installation::open(&path, false).unwrap();
        let file = installation
            .write("aw-native-bootstrap.json", b"{}")
            .unwrap();
        assert_eq!(fs::metadata(file).unwrap().mode() & 0o777, 0o600);
        installation.verify().unwrap();
        drop(installation);
        assert!(!path.exists());
    }

    #[test]
    fn python_setup_rejects_parent_traversal_and_intermediate_symlink_escape() {
        let root = tempfile::tempdir().unwrap();
        let venv = root.path().join("venv");
        let venv_site = venv.join("lib/python3.12/site-packages");
        fs::create_dir_all(&venv_site).unwrap();
        fs::set_permissions(&venv_site, fs::Permissions::from_mode(0o700)).unwrap();
        fs::write(venv.join("pyvenv.cfg"), "home = /fixture/python\n").unwrap();

        let outside = root.path().join("outside");
        let outside_site = outside.join("site-packages");
        fs::create_dir_all(&outside_site).unwrap();
        fs::set_permissions(&outside_site, fs::Permissions::from_mode(0o700)).unwrap();

        // Parent traversal out of a valid venv into an unrelated directory.
        let traversed = venv_site.join("../../../../outside/site-packages");
        assert!(Installation::open(&traversed, true).is_err());

        // Intermediate symlink escaping the venv before the final site-packages component.
        let outside_python = outside.join("python3.12");
        fs::create_dir_all(&outside_python).unwrap();
        let symlink_lib = venv.join("symlink_lib");
        symlink(&outside, &symlink_lib).unwrap();
        let escaped = symlink_lib.join("python3.12/site-packages");
        assert!(Installation::open(&escaped, true).is_err());
        assert!(!outside_python.join("site-packages").exists());

        // Internal venv symlink (e.g. lib64 -> lib) remains confined to the venv.
        let lib64 = venv.join("lib64");
        symlink(venv.join("lib"), &lib64).unwrap();
        let internal = lib64.join("python3.12/site-packages");
        assert!(Installation::open(&internal, true).is_ok());
    }
}
