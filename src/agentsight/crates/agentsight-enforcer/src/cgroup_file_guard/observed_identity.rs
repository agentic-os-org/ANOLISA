//! 无需业务 PID 或 cgroupfs 的同内核业务根观测。

use std::os::fd::{AsFd, AsRawFd, FromRawFd, OwnedFd};
use std::os::unix::fs::MetadataExt;
use std::sync::Mutex;

use agentsight_enforcement_protocol::KubernetesCgroupIdentity;
use libbpf_rs::{MapFlags, MapHandle, Object, ObjectBuilder, libbpf_sys};

use super::{GuardError, bpf_error};

const ANCESTORS_OFFSET: usize = 160;
const QUERY_SIZE: usize = ANCESTORS_OFFSET + 4096 * 8;

#[derive(Eq, PartialEq)]
pub(super) struct Observation {
    pub(super) serial: u64,
    pub(super) id: u64,
    pub(super) ancestors: Vec<u64>,
}

pub(crate) struct SiblingObserver {
    program: OwnedFd,
    map: Mutex<MapHandle>,
}

impl SiblingObserver {
    pub(crate) fn load() -> Result<Self, GuardError> {
        let object = load_program("observe_sibling")?;
        let program = object
            .prog("observe_sibling")
            .ok_or(GuardError::ObservationUnavailable(
                "sibling observer missing",
            ))?
            .as_fd()
            .try_clone_to_owned()?;
        let map = MapHandle::try_clone(observation_map(&object)?).map_err(bpf_error)?;
        Ok(Self {
            program,
            map: Mutex::new(map),
        })
    }

    fn sample(&self, query: &[u8]) -> Result<Vec<u8>, GuardError> {
        let map = self
            .map
            .lock()
            .map_err(|_| GuardError::ObservationUnavailable("observer lock poisoned"))?;
        // SAFETY: 名称为固定 C 字符串，program 持有本观察器的有效程序 FD。
        let fd = unsafe {
            libbpf_sys::bpf_raw_tracepoint_open(c"sys_enter".as_ptr(), self.program.as_raw_fd())
        };
        if fd < 0 {
            return Err(GuardError::ObservationUnavailable(
                "cannot attach sibling observer",
            ));
        }
        // SAFETY: 成功返回的新 FD 由本次采样独占，结束即摘除。
        let _link = unsafe { OwnedFd::from_raw_fd(fd) };
        sample_map(&map, query, || {
            // SAFETY: getpgid(0) 仅查询当前进程并同步触发采样。
            unsafe { libc::syscall(libc::SYS_getpgid, 0) };
            Ok(())
        })
    }
}

/// Extracts the exact 64-byte cgroup leaf required by the sibling observer.
pub(crate) fn containerd_leaf(container_id: &str) -> Option<&str> {
    container_id.strip_prefix("containerd://").filter(|id| {
        id.len() == 64
            && id
                .bytes()
                .all(|ch| ch.is_ascii_digit() || (b'a'..=b'f').contains(&ch))
    })
}

pub(super) fn observe(
    observer: &SiblingObserver,
    identity: &KubernetesCgroupIdentity,
) -> Result<Observation, GuardError> {
    let leaf = containerd_leaf(&identity.container_id).ok_or(
        GuardError::ObservationUnavailable("unsupported containerd identity"),
    )?;
    let mut query = local_query()?;
    let pod = format!("pod{}", identity.pod_uid);
    query[24..63].copy_from_slice(pod.as_bytes());
    query[64..128].copy_from_slice(leaf.as_bytes());
    decode(&observer.sample(&query)?)
}

/// 在接受无挂载登记前确认 LSM 实际回调，不把挂接成功视为执行证据。
pub(crate) fn verify_lsm_callback() -> Result<(), GuardError> {
    let mut object = load_program("confirm_file_open")?;
    let link = object
        .prog_mut("confirm_file_open")
        .ok_or(GuardError::ObservationUnavailable(
            "file-open probe missing",
        ))?
        .attach_lsm()
        .map_err(bpf_error)?;
    let result = sample_map(observation_map(&object)?, &local_query()?, || {
        std::fs::File::open("/proc/self/status")?;
        Ok(())
    })?;
    drop(link);
    if result.get(20..24) != Some(1_u32.to_ne_bytes().as_slice()) {
        return Err(GuardError::ObservationUnavailable(
            "BPF LSM file_open callback did not run",
        ));
    }
    Ok(())
}

