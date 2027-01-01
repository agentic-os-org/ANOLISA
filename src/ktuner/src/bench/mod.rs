use anyhow::{Context, Result};
use std::os::unix::ffi::OsStrExt;
use std::path::{Path, PathBuf};
use std::time::Instant;

#[derive(Debug, Clone)]
pub struct BenchResult {
    pub name: String,
    pub value: f64,
    pub unit: String,
}

impl BenchResult {
    pub fn summary(&self) -> String {
        format!("{:.2} {}", self.value, self.unit)
    }
}

/// True if `dir` lives on tmpfs/ramfs (i.e. RAM, not a real disk).
fn is_tmpfs(dir: &Path) -> bool {
    let Ok(c) = std::ffi::CString::new(dir.as_os_str().as_bytes()) else {
        return false;
    };
    unsafe {
        let mut buf: libc::statfs = std::mem::zeroed();
        if libc::statfs(c.as_ptr(), &mut buf) == 0 {
            let t = buf.f_type & 0xffff_ffff;
            return t == 0x0102_1994 /* TMPFS_MAGIC */ || t == 0x8584_58f6u32 as i64 /* RAMFS_MAGIC */;
        }
    }
    false
}

// A read-only bind of the same directory has the same device and inode.
// The benchmark must use the mount it entered, even in that case.
fn scratch_dir_identity(dir: &Path) -> Option<(u64, u64, bool)> {
    use std::os::unix::fs::MetadataExt;

    let metadata = dir.metadata().ok()?;
    let path = std::ffi::CString::new(dir.as_os_str().as_bytes()).ok()?;
    // SAFETY: statvfs is a plain C struct. The path is NUL-terminated
    // and the output buffer remains writable throughout the call.
    let mut info: libc::statvfs = unsafe { std::mem::zeroed() };
    if unsafe { libc::statvfs(path.as_ptr(), &mut info) } != 0 {
        return None;
    }
    let read_only = info.f_flag & libc::ST_RDONLY != 0;
    Some((metadata.dev(), metadata.ino(), read_only))
}

// A bind mount can cover a process's working directory without changing
// getcwd's answer. Reopen a short absolute name only if it still names ".".
// Long paths already use the pinned directory in scratch_location.
fn working_dir_path(reported: std::io::Result<PathBuf>) -> Option<PathBuf> {
    let here = Path::new(".");
    let path = match reported {
        Ok(path) => path,
        // Keep the fallback for a removed working directory.
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => return None,
        // Reconstructing a deep path can require reading ancestor directories
        // even when the process can create files in its working directory.
        Err(_) => return Some(here.to_owned()),
    };
    if path.as_os_str().len() < libc::PATH_MAX as usize {
        match (scratch_dir_identity(here), scratch_dir_identity(&path)) {
            (Some(a), Some(b)) if a == b => {}
            _ => return Some(here.to_owned()),
        }
    }
    Some(path)
}

/// Pick a directory for IO benchmarks that is backed by a real disk. /tmp is
/// frequently tmpfs (RAM), which would make the IO benchmark measure memory
/// speed and silently invalidate tune's before/after disk comparison. Prefer
/// the working directory, then /var/tmp, and only fall back to /tmp.
fn bench_io_dir() -> PathBuf {
    // Probe "." directly. Reopening the absolute name can fail with
    // ENAMETOOLONG even when this directory is writable.
    if !is_tmpfs(Path::new(".")) {
        if let Some(cwd) = working_dir_path(std::env::current_dir()) {
            return cwd;
        }
    }
    [PathBuf::from("/var/tmp"), PathBuf::from("/tmp")]
        .into_iter()
        .find(|dir| dir.is_dir() && !is_tmpfs(dir))
        .unwrap_or_else(|| PathBuf::from("/tmp"))
}

/// The full suite runs in declaration order. The CLI accepts these same
/// metrics individually and reports their kebab-case identifiers.
#[derive(Clone, Copy, Debug, PartialEq, Eq, clap::ValueEnum, serde::Serialize)]
#[serde(rename_all = "kebab-case")]
pub enum Metric {
    Syscall,
    ContextSwitch,
    MemoryBandwidth,
    MemoryLatency,
    /// Write and sync a temporary file.
    IoLatency,
    /// Write a temporary file sequentially.
    IoThroughput,
    /// Open a TCP listener on 127.0.0.1.
    NetworkLatency,
}

