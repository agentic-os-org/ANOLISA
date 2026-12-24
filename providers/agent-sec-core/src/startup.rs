//! Wait for externally owned startup without retrying a scan or starting a daemon.

use std::{
    cell::Cell,
    io,
    os::unix::{fs::FileTypeExt, net::SocketAddr},
    path::Path,
    thread,
    time::{Duration, Instant},
};

pub(super) fn wait(socket: &Path, timeout: Duration) -> Result<(), &'static str> {
    let deadline = Instant::now()
        .checked_add(timeout)
        .ok_or("invalid_budget")?;
    loop {
        if Instant::now() >= deadline {
            return Err("deadline_exceeded");
        }
        match std::fs::metadata(socket) {
            Ok(metadata) if metadata.file_type().is_socket() => return Ok(()),
            Ok(_) => return Err("backend_socket_invalid"),
            Err(error) if error.kind() == io::ErrorKind::NotFound => {}
            Err(_) => return Err("backend_socket_unavailable"),
        }
        thread::sleep(
            deadline
                .saturating_duration_since(Instant::now())
                .min(Duration::from_millis(10)),
        );
    }
}

// A structured result can take several scans. Share one allowance across them
// and wait only before dispatch. An exchange failure can follow a write.
pub(super) fn wait_for_output(
    socket: &Path,
    budget: Duration,
    grace: &Cell<Duration>,
) -> Result<(), &'static str> {
    // Waiting cannot make an overlong Unix socket address usable.
    SocketAddr::from_pathname(socket).map_err(|_| "daemon_transport_error")?;
    let left = grace.get();
    if left.is_zero() {
        return Ok(());
    }
    let started = Instant::now();
    wait(socket, left.min(budget)).map_err(|code| match code {
        "deadline_exceeded" if budget <= left => code,
        _ => "daemon_transport_error",
    })?;
    grace.set(left.saturating_sub(started.elapsed()));
    Ok(())
}
