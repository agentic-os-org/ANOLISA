//! On-demand VFS write accounting. All links and maps belong to one diagnostic.

use std::os::unix::fs::MetadataExt;
use std::sync::atomic::{AtomicBool, Ordering};
use std::time::{Duration, Instant};

use anyhow::{Context, Result, ensure};
use libbpf_rs::{Link, Map, MapFlags, Object, ObjectBuilder};
use serde_json::{Value, json};

use crate::utils::procfs::{proc_pid, proc_pid_entry};

const OBJECT: &[u8] = include_bytes!(concat!(env!("OUT_DIR"), "/hotwrites.bpf.o"));
const WINDOW: Duration = Duration::from_secs(15);

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum Hooks {
    Trampolines,
    ScalarTrampoline,
    Kprobes,
}

struct Capture {
    scalar: [Link; 2],
    vector: Option<[Link; 2]>,
    obj: Object,
}

fn settings(obj: &Object) -> Result<&Map> {
    obj.maps_iter()
        .find(|map| map.name().ends_with(".bss"))
        .context("missing hotwrites settings")
}

fn trampoline(obj: &mut Object, entry: &str, exit: &str) -> Result<[Link; 2]> {
    let end = obj
        .prog_mut(exit)
        .context("missing fexit")?
        .attach_trace()?;
    let begin = obj
        .prog_mut(entry)
        .context("missing fentry")?
        .attach_trace()?;
    Ok([begin, end])
}

fn kprobes(obj: &mut Object, function: &str) -> Result<[Link; 2]> {
    // Install the return hook first and drop it last.
    let end = obj
        .prog_mut("end_write")
        .context("missing write exit program")?
        .attach_kprobe(true, function)?;
    let begin = obj
        .prog_mut("begin_write")
        .context("missing write entry program")?
        .attach_kprobe(false, function)?;
    Ok([begin, end])
}

fn attach(config: &[u8], hooks: Hooks) -> Result<Capture> {
    let mut open = ObjectBuilder::default().open_memory(OBJECT)?;
    // A missing BTF target can fail load before attach. Keep the fallback
    // independent of both trampoline programs and the optional vfs_writev.
    for program in open.progs_iter_mut() {
        let enabled = match program.name()? {
            "hot_enter" | "hot_exit" => hooks != Hooks::Kprobes,
            "hot_enterv" | "hot_exitv" => hooks == Hooks::Trampolines,
            "begin_write" | "end_write" => hooks != Hooks::Trampolines,
            name => anyhow::bail!("unexpected hotwrites program {name}"),
        };
        program.set_autoload(enabled)?;
    }
    let mut obj = open.load()?;
    settings(&obj)?.update(&0u32.to_ne_bytes(), config, MapFlags::ANY)?;
    // Avoid touching the common scalar path until the optional pair is resolved.
    let vector = if hooks == Hooks::Trampolines {
        Some(trampoline(&mut obj, "hot_enterv", "hot_exitv")?)
    } else {
        kprobes(&mut obj, "vfs_writev")
            .inspect_err(|error| log::debug!("vfs_writev unavailable: {error}"))
            .ok()
    };
    let scalar = if hooks == Hooks::Kprobes {
        kprobes(&mut obj, "vfs_write")?
    } else {
        trampoline(&mut obj, "hot_enter", "hot_exit")?
    };
    log::debug!(
        "Hot write diagnostic using {hooks:?}, writev={}",
        vector.is_some()
    );
    Ok(Capture {
        scalar,
        vector,
        obj,
    })
}

fn capture(config: &[u8]) -> Result<Capture> {
    for hooks in [Hooks::Trampolines, Hooks::ScalarTrampoline] {
        match attach(config, hooks) {
            Ok(capture) => return Ok(capture),
            Err(error) => log::debug!("Hot write {hooks:?} unavailable: {error:#}"),
        }
    }
    attach(config, Hooks::Kprobes)
}

fn counter(data: &[u8], offset: usize) -> Result<u64> {
    let bytes = data
        .get(offset..offset + 8)
        .context("short hotwrites map")?;
    Ok(u64::from_ne_bytes(bytes.try_into()?))
}

fn component(field: &[u8]) -> String {
    let bytes = field.split(|b| *b == 0).next().unwrap_or_default();
    String::from_utf8_lossy(bytes).into_owned()
}