type BenchFn = fn() -> Result<BenchResult>;

impl Metric {
    /// Unit emitted by this measurement and expected in a saved report.
    pub fn unit(self) -> &'static str {
        match self {
            Self::Syscall => "ns/call",
            Self::ContextSwitch | Self::NetworkLatency => "μs/RTT",
            Self::MemoryBandwidth => "GB/s",
            Self::MemoryLatency => "ns/access",
            Self::IoLatency => "μs/write",
            Self::IoThroughput => "MiB/s",
        }
    }

    fn measurement(self) -> (&'static str, BenchFn) {
        match self {
            Self::Syscall => ("syscall", bench_syscall_overhead),
            Self::ContextSwitch => ("上下文切换", bench_context_switch),
            Self::MemoryBandwidth => ("内存带宽", bench_mem_bandwidth),
            Self::MemoryLatency => ("内存延迟", bench_mem_latency),
            Self::IoLatency => ("IO 延迟", bench_io_latency),
            Self::IoThroughput => ("IO 吞吐", bench_io_throughput),
            Self::NetworkLatency => ("网络延迟", bench_net_latency),
        }
    }

    /// Run only this measurement, without writing progress to stdout.
    pub fn run(self) -> Result<BenchResult> {
        let (_, measure) = self.measurement();
        measure()
    }
}

pub fn run_all_verbose() -> Result<Vec<BenchResult>> {
    use clap::ValueEnum;
    use std::io::Write;

    let benches = Metric::value_variants();
    let is_tty = unsafe { libc::isatty(libc::STDOUT_FILENO) } != 0;

    let mut results = Vec::with_capacity(benches.len());
    for (i, metric) in benches.iter().enumerate() {
        let (label, bench_fn) = metric.measurement();
        if is_tty {
            print!(
                "\r    ⋯ [{}/{}] 测量 {}...{}",
                i + 1,
                benches.len(),
                label,
                " ".repeat(10)
            );
            std::io::stdout().flush().ok();
        }
        results.push(bench_fn()?);
    }
    if is_tty {
        print!("\r{}\r", " ".repeat(60));
        std::io::stdout().flush().ok();
    }

    Ok(results)
}

fn bench_syscall_overhead() -> Result<BenchResult> {
    let iterations = 1_000_000u64;
    let start = Instant::now();

    for _ in 0..iterations {
        unsafe { libc::getpid() };
    }

    let elapsed = start.elapsed();
    let ns_per_call = elapsed.as_nanos() as f64 / iterations as f64;

    Ok(BenchResult {
        name: "syscall overhead".to_string(),
        value: ns_per_call,
        unit: Metric::Syscall.unit().to_owned(),
    })
}

fn bench_context_switch() -> Result<BenchResult> {
    let iterations = 100_000;
    let (client, peer) = std::os::unix::net::UnixStream::pair()?;
    let elapsed = measure_round_trips(client, peer, 0, iterations, "context switch")?;
    Ok(context_switch_result(elapsed, iterations))
}

fn measure_round_trips<S>(
    mut client: S,
    mut peer: S,
    warmup: u64,
    iterations: u64,
    name: &str,
) -> Result<std::time::Duration>
where
    S: std::io::Read + std::io::Write + Send + 'static,
{
    let worker = std::thread::Builder::new()
        .spawn(move || -> std::io::Result<()> {
            let mut byte = [0];
            for _ in 0..warmup + iterations {
                peer.read_exact(&mut byte)?;
                peer.write_all(&byte)?;
            }
            Ok(())
        })
        .with_context(|| format!("start {name} benchmark worker"))?;

    let elapsed = (|| -> std::io::Result<_> {
        let mut byte = [0];
        let mut round_trip = || {
            client.write_all(&byte)?;
            client.read_exact(&mut byte)
        };
        for _ in 0..warmup {
            round_trip()?;
        }
        let start = Instant::now();
        for _ in 0..iterations {
            round_trip()?;
        }
        Ok(start.elapsed())
    })();

    // On an early client error the peer may still be waiting for a byte.
    // Close our endpoint before joining, including on that error path.
    drop(client);
    let reply = worker
        .join()
        .map_err(|_| anyhow::anyhow!("{name} benchmark worker panicked"))?;
    let elapsed = elapsed.with_context(|| format!("measure {name} round trips"))?;
    reply.with_context(|| format!("{name} benchmark worker"))?;
    Ok(elapsed)
}

