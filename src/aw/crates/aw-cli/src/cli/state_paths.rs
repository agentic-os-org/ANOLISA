//! Protect launch inputs before the service can append logs or replace staged sockets.

use super::{Arguments, Result};
use crate::configuration;
use aw_config::service_paths;
use aw_service::launch_service::config_revision;
use std::{
    env, fs,
    io::ErrorKind,
    os::unix::fs::MetadataExt,
    path::{Component, Path, PathBuf},
};

pub(super) fn launch(args: &Arguments) -> Result<Vec<u8>> {
    launch_at(args, Path::new(args.required("--config")?))
}

// Native setup and preparation use the canonical policy path for binding lookup.
// Keep the supplied entry as well, since socket publication can unlink a symlink.
pub(super) fn launch_at(args: &Arguments, config: &Path) -> Result<Vec<u8>> {
    let binding = args.flags.get("--binding").map(Path::new);
    let loaded = configuration::load(config, binding)?;
    checked_launch(args, config, loaded)
}

fn checked_launch(
    args: &Arguments,
    config: &Path,
    loaded: configuration::Loaded,
) -> Result<Vec<u8>> {
    if !args.flags.contains_key("--remove") {
        let state = launch_state(&aw_config::parse_value(&loaded.bytes)?, &loaded.bytes)?;
        check_inputs(args, config, &loaded, &state, false)?;
    }
    Ok(loaded.bytes)
}

pub(crate) fn serve(args: &Arguments, state: &Path) -> Result<Vec<u8>> {
    let config = Path::new(args.required("--config")?);
    let loaded = configuration::load(config, args.flags.get("--binding").map(Path::new))?;
    check_inputs(args, config, &loaded, state, true)?;
    Ok(loaded.bytes)
}

pub(super) fn sdk(args: &Arguments, config: &Path) -> Result<Vec<u8>> {
    let bytes = super::read_file(config, aw_config::MAX_DOCUMENT_BYTES)?;
    // A live SDK connection reports revision mismatches even for malformed edits.
    // Invalid legacy paths cannot start a service. Leave their errors to discovery.
    if let Ok(document) = aw_config::parse_value(&bytes) {
        if document["apiVersion"] == "aw/v1alpha2" || args.flags.contains_key("--binding") {
            let loaded = configuration::from_bytes(
                config,
                bytes,
                args.flags.get("--binding").map(Path::new),
            )?;
            return checked_launch(args, config, loaded);
        }
        if let Ok(state) = launch_state(&document, &bytes) {
            check_input("--config", config, &state, &resolve_state(&state)?, None)?;
        }
    }
    Ok(bytes)
}

fn launch_state(document: &serde_json::Value, bytes: &[u8]) -> Result<PathBuf> {
    let daemon = &document["spec"]["daemon"];
    let field = |name: &str| daemon[name].as_str().ok_or("daemon_path_invalid");
    let state = field("state_dir")?;
    let endpoint = field("endpoint")?;
    if (state, endpoint) == ("auto", "auto") {
        // Offline setup must not require a live, private runtime directory.
        let root = env::var_os("XDG_RUNTIME_DIR")
            .map(PathBuf::from)
            .filter(|path| path.is_absolute())
            .map(|runtime| runtime.join("aw"))
            .unwrap_or_else(|| PathBuf::from(format!("/tmp/aw-{}", uid())));
        return Ok(root.join(&config_revision(bytes)[..24]));
    }
    Ok(service_paths::resolve(Path::new(state), Path::new(endpoint))?.0)
}

fn resolve_state(state: &Path) -> Result<PathBuf> {
    // Resolve the accessible prefix only. Startup owns errors in the remaining
    // path, including symlink loops that can trigger native fallback.
    for ancestor in state.ancestors() {
        if let Ok(base) = ancestor.canonicalize() {
            return Ok(base.join(state.strip_prefix(ancestor)?));
        }
    }
    Ok(state.to_path_buf())
}

fn check_inputs(
    args: &Arguments,
    config: &Path,
    loaded: &configuration::Loaded,
    state: &Path,
    serving: bool,
) -> Result<()> {
    let state = std::path::absolute(state)?;
    let resolved = resolve_state(&state)?;
    let binding = args.flags.get("--binding").map(Path::new);
    let snapshot = (serving && binding.is_none() && loaded.source_sha256.is_none())
        .then_some(loaded.bytes.as_slice());
    check_input(
        "--config",
        Path::new(args.required("--config")?),
        &state,
        &resolved,
        snapshot,
    )?;
    if loaded.source_sha256.is_some() {
        let path = binding.map_or_else(|| aw_config::default_binding(config), Path::to_path_buf);
        check_input("deployment binding", &path, &state, &resolved, None)?;
    }
    Ok(())
}

fn check_input(
    label: &str,
    input: &Path,
    state: &Path,
    resolved: &Path,
    snapshot: Option<&[u8]>,
) -> Result<()> {
    // Linux follows at most 40 symbolic links in one pathname lookup.
    const MAX_SYMLINKS: usize = 40;
    let mut hops = 0;
    let mut current = PathBuf::new();
    let raw_input = std::path::absolute(input)?;
    let mut parts = raw_input.components();
    let mut pending;
    while let Some(part) = parts.next() {
        match part {
            Component::Normal(name) => current.push(name),
            Component::ParentDir => {
                current.pop();
                continue;
            }
            Component::CurDir => continue,
            Component::RootDir | Component::Prefix(_) => {
                current.push(part);
                continue;
            }
        }

        // Publication can unlink any intermediate entry, even if the final
        // target is safe. Only the input itself can obstruct a state ancestor.
        let last = parts.as_path().as_os_str().is_empty();
        if [state, resolved].iter().any(|dir| {
            aw_package::is_reserved_state_entry(&current, dir)
                || (last && dir.starts_with(&current))
        }) {
            if let Some(bytes) = snapshot.filter(|_| last) {
                // The launcher and the snapshot can share a symlinked state ancestor.
                // Require the exact snapshot path both before and after resolution.
                let name = format!("config-{}.yaml", config_revision(bytes));
                if raw_input == state.join(&name) && launcher_snapshot(&current, resolved, &name)? {
                    return Ok(());
                }
            }
            return Err(format!(
                "{label} uses a reserved service state path. Move the file outside the service state directory."
            ).into());
        }

        match fs::symlink_metadata(&current) {
            Ok(meta) if meta.is_symlink() => {
                hops += 1;
                if hops > MAX_SYMLINKS {
                    return Err(std::io::Error::from_raw_os_error(libc::ELOOP).into());
                }
                // A relative target starts in the link's parent. A root
                // component in an absolute target replaces that parent.
                pending = fs::read_link(&current)?.join(parts.as_path());
                current.pop();
                parts = pending.components();
            }
            Ok(_) => {}
            // Anonymous stdin can end at a procfs pipe with no directory entry.
            Err(error) if error.kind() == ErrorKind::NotFound => break,
            Err(error) => return Err(error.into()),
        }
    }
    Ok(())
}

fn launcher_snapshot(path: &Path, state: &Path, name: &str) -> Result<bool> {
    if path != state.join(name) {
        return Ok(false);
    }
    let meta = fs::symlink_metadata(path)?;
    Ok(meta.is_file() && meta.uid() == uid() && meta.mode() & 0o7777 == 0o400 && meta.nlink() == 1)
}

fn uid() -> u32 {
    // SAFETY: geteuid takes no arguments and has no preconditions.
    unsafe { libc::geteuid() }
}