fn summarize(obj: &Object, elapsed: Duration, vector: bool) -> Result<Value> {
    let cfg = settings(obj)?
        .lookup(&0u32.to_ne_bytes(), MapFlags::ANY)?
        .context("missing target counters")?;
    let drops = counter(&cfg, 24)?;
    let files = obj.map("files").context("missing file counters")?;
    let mut rows = Vec::new();
    for key in files.keys() {
        let data = files.lookup(&key, MapFlags::ANY)?.context("missing file")?;
        ensure!(
            data.len() == 120 + 4 * 64 && key.len() == 16,
            "hotwrites ABI mismatch"
        );
        let bytes = counter(&data, 0)?;
        if bytes > 0 {
            rows.push((bytes, key, data));
        }
    }
    rows.sort_unstable_by(|a, b| b.0.cmp(&a.0).then_with(|| a.1.cmp(&b.1)));
    let mut top = Vec::new();
    for (bytes, key, data) in rows.iter().take(10) {
        let dev = counter(key, 0)?;
        let name = component(&data[24..120]);
        let suffix = data[120..]
            .rchunks_exact(64)
            .map(component)
            .filter(|part| !part.is_empty())
            .chain(std::iter::once(name.clone()))
            .collect::<Vec<_>>()
            .join("/");
        top.push(json!({
            "device": format!("{}:{}", dev >> 20, dev & 0xfffff),
            "inode": counter(key, 8)?,
            "basename": name,
            "path_suffix": suffix,
            "written_bytes": bytes,
            "write_calls": counter(data, 8)?,
            "empty_starts": counter(data, 16)?,
        }));
    }
    Ok(json!({
        "status": if vector && drops == 0 { "complete" } else { "partial" },
        "elapsed_ms": elapsed.as_millis(), "writev": vector,
        "map_drops": drops, "files_observed": rows.len(), "top_files": top
    }))
}

/// Collect completed regular-file writes for one live process in the configured procfs.
pub(crate) fn diagnose(pid: u32, start: u64, running: &AtomicBool) -> Result<Value> {
    let process = procfs::process::Process::new_with_root(proc_pid(pid))?;
    let verify_identity = || -> Result<()> {
        let stat = process.stat()?;
        ensure!(
            stat.starttime == start && stat.state != 'Z',
            "process exited or changed"
        );
        Ok(())
    };
    verify_identity()?;
    let ns = std::fs::metadata(proc_pid_entry(1, "ns/pid"))?;
    let (dev, ino) = if super::pidns::is_init_pidns_ino(ns.ino()) {
        (0, 0)
    } else {
        (ns.dev(), ns.ino())
    };
    let config = [u64::from(pid), dev, ino, 0].map(u64::to_ne_bytes).concat();
    let Capture {
        scalar,
        vector,
        obj,
    } = capture(&config)?;
    let has_vector = vector.is_some();
    let began = Instant::now();
    let mut checked = began;
    while began.elapsed() < WINDOW {
        if !running.load(Ordering::Relaxed) {
            return Ok(json!({"status": "cancelled"}));
        }
        if checked.elapsed() >= Duration::from_secs(1) {
            verify_identity()?;
            checked = Instant::now();
        }
        std::thread::sleep(Duration::from_millis(200));
    }
    let elapsed = began.elapsed();
    drop((scalar, vector));
    // The procfs handle pins the original process directory. Never publish
    // counters that may include a new holder of the same numeric PID.
    verify_identity()?;
    summarize(&obj, elapsed, has_vector)
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::fs::File;
    use std::io::{IoSlice, Write};

    #[test]
    #[ignore = "requires Linux BPF privileges, VFS trampolines and kprobes"]
    fn all_hook_pairs_count_only_successful_target_writes() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("probe.log");
        let ns = std::fs::metadata("/proc/self/ns/pid").unwrap();
        for hooks in [Hooks::Trampolines, Hooks::ScalarTrampoline, Hooks::Kprobes] {
            let config = [u64::from(std::process::id()), ns.dev(), ns.ino(), 0]
                .map(u64::to_ne_bytes)
                .concat();
            let Capture {
                obj,
                scalar,
                vector,
            } = attach(&config, hooks).unwrap();
            assert!(vector.is_some(), "{hooks:?}");
            let mut file = File::create(&path).unwrap();
            file.write_all(b"abc").unwrap();
            let parts = [IoSlice::new(b"12"), IoSlice::new(b"345")];
            assert_eq!(file.write_vectored(&parts).unwrap(), 5);
            let mut reader = File::open(&path).unwrap();
            assert!(reader.write(b"failed").is_err());
            std::fs::write(&path, b"xy").unwrap();
            drop((scalar, vector));
            let report = summarize(&obj, Duration::ZERO, true).unwrap();
            let row = report["top_files"]
                .as_array()
                .unwrap()
                .iter()
                .find(|row| row["basename"] == "probe.log")
                .unwrap();
            assert_eq!(row["written_bytes"], 10, "{hooks:?}: {report}");
            assert_eq!(row["write_calls"], 3, "{hooks:?}: {report}");
            assert_eq!(row["empty_starts"], 2, "{hooks:?}: {report}");
            assert_eq!(report["map_drops"], 0, "{hooks:?}: {report}");
        }
    }
}