/// Label the unix-socket ping-pong cost. One iteration is a full round-trip
/// that wakes the peer twice (once for the request, once for the reply), so
/// the value is per RTT — like `bench_net_latency` — not per single switch.
fn context_switch_result(elapsed: std::time::Duration, iterations: u64) -> BenchResult {
    let us_per_rtt = elapsed.as_micros() as f64 / iterations as f64;
    BenchResult {
        name: "context switch".to_string(),
        value: us_per_rtt,
        unit: Metric::ContextSwitch.unit().to_owned(),
    }
}

fn bench_mem_bandwidth() -> Result<BenchResult> {
    let size = 64 * 1024 * 1024; // 64MB
    let mut buf = Vec::new();
    buf.try_reserve_exact(size)
        .context("reserve memory bandwidth buffer")?;
    let iterations = 10;

    // Touch every byte before timing the scan.
    buf.resize(size, 1u8);

    let start = Instant::now();
    for _ in 0..iterations {
        let mut sum: u64 = 0;
        for chunk in buf.chunks(64) {
            sum = sum.wrapping_add(chunk[0] as u64);
        }
        std::hint::black_box(sum);
    }
    let elapsed = start.elapsed();

    let total_bytes = size as f64 * iterations as f64;
    let gb_per_sec = total_bytes / elapsed.as_secs_f64() / 1_000_000_000.0;

    Ok(BenchResult {
        name: "memory bandwidth".to_string(),
        value: gb_per_sec,
        unit: Metric::MemoryBandwidth.unit().to_owned(),
    })
}

/// A Fisher-Yates shuffle of `0..size` from a fixed seed, so the pointer
/// chain below is random but reproducible.
fn shuffled_order(size: usize, seed: u64) -> Result<Vec<usize>> {
    let mut chain = Vec::new();
    chain
        .try_reserve_exact(size)
        .context("reserve memory latency shuffle order")?;
    chain.extend(0..size);
    let mut seed = seed;
    for i in (1..size).rev() {
        seed = seed.wrapping_mul(6364136223846793005).wrapping_add(1);
        let j = (seed as usize) % (i + 1);
        chain.swap(i, j);
    }
    Ok(chain)
}

/// The index chain [`bench_mem_latency`] chases: the whole `chain` order as
/// one cycle, every entry written exactly once.
///
/// Walking the order and linking each node to its successor
/// (`indices[pos] = next; pos = next`, starting at 0) instead places node
/// `chain[i]` at slot `chain[i - 1]`, so the link into slot 0 is written by
/// whichever step follows the order's `0` — and the order's last node is never
/// a write position at all. A `0` anywhere but the last slot therefore splits
/// the permutation into the cycle reachable from slot 0 and the tail behind it,
/// and the walk reports ns per access over that fragment: at the production
/// seed the `0` lands at slot 7224, so 7224 of the 4194304 entries are never
/// touched while the benchmark still reports the latency of a 32 MB structure.
fn pointer_chain(chain: &[usize]) -> Result<Vec<usize>> {
    let mut indices = Vec::new();
    indices
        .try_reserve_exact(chain.len())
        .context("reserve memory latency pointer chain")?;
    indices.resize(chain.len(), 0);
    let Some(last) = chain.len().checked_sub(1) else {
        return Ok(indices);
    };
    for (i, &node) in chain.iter().enumerate() {
        indices[node] = chain[if i == last { 0 } else { i + 1 }];
    }
    Ok(indices)
}

