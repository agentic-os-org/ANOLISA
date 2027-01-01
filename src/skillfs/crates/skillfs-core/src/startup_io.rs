//! Regular files used by SkillFS during startup and configuration checks.

use std::fs::{File, OpenOptions};
use std::io::{self, Write};
use std::os::unix::fs::{MetadataExt, OpenOptionsExt};
use std::path::Path;

fn open_regular(path: &Path, options: &mut OpenOptions, flags: i32) -> io::Result<File> {
    // A path check can race a replacement. Open without waiting for a FIFO
    // peer, then check the actual descriptor even if a peer was present.
    match options.custom_flags(flags | libc::O_NONBLOCK).open(path) {
        Ok(file) if file.metadata()?.is_file() => Ok(file),
        // A FIFO with no reader rejects a nonblocking writer with ENXIO.
        Err(e) if e.raw_os_error() != Some(libc::ENXIO) => Err(e),
        _ => Err(io::Error::new(
            io::ErrorKind::InvalidInput,
            "expected a regular file",
        )),
    }
}

fn reject_hard_links(file: &File, label: &str) -> io::Result<()> {
    // An external path can share an inode with a source manifest.
    let links = file.metadata()?.nlink();
    if links > 1 {
        return Err(io::Error::new(
            io::ErrorKind::PermissionDenied,
            format!("{label} has {links} hard links. Use a file with a single link"),
        ));
    }
    Ok(())
}

/// Read a configuration file, including a link to a regular file.
pub fn read_config(path: &Path) -> io::Result<String> {
    io::read_to_string(open_regular(path, File::options().read(true), 0)?)
}

/// Open a regular log file for append. Reject final symlinks and hard-link aliases.
pub fn open_log(path: &Path) -> io::Result<File> {
    let file = open_regular(
        path,
        File::options().create(true).append(true),
        libc::O_NOFOLLOW,
    )?;
    reject_hard_links(&file, "log file")?;
    Ok(file)
}

/// Write the PID to a regular file. Reject final symlinks and hard-link aliases.
pub fn write_pid(path: &Path, pid: u32) -> io::Result<()> {
    let mut file = open_regular(
        path,
        File::options().create(true).write(true).truncate(false),
        libc::O_NOFOLLOW,
    )?;
    reject_hard_links(&file, "pid file")?;
    file.set_len(0)?;
    writeln!(file, "{pid}")
}
