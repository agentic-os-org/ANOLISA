//! Installs the existing ws-ckpt Skill on input submission.

use std::{
    collections::BTreeMap,
    ffi::CString,
    fs::{self, File, OpenOptions},
    io::{self, Read},
    os::{
        fd::AsRawFd,
        unix::{ffi::OsStrExt, fs::OpenOptionsExt},
    },
    path::{Component, Path, PathBuf},
};

use serde::Deserialize;
use serde_json::Value;

use super::Result;

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Config {
    #[serde(default)]
    skills: BTreeMap<String, Installation>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub(super) struct Installation {
    source: PathBuf,
    destination: PathBuf,
}

pub(super) fn configured(config: &Value) -> Result<BTreeMap<String, Installation>> {
    let Config { skills } = Config::deserialize(config)?;
    for (target, install) in &skills {
        if target.is_empty()
            || !install.source.is_absolute()
            || !valid_destination(&install.destination)
        {
            return Err(format!("invalid Skill paths for AW target {target:?}").into());
        }
    }
    Ok(skills)
}

impl Installation {
    pub(super) fn apply(&self, cwd: &Path) -> Result<bool> {
        let parent = project_parent(cwd, &self.destination)?;
        install(&self.source, &parent, &cwd.join(&self.destination))
    }
}

fn valid_destination(relative: &Path) -> bool {
    relative.components().count() >= 2
        && relative
            .components()
            .all(|part| matches!(part, Component::Normal(_)))
}

fn directory_handle(path: &Path, flags: i32) -> io::Result<File> {
    OpenOptions::new()
        .read(true)
        .custom_flags(libc::O_PATH | libc::O_DIRECTORY | flags)
        .open(path)
}

fn descriptor_path(file: &File) -> PathBuf {
    // Keep using the opened object even if its original name has changed.
    Path::new("/proc/self/fd").join(file.as_raw_fd().to_string())
}

fn project_parent(project: &Path, relative: &Path) -> Result<File> {
    if !valid_destination(relative) {
        return Err(
            "Skill destination must be a relative project path without parent components".into(),
        );
    }
    let mut parts = relative.components();
    parts.next_back();
    let mut directory = directory_handle(project, 0)?;
    let mut display = project.to_owned();
    for part in parts {
        display.push(part.as_os_str());
        let child = descriptor_path(&directory).join(part.as_os_str());
        match fs::create_dir(&child) {
            Ok(()) => {}
            Err(error) if error.kind() == io::ErrorKind::AlreadyExists => {}
            Err(error) => return Err(error.into()),
        }
        directory = directory_handle(&child, libc::O_NOFOLLOW).map_err(|error| {
            format!(
                "Skill destination needs a directory at {}: {error}",
                display.display()
            )
        })?;
    }
    Ok(directory)
}

fn install(source: &Path, parent: &File, display: &Path) -> Result<bool> {
    let name = display.file_name().ok_or("Skill destination has no name")?;
    let parent_path = descriptor_path(parent);
    let destination = parent_path.join(name);
    match fs::symlink_metadata(&destination) {
        Ok(_) => {
            check_existing(source, &destination, display)?;
            return Ok(false);
        }
        Err(error) if error.kind() == io::ErrorKind::NotFound => {}
        Err(error) => return Err(error.into()),
    }
    if !fs::symlink_metadata(source)?.is_dir()
        || !fs::symlink_metadata(source.join("SKILL.md"))?.is_file()
    {
        return Err("Skill source must contain a regular SKILL.md".into());
    }
    let staging = tempfile::Builder::new()
        .prefix(".aw-skill-")
        .tempdir_in(&parent_path)?;
    let staged_directory = directory_handle(staging.path(), libc::O_NOFOLLOW)?;
    copy_tree(source, &descriptor_path(&staged_directory))?;
    let staging_name = staging
        .path()
        .file_name()
        .ok_or("Skill staging directory has no name")?;
    let from = CString::new(staging_name.as_bytes())?;
    let to = CString::new(name.as_bytes())?;
    let fd = parent.as_raw_fd();
    // SAFETY: parent and both C strings stay live. Publishing relative to parent
    // pins the destination and RENAME_NOREPLACE preserves concurrent installs.
    if unsafe { libc::renameat2(fd, from.as_ptr(), fd, to.as_ptr(), libc::RENAME_NOREPLACE) } != 0 {
        let error = io::Error::last_os_error();
        if error.kind() != io::ErrorKind::AlreadyExists {
            return Err(error.into());
        }
        check_existing(source, &destination, display)?;
        return Ok(false);
    }
    // After renaming, the temporary name no longer belongs to this install.
    let _ = staging.keep();
    Ok(true)
}

fn existing_directory(path: &Path, display: &Path) -> Result<File> {
    directory_handle(path, libc::O_NOFOLLOW).map_err(|error| {
        format!(
            "existing Skill requires directory {}: {error}",
            display.display()
        )
        .into()
    })
}

fn check_existing(source: &Path, destination: &Path, display: &Path) -> Result<()> {
    let directory = existing_directory(destination, display)?;
    let manifest_path = descriptor_path(&directory).join("SKILL.md");
    let manifest_display = display.join("SKILL.md");
    let manifest = OpenOptions::new()
        .read(true)
        .custom_flags(libc::O_PATH | libc::O_NOFOLLOW)
        .open(manifest_path)
        .map_err(|error| {
            format!(
                "existing Skill requires regular file {}: {error}",
                manifest_display.display()
            )
        })?;
    if !manifest.metadata()?.is_file() {
        return Err(format!(
            "existing Skill requires regular file {}",
            manifest_display.display()
        )
        .into());
    }
    if !same_manifest(
        File::open(descriptor_path(&manifest))?,
        File::open(source.join("SKILL.md"))?,
    )? {
        return Ok(());
    }
    let scripts = source.join("scripts");
    if scripts.try_exists()? {
        check_scripts(
            &scripts,
            &descriptor_path(&directory).join("scripts"),
            &display.join("scripts"),
        )?;
    }
    Ok(())
}

fn same_manifest(mut installed: File, mut bundled: File) -> io::Result<bool> {
    let length = bundled.metadata()?.len();
    if installed.metadata()?.len() != length {
        return Ok(false);
    }
    let mut left = [0; 8192];
    let mut right = [0; 8192];
    let mut remaining = length;
    while remaining > 0 {
        let count = remaining.min(left.len() as u64) as usize;
        installed.read_exact(&mut left[..count])?;
        bundled.read_exact(&mut right[..count])?;
        if left[..count] != right[..count] {
            return Ok(false);
        }
        remaining -= count as u64;
    }
    Ok(installed.metadata()?.len() == length && bundled.metadata()?.len() == length)
}

fn check_scripts(source: &Path, destination: &Path, display: &Path) -> Result<()> {
    let directory = existing_directory(destination, display)?;
    let anchored = descriptor_path(&directory);
    for entry in fs::read_dir(source)? {
        let entry = entry?;
        let name = entry.file_name();
        let target = anchored.join(&name);
        let display = display.join(name);
        if entry.file_type()?.is_dir() {
            check_scripts(&entry.path(), &target, &display)?;
        } else {
            let metadata = fs::symlink_metadata(&target).map_err(|error| {
                format!(
                    "existing Skill requires regular file {}: {error}",
                    display.display()
                )
            })?;
            if !metadata.is_file() {
                return Err(
                    format!("existing Skill requires regular file {}", display.display()).into(),
                );
            }
        }
    }
    Ok(())
}

fn copy_tree(source: &Path, destination: &Path) -> io::Result<()> {
    for entry in fs::read_dir(source)? {
        let entry = entry?;
        let target = destination.join(entry.file_name());
        let kind = entry.file_type()?;
        if kind.is_dir() {
            fs::create_dir(&target)?;
            copy_tree(&entry.path(), &target)?;
        } else if kind.is_file() {
            fs::copy(entry.path(), target)?;
        } else {
            return Err(io::Error::new(
                io::ErrorKind::InvalidData,
                "Skill source contains a symbolic link or special file",
            ));
        }
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::{
        io::{Seek, SeekFrom, Write},
        os::unix::fs::symlink,
    };

    #[test]
    fn checks_reused_skill_without_replacing_user_files() -> Result<()> {
        let root = tempfile::tempdir()?;
        let source = root.path().join("source");
        let relative = PathBuf::from("skills/ws-ckpt");
        let destination = root.path().join(&relative);
        fs::create_dir_all(source.join("scripts"))?;
        fs::write(source.join("SKILL.md"), "default")?;
        fs::write(source.join("scripts/control.py"), "source control script")?;
        fs::create_dir_all(&destination)?;
        let installation = Installation {
            source,
            destination: relative,
        };

        let manifest = destination.join("SKILL.md");
        let error = installation.apply(root.path()).unwrap_err().to_string();
        assert!(error.contains(manifest.to_str().unwrap()));
        symlink(installation.source.join("SKILL.md"), &manifest)?;
        assert!(installation.apply(root.path()).is_err());
        fs::remove_file(&manifest)?;

        fs::write(&manifest, "default")?;
        fs::create_dir(destination.join("scripts"))?;
        let script = destination.join("scripts/control.py");
        let error = installation.apply(root.path()).unwrap_err().to_string();
        assert!(error.contains(script.to_str().unwrap()));
        assert!(!script.exists());

        fs::write(&script, "user control script")?;
        assert!(!installation.apply(root.path())?);
        assert_eq!(fs::read_to_string(&script)?, "user control script");

        fs::remove_file(script)?;
        fs::write(&manifest, "custom Skill")?;
        assert!(!installation.apply(root.path())?);
        assert_eq!(fs::read_to_string(&manifest)?, "custom Skill");

        let large = OpenOptions::new().write(true).open(&manifest)?;
        large.set_len(96 * 1024 * 1024)?;
        assert!(!installation.apply(root.path())?);
        assert_eq!(large.metadata()?.len(), 96 * 1024 * 1024);
        Ok(())
    }

    #[test]
    fn compares_equal_length_manifests_across_chunks() -> Result<()> {
        let root = tempfile::tempdir()?;
        let installed = root.path().join("installed");
        let bundled = root.path().join("bundled");
        let content = [b'a'; 8193];
        fs::write(&installed, content)?;
        fs::write(&bundled, content)?;
        assert!(same_manifest(
            File::open(&installed)?,
            File::open(&bundled)?
        )?);

        let mut changed = OpenOptions::new().write(true).open(&installed)?;
        changed.seek(SeekFrom::End(-1))?;
        changed.write_all(b"b")?;
        assert!(!same_manifest(
            File::open(&installed)?,
            File::open(&bundled)?
        )?);
        Ok(())
    }

    #[test]
    fn replacing_checked_parent_keeps_publication_in_the_open_directory() -> Result<()> {
        for use_symlink in [false, true] {
            let root = tempfile::tempdir()?;
            let project = root.path().join("project");
            let source = root.path().join("source");
            let outside = root.path().join("outside");
            fs::create_dir(&project)?;
            fs::create_dir(&source)?;
            fs::create_dir(&outside)?;
            fs::write(source.join("SKILL.md"), "default")?;

            let relative = Path::new("agent/skills/ws-ckpt");
            let parent = project_parent(&project, relative)?;
            let parent_path = project.join("agent/skills");
            let opened = project.join("saved-skills");
            fs::rename(&parent_path, &opened)?;
            if use_symlink {
                symlink(&outside, &parent_path)?;
                assert!(project_parent(&project, relative).is_err());
            } else {
                fs::create_dir(&parent_path)?;
            }

            assert!(install(&source, &parent, &project.join(relative))?);
            assert_eq!(
                fs::read_to_string(opened.join("ws-ckpt/SKILL.md"))?,
                "default"
            );
            assert_eq!(fs::read_dir(&opened)?.count(), 1);
            assert_eq!(fs::read_dir(&parent_path)?.count(), 0);
            assert_eq!(fs::read_dir(&outside)?.count(), 0);
        }
        Ok(())
    }

    #[test]
    fn skill_can_install_through_a_project_alias() -> Result<()> {
        let root = tempfile::tempdir()?;
        let source = root.path().join("source");
        let project = root.path().join("project");
        let alias = root.path().join("alias");
        fs::create_dir(&source)?;
        fs::write(source.join("SKILL.md"), "default")?;
        fs::create_dir(&project)?;
        symlink(&project, &alias)?;
        let installation = Installation {
            source,
            destination: "skills/ws-ckpt".into(),
        };
        assert!(installation.apply(&alias)?);
        assert!(!installation.apply(&project)?);
        assert_eq!(
            fs::read_to_string(project.join("skills/ws-ckpt/SKILL.md"))?,
            "default"
        );
        Ok(())
    }
}