fn bench_mem_latency() -> Result<BenchResult> {
    let size = 4 * 1024 * 1024; // 4M entries = 32MB on 64-bit

    // Build linked list via index chain
    let indices = pointer_chain(&shuffled_order(size, 42)?)?;

    // Chase pointers
    let iterations = 2_000_000;
    let start = Instant::now();
    let mut idx = 0usize;
    for _ in 0..iterations {
        idx = indices[idx];
    }
    std::hint::black_box(idx);
    let elapsed = start.elapsed();

    let ns_per_access = elapsed.as_nanos() as f64 / iterations as f64;

    Ok(BenchResult {
        name: "memory latency".to_string(),
        value: ns_per_access,
        unit: Metric::MemoryLatency.unit().to_owned(),
    })
}

/// Keep concurrent benchmark processes from claiming the same scratch name.
fn bench_io_path(dir: &Path, name: &str) -> PathBuf {
    dir.join(format!(".{name}.{}", std::process::id()))
}

// Pin "." for unusable or overlong absolute names. Keep the descriptor
// alive through cleanup so a later chdir cannot redirect the unlink.
fn scratch_location(full: &Path) -> Result<(std::borrow::Cow<'_, Path>, Option<std::fs::File>)> {
    use std::borrow::Cow;
    use std::os::fd::AsRawFd;
    use std::os::unix::fs::OpenOptionsExt;

    if full.is_absolute() && full.as_os_str().len() < libc::PATH_MAX as usize {
        return Ok((Cow::Borrowed(full), None));
    }
    let dir = std::fs::OpenOptions::new()
        .read(true)
        .custom_flags(libc::O_PATH | libc::O_DIRECTORY)
        .open(".")
        .context("pin benchmark working directory")?;
    let short = PathBuf::from(format!("/proc/self/fd/{}", dir.as_raw_fd()));
    let name = full.file_name().context("missing benchmark filename")?;
    Ok((Cow::Owned(short.join(name)), Some(dir)))
}

fn scratch_file_context(path: &Path) -> String {
    // A lossy diagnostic can name a real sibling containing U+FFFD.
    match path.to_str() {
        Some(name) => format!("create benchmark scratch file {name}"),
        None => format!("create benchmark scratch file {path:?}"),
    }
}

/// SIGXFSZ can terminate the process before a cleanup guard runs. Unlink
/// the new file before the first write so closing the last descriptor
/// reclaims it even on that path.
fn open_scratch(full: &Path, flags: i32) -> Result<std::fs::File> {
    use std::os::unix::fs::OpenOptionsExt;

    let (path, _directory) = scratch_location(full)?;
    let path = path.as_ref();
    let file = std::fs::OpenOptions::new()
        .write(true)
        .create_new(true)
        .custom_flags(flags)
        .open(path)
        .with_context(|| scratch_file_context(path))?;
    std::fs::remove_file(path)
        .with_context(|| format!("unlink benchmark scratch file {path:?}"))?;
    Ok(file)
}

fn bench_io_latency() -> Result<BenchResult> {
    use std::io::Write;

    let path = bench_io_path(&bench_io_dir(), "ktuner_io_bench");
    let mut file = open_scratch(&path, libc::O_SYNC)?;
    let iterations = 1000u64;
    let data = [0u8; 4096];

    // Warm up
    file.write_all(&data)?;

    let start = Instant::now();
    for _ in 0..iterations {
        file.write_all(&data)?;
    }
    let elapsed = start.elapsed();

    let us_per_write = elapsed.as_micros() as f64 / iterations as f64;

    Ok(BenchResult {
        name: "IO latency (sync)".to_string(),
        value: us_per_write,
        unit: Metric::IoLatency.unit().to_owned(),
    })
}

fn bench_io_throughput() -> Result<BenchResult> {
    use std::io::Write;

    let path = bench_io_path(&bench_io_dir(), "ktuner_io_tput_bench");
    let block_size = 1024 * 1024; // 1MB blocks
    let total_size = 128 * 1024 * 1024; // 128MB total
    let blocks = total_size / block_size;

    let data = vec![0u8; block_size];

    let mut file = open_scratch(&path, 0)?;

    let start = Instant::now();
    for _ in 0..blocks {
        file.write_all(&data)?;
    }
    file.sync_all()?;
    let elapsed = start.elapsed();

    Ok(io_throughput_result(total_size as u64, elapsed))
}