fn local_query() -> Result<Vec<u8>, GuardError> {
    let ns = std::fs::metadata("/proc/thread-self/ns/pid")
        .map_err(|_| GuardError::ObservationUnavailable("PID namespace identity unavailable"))?;
    let mut query = vec![0_u8; QUERY_SIZE];
    query[0..8].copy_from_slice(&ns.dev().to_ne_bytes());
    query[8..16].copy_from_slice(&ns.ino().to_ne_bytes());
    // SAFETY: gettid 只读取当前线程的标识。
    let tid = unsafe { libc::syscall(libc::SYS_gettid) } as u32;
    query[16..20].copy_from_slice(&tid.to_ne_bytes());
    Ok(query)
}

fn load_program(program: &str) -> Result<Object, GuardError> {
    let mut object = ObjectBuilder::default()
        .open_memory(include_bytes!(concat!(
            env!("OUT_DIR"),
            "/cgroup_observed.bpf.o"
        )))
        .map_err(bpf_error)?;
    for entry in object.progs_iter_mut() {
        entry
            .set_autoload(entry.name().map_err(bpf_error)? == program)
            .map_err(bpf_error)?;
    }
    object.load().map_err(bpf_error)
}

fn observation_map(object: &Object) -> Result<&MapHandle, GuardError> {
    let map = object
        .map("observed")
        .ok_or(GuardError::ObservationUnavailable(
            "observation map is missing",
        ))?;
    if map.key_size() != 4 || map.value_size() as usize != QUERY_SIZE {
        return Err(GuardError::ObservationUnavailable(
            "observation map ABI mismatch",
        ));
    }
    Ok(map)
}

fn sample_map(
    map: &MapHandle,
    query: &[u8],
    trigger: impl FnOnce() -> Result<(), GuardError>,
) -> Result<Vec<u8>, GuardError> {
    let key = 0_u32.to_ne_bytes();
    map.update(&key, query, MapFlags::ANY).map_err(bpf_error)?;
    trigger()?;
    map.lookup(&key, MapFlags::ANY)
        .map_err(bpf_error)?
        .ok_or(GuardError::ObservationUnavailable(
            "observation output is missing",
        ))
}

fn decode(result: &[u8]) -> Result<Observation, GuardError> {
    let unavailable = || GuardError::ObservationUnavailable("incomplete sibling observation");
    let word32 = |start| {
        result
            .get(start..start + 4)
            .and_then(|value| value.try_into().ok())
            .map(u32::from_ne_bytes)
    };
    let word64 = |start| {
        result
            .get(start..start + 8)
            .and_then(|value| value.try_into().ok())
            .map(u64::from_ne_bytes)
    };
    if result.len() != QUERY_SIZE {
        return Err(unavailable());
    }
    match word32(20) {
        Some(3) => {
            return Err(GuardError::Identity(
                "business root no longer present in Pod",
            ));
        }
        Some(1) => {}
        _ => return Err(unavailable()),
    }
    let level = word32(152)
        .filter(|level| (1..4096).contains(level))
        .ok_or_else(unavailable)? as usize;
    let id = word64(144).filter(|id| *id != 0).ok_or_else(unavailable)?;
    let serial = word64(136)
        .filter(|serial| *serial != 0)
        .ok_or_else(unavailable)?;
    let ancestors = (0..=level)
        .map(|index| {
            word64(ANCESTORS_OFFSET + index * 8)
                .filter(|id| *id != 0)
                .ok_or_else(unavailable)
        })
        .collect::<Result<Vec<_>, _>>()?;
    if ancestors.last().copied() != Some(id) || ancestors[..level].contains(&id) {
        return Err(unavailable());
    }
    Ok(Observation {
        serial,
        id,
        ancestors,
    })
}
