//! Regular files used by SkillFS during startup and configuration checks.

use std::fs::{File, OpenOptions};
use std::io::{self, Write};
use std::os::unix::fs::OpenOptionsExt;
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

/// Read a configuration file, including a link to a regular file.
pub fn read_config(path: &Path) -> io::Result<String> {
    io::read_to_string(open_regular(path, File::options().read(true), 0)?)
}

/// Append to a log without following a link at the final name.
pub fn open_log(path: &Path) -> io::Result<File> {
    open_regular(
        path,
        File::options().create(true).append(true),
        libc::O_NOFOLLOW,
    )
}

/// Write the PID to a regular file without following a final symbolic link.
pub fn write_pid(path: &Path, pid: u32) -> io::Result<()> {
    let mut file = open_regular(
        path,
        File::options().create(true).write(true).truncate(false),
        libc::O_NOFOLLOW,
    )?;
    file.set_len(0)?;
    writeln!(file, "{pid}")
}