/// Label the sequential-write throughput. The math divides bytes by
/// 1024*1024, so the unit is MiB/s, not MB/s.
fn io_throughput_result(total_bytes: u64, elapsed: std::time::Duration) -> BenchResult {
    let mib_per_sec = total_bytes as f64 / elapsed.as_secs_f64() / (1024.0 * 1024.0);
    BenchResult {
        name: "IO throughput (seq)".to_string(),
        value: mib_per_sec,
        unit: Metric::IoThroughput.unit().to_owned(),
    }
}

fn bench_net_latency() -> Result<BenchResult> {
    use std::net::{TcpListener, TcpStream};

    let listener = TcpListener::bind("127.0.0.1:0")?;
    let stream = TcpStream::connect(listener.local_addr()?)?;
    stream.set_nodelay(true)?;
    let (peer, _) = listener.accept()?;
    drop(listener);

    let warmup = 100;
    let measure_iterations = 50_000 - warmup;
    let elapsed = measure_round_trips(stream, peer, warmup, measure_iterations, "TCP latency")?;

    let us_per_rtt = elapsed.as_micros() as f64 / measure_iterations as f64;

    Ok(BenchResult {
        name: "net latency (TCP)".to_string(),
        value: us_per_rtt,
        unit: Metric::NetworkLatency.unit().to_owned(),
    })
}

