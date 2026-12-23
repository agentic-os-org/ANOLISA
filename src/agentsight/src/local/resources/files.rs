//! Snapshot writable regular-file descriptors for one process generation on demand.
use serde_json::{Value, json};
use std::{
    collections::{HashMap, HashSet},
    ffi::CStr,
    sync::atomic::{AtomicBool, Ordering},
    time::{Duration, Instant},
};
unsafe extern "C" {
    fn agentsight_writable_vnode(
        pid: i32,
        fd: i32,
        dev: *mut u64,
        ino: *mut u64,
        mtime: *mut i64,
        path: *mut libc::c_char,
        capacity: usize,
    ) -> i32;
}

pub(super) fn capture(pid: u32, generation: u64, running: &AtomicBool) -> anyhow::Result<Value> {
    let start = Instant::now();
    let mut files = HashMap::new();
    let mut truncated = false;
    let mut fds = vec![
        libc::proc_fdinfo {
            proc_fd: 0,
            proc_fdtype: 0
        };
        4096
    ];
    let deadline = start + Duration::from_secs(15);
    let refresh_interval = Duration::from_millis(300);
    let mut next_refresh = start;
    let mut previous = HashSet::new();
    let mut current = HashSet::new();
    while Instant::now() < deadline {
        let tick = Instant::now();
        if !running.load(Ordering::Relaxed) {
            return Ok(json!({"status":"cancelled"}));
        }
        anyhow::ensure!(
            super::usage(pid as i32)?.generation == generation,
            "target process changed"
        );
        let size = std::mem::size_of_val(fds.as_slice());
        // The kernel fills whole proc_fdinfo elements up to the supplied byte capacity.
        let used = unsafe {
            libc::proc_pidinfo(
                pid as i32,
                libc::PROC_PIDLISTFDS,
                0,
                fds.as_mut_ptr().cast(),
                size as i32,
            )
        };
        anyhow::ensure!(
            used > 0,
            "could not list target descriptors: {}",
            std::io::Error::last_os_error()
        );
        truncated |= used as usize >= size;
        // Resolve newly visible vnode slots immediately. A periodic full refresh also
        // catches slot reuse between polls and tracks mtime on long-lived descriptors.
        let refresh = tick >= next_refresh;
        if refresh {
            next_refresh = tick + refresh_interval;
        }
        current.clear();
        for fd in fds
            .iter()
            .take(used as usize / std::mem::size_of::<libc::proc_fdinfo>())
            .filter(|f| f.proc_fdtype == libc::PROX_FDTYPE_VNODE as u32)
        {
            current.insert(fd.proc_fd);
            if !refresh && previous.contains(&fd.proc_fd) {
                continue;
            }
            let (mut dev, mut ino, mut mtime) = (0, 0, 0);
            let mut path = [0 as libc::c_char; 1024];
            // The SDK shim writes a terminated path only for writable regular files.
            if unsafe {
                agentsight_writable_vnode(
                    pid as i32,
                    fd.proc_fd,
                    &mut dev,
                    &mut ino,
                    &mut mtime,
                    path.as_mut_ptr(),
                    path.len(),
                )
            } == 0
            {
                continue;
            }
            if files.len() >= 1024 && !files.contains_key(&(dev, ino)) {
                truncated = true;
                continue;
            }
            let entry = files.entry((dev, ino)).or_insert_with(|| {
                let path = unsafe { CStr::from_ptr(path.as_ptr()) }.to_string_lossy();
                let mut suffix: Vec<_> = path.rsplit('/').take(5).collect();
                suffix.reverse();
                (suffix.join("/"), mtime, 0u32)
            });
            if entry.1 != mtime {
                entry.1 = mtime;
                entry.2 += 1;
            }
        }
        std::mem::swap(&mut previous, &mut current);
        // Vary the cadence to avoid phase-locking with periodic writers. Back off
        // after expensive descriptor walks on targets with many open files.
        let jitter_us = u64::from(start.elapsed().subsec_nanos() % 3_000);
        let delay = Duration::from_micros(3_000 + jitter_us)
            .max(tick.elapsed() * 20)
            .min(refresh_interval);
        std::thread::sleep(delay.min(deadline.saturating_duration_since(Instant::now())));
    }
    anyhow::ensure!(
        super::usage(pid as i32)?.generation == generation,
        "target exited or changed during file sampling"
    );
    let mut entries: Vec<_> = files.into_iter().collect();
    entries.sort_by(|a, b| b.1.2.cmp(&a.1.2).then_with(|| a.1.0.cmp(&b.1.0)));
    let candidates: Vec<_> = entries
        .into_iter()
        .take(10)
        .map(|((dev, ino), (path, _, changes))| {
            json!({"device":dev.to_string(), "inode_text":ino.to_string(),
                   "path_suffix":path, "mtime_changes":changes})
        })
        .collect();
    Ok(
        json!({"status":"complete","method":"writable_fd_snapshots","candidate_files":candidates,"truncated":truncated,"elapsed_ms":start.elapsed().as_millis()}),
    )
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::os::{fd::AsRawFd, unix::fs::MetadataExt};

    #[test]
    fn captures_repeated_short_lived_writable_descriptors() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("brief.log");
        let pid = std::process::id();
        let generation = super::super::usage(pid as i32).unwrap().generation;
        let running = AtomicBool::new(true);
        let report = std::thread::scope(|scope| {
            let worker = scope.spawn(|| {
                for _ in 0..12 {
                    std::thread::sleep(Duration::from_millis(280));
                    let mut file = std::fs::File::create(&path).unwrap();
                    std::io::Write::write_all(&mut file, b"rewrite").unwrap();
                    std::thread::sleep(Duration::from_millis(20));
                }
            });
            let result = capture(pid, generation, &running).unwrap();
            worker.join().unwrap();
            result
        });
        let inode = path.metadata().unwrap().ino().to_string();
        assert!(
            report["candidate_files"]
                .as_array()
                .unwrap()
                .iter()
                .any(|f| f["inode_text"] == inode && f["mtime_changes"].as_u64().unwrap_or(0) >= 2)
        );
    }

    #[test]
    fn darwin_reports_writable_vnodes_and_checks_generation_before_capture() {
        let file = tempfile::NamedTempFile::new().unwrap();
        let read_only = std::fs::File::open(file.path()).unwrap();
        let pid = std::process::id();
        let sample = super::super::usage(pid as i32).unwrap();
        assert!(sample.generation > 0 && sample.generation < (1_u64 << 53));
        assert!(capture(pid, sample.generation + 1, &AtomicBool::new(true)).is_err());
        let (mut dev, mut ino, mut stamp) = (0, 0, 0);
        let mut path = [0 as libc::c_char; 1024];
        let mut observe = |fd| unsafe {
            agentsight_writable_vnode(
                pid as i32,
                fd,
                &mut dev,
                &mut ino,
                &mut stamp,
                path.as_mut_ptr(),
                path.len(),
            )
        };
        assert_eq!(observe(read_only.as_raw_fd()), 0);
        assert_eq!(observe(file.as_raw_fd()), 1);
        assert_eq!(ino, file.as_file().metadata().unwrap().ino());
    }
}