#[cfg(test)]
mod collision_tests;

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn benchmark_worker_start_failure_is_an_io_error() {
        // Lower the soft task limit only in a private test process. Changing
        // it in this harness would affect unrelated tests running in parallel.
        const CHILD: &str = "KTUNER_TEST_WORKER_LIMIT";
        if std::env::var_os(CHILD).is_none() || !std::env::args_os().any(|a| a == "--exact") {
            let result = std::process::Command::new(std::env::current_exe().unwrap())
                .args([
                    "--exact",
                    "bench::tests::benchmark_worker_start_failure_is_an_io_error",
                ])
                .env(CHILD, "1")
                .output()
                .unwrap();
            let output = String::from_utf8_lossy(&result.stdout);
            assert!(
                result.status.success() && output.contains("1 passed"),
                "{output}"
            );
            return;
        }

        let mut limit = libc::rlimit {
            rlim_cur: 0,
            rlim_max: 0,
        };
        // SAFETY: both calls use a valid rlimit for this process only.
        unsafe {
            assert_eq!(libc::getrlimit(libc::RLIMIT_NPROC, &mut limit), 0);
            limit.rlim_cur = 0;
            assert_eq!(libc::setrlimit(libc::RLIMIT_NPROC, &limit), 0);
        }
        // Linux exempts privileged callers from RLIMIT_NPROC.
        if let Ok(probe) = std::thread::Builder::new().spawn(|| {}) {
            probe.join().unwrap();
            return;
        }
        for result in [bench_context_switch(), bench_net_latency()] {
            let err = result.unwrap_err();
            let cause = err.downcast_ref::<std::io::Error>().unwrap();
            assert_eq!(cause.raw_os_error(), Some(libc::EAGAIN));
        }
    }

    #[test]
    fn worker_error_disqualifies_a_completed_measurement() {
        use std::io::Cursor;

        // The client can finish one exchange, but its peer has no input.
        let client = Cursor::new(vec![0; 2]);
        let peer = Cursor::new(Vec::new());
        let err = measure_round_trips(client, peer, 0, 1, "test").unwrap_err();
        let cause = err.downcast_ref::<std::io::Error>().unwrap();
        assert_eq!(cause.kind(), std::io::ErrorKind::UnexpectedEof);
    }

    #[test]
    fn socket_worker_handles_warmup_before_timing() {
        let (client, peer) = std::os::unix::net::UnixStream::pair().unwrap();
        measure_round_trips(client, peer, 2, 3, "test").unwrap();
    }

    #[test]
    fn scratch_is_unlinked_before_writes_and_stays_usable() {
        use std::io::Write;
        use std::os::unix::fs::MetadataExt;

        let path = std::env::temp_dir().join(format!("ktuner-bench-{}.tmp", std::process::id()));
        let mut file = open_scratch(&path, 0).unwrap();
        assert_eq!(file.metadata().unwrap().nlink(), 0);
        assert!(!path.exists());
        file.write_all(b"data").unwrap();
        file.sync_all().unwrap();
        assert_eq!(file.metadata().unwrap().len(), 4);
    }

    #[test]
    fn the_pointer_chain_reaches_every_entry() {
        // One cycle through the whole permutation: `bench_mem_latency` reports
        // ns per access over the chain it walks, so a node the walk cannot
        // reach shortens the measured footprint without changing the count.
        let size = 16;
        let order = shuffled_order(size, 42).unwrap();
        let zero_at = order.iter().position(|&node| node == 0).unwrap();
        assert!(
            zero_at != size - 1,
            "the production seed must place the zero mid-order, or this \
             fixture cannot exercise the split: {order:?}"
        );

        let indices = pointer_chain(&order).unwrap();
        let mut seen = vec![false; size];
        let mut idx = 0usize;
        for _ in 0..size {
            assert!(!seen[idx], "the chain revisits entry {idx}: {order:?}");
            seen[idx] = true;
            idx = indices[idx];
        }
        assert_eq!(idx, 0, "the cycle must close on its start: {order:?}");
        assert!(
            seen.iter().all(|&visited| visited),
            "every entry must be reachable from 0: {seen:?} order {order:?}"
        );
    }

    #[test]
    fn the_pointer_chain_covers_a_single_entry() {
        // `size - 1` would underflow on the empty case's guard, so the one-node
        // ring is pinned separately: the walk must stay on 0 rather than read
        // an out-of-range slot.
        assert_eq!(pointer_chain(&[0]).unwrap(), vec![0]);
        assert!(pointer_chain(&[]).unwrap().is_empty());
    }

    #[test]
    fn the_pointer_chain_reaches_every_entry_at_every_zero_position() {
        // The split depends on where the shuffle happened to place the 0, so
        // pin the positions rather than one seed's accident: start, middle and
        // end of the order.
        for zero_at in 0..6usize {
            let mut order: Vec<usize> = (1..=6).collect();
            order.insert(zero_at, 0);
            let indices = pointer_chain(&order).unwrap();
            let mut seen = vec![false; order.len()];
            let mut idx = 0usize;
            for _ in 0..order.len() {
                assert!(
                    !seen[idx],
                    "zero at {zero_at} revisits entry {idx}: {order:?}"
                );
                seen[idx] = true;
                idx = indices[idx];
            }
            assert_eq!(idx, 0, "zero at {zero_at} does not close: {order:?}");
            assert!(
                seen.iter().all(|&visited| visited),
                "zero at {zero_at} leaves entries unreachable: {seen:?}"
            );
        }
    }

    #[test]
    fn io_throughput_is_labeled_mib_per_sec() {
        // 2 MiB written in 2 s is exactly 1.0 MiB/s; the divisor is
        // 1024*1024, so the label must be MiB/s, not MB/s.
        let r = io_throughput_result(2 * 1024 * 1024, std::time::Duration::from_secs(2));
        assert_eq!(r.unit, "MiB/s");
        assert_eq!(r.name, "IO throughput (seq)");
        assert!((r.value - 1.0).abs() < 1e-9);
    }

    #[test]
    fn context_switch_is_labeled_per_round_trip() {
        // One iteration is a full ping-pong round-trip (the peer wakes for
        // the request and again for the reply), so the unit is per RTT,
        // matching the μs/RTT convention of bench_net_latency.
        let r = context_switch_result(std::time::Duration::from_micros(200), 100);
        assert_eq!(r.unit, "μs/RTT");
        assert_eq!(r.name, "context switch");
        assert!((r.value - 2.0).abs() < 1e-9);
    }

    #[test]
    fn io_benchmark_paths_are_unique_per_process() {
        let dir = std::env::temp_dir();

        let latency = bench_io_path(&dir, "ktuner_io_bench");
        let throughput = bench_io_path(&dir, "ktuner_io_tput_bench");
        assert_ne!(latency, throughput);

        // The process id is what keeps two concurrent runs apart, and a second
        // call from this process must still produce the same path.
        assert_eq!(
            latency,
            dir.join(format!(".ktuner_io_bench.{}", std::process::id()))
        );
        assert_eq!(latency, bench_io_path(&dir, "ktuner_io_bench"));
        assert_eq!(latency.parent(), Some(dir.as_path()));
    }
}
