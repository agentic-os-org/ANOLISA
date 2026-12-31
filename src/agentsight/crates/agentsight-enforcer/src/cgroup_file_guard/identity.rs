//! 对受信接入方提供的内核对象做本地核验；不负责推断 CRI 容器归属。

use std::ffi::CStr;
use std::fs::File;
use std::os::fd::{AsRawFd, FromRawFd};
use std::os::unix::fs::MetadataExt;

use agentsight_enforcement_protocol::CgroupTarget;
use uuid::Uuid;

use super::GuardError;

/// 经本地对象核验的登记；调用方仍须认证提供者并核实 Pod/容器归属。
pub struct RegisteredCgroup {
    pub(super) target: CgroupTarget,
    source: IdentitySource,
    pub(super) ancestors: Vec<u64>,
}

enum IdentitySource {
    Directory(File),
    Observed {
        serial: Option<u64>,
        observer: std::sync::Arc<super::SiblingObserver>,
    },
}

impl RegisteredCgroup {
    /// 接受同内核的 memory cgroup 目录句柄；不接受任意数字替代对象。
    ///
    /// 接入方必须保证来自受信容器身份提供者，并提供完整层级视图。
    /// 业务声明的 UUID、容器名称或相同数字 ID 不能建立该信任。
    pub fn verify(target: CgroupTarget, directory: File) -> Result<Self, GuardError> {
        let metadata = check_directory(&target, &directory)?;
        let mut parent = directory.try_clone()?;
        let mut ancestors = Vec::new();
        for _ in 0..4096 {
            let current = parent.metadata()?;
            ancestors.push(current.ino());
            let next = open_at(&parent, c"..", libc::O_PATH | libc::O_DIRECTORY)?;
            let next_metadata = next.metadata()?;
            if next_metadata.ino() == current.ino() && next_metadata.dev() == current.dev() {
                break;
            }
            if next_metadata.dev() != metadata.dev() {
                break;
            }
            parent = next;
        }
        if ancestors.len() != target.root_level as usize + 1 {
            return Err(GuardError::Identity(
                "cgroup root level or complete hierarchy mismatch",
            ));
        }
        Ok(Self {
            target,
            source: IdentitySource::Directory(directory),
            ancestors,
        })
    }

    /// 对局部 bind 视图的实际目录 FD 进行内核核验，不依赖跨容器PID或完整父挂载。
    ///
    /// 需要普通BPF加载权限和目标BTF；不代替提供者/Pod归属认证。
    pub fn verify_with_kernel(target: CgroupTarget, directory: File) -> Result<Self, GuardError> {
        check_directory(&target, &directory)?;
        let (id, mut ancestors) = super::kernel_identity::resolve(&directory)?;
        if id != target.cgroup_id.get() || ancestors.len() != target.root_level as usize + 1 {
            return Err(GuardError::Identity(
                "kernel cgroup ID or root level mismatch",
            ));
        }
        ancestors.reverse();
        Ok(Self {
            target,
            source: IdentitySource::Directory(directory),
            ancestors,
        })
    }

    /// 从可信目录对象取得实际层级，再按精简请求生成Sight登记；普通请求不声明Pod归属。
    pub fn resolve(
        request: &agentsight_enforcement_protocol::CgroupRegistrationRequest,
        directory: File,
        pod_uid: Uuid,
        container_id: String,
        file_view_generation: u64,
        registration_id: Uuid,
    ) -> Result<Self, GuardError> {
        request.validate()?;
        let mut target = CgroupTarget {
            registration_id,
            kernel_boot_id: request.kernel_boot_id,
            pod_uid,
            container_id,
            hierarchy: request.hierarchy,
            cgroup_id: request.cgroup_id,
            include_descendants: true,
            root_level: 1,
            file_view_generation,
        };
        check_directory(&target, &directory)?;
        let (id, mut ancestors) = super::kernel_identity::resolve(&directory)?;
        let level = ancestors
            .len()
            .checked_sub(1)
            .ok_or(GuardError::Identity("empty cgroup ancestry"))? as u32;
        if id != request.cgroup_id.get()
            || request.root_level.is_some_and(|expected| expected != level)
        {
            return Err(GuardError::Identity(
                "cgroup identity or requested level mismatch",
            ));
        }
        target.root_level = level;
        target.validate()?;
        ancestors.reverse();
        Ok(Self {
            target,
            source: IdentitySource::Directory(directory),
            ancestors,
        })
    }

    /// 登记的实例契约，用于核对策略请求而不是持久裸 ID。
    pub fn target(&self) -> &CgroupTarget {
        &self.target
    }

    pub(crate) fn observed(
        target: CgroupTarget,
        observer: std::sync::Arc<super::SiblingObserver>,
    ) -> Result<Self, GuardError> {
        target.validate()?;
        if target.hierarchy != agentsight_enforcement_protocol::CgroupHierarchy::V1Memory {
            return Err(GuardError::ObservationUnavailable(
                "mountless v1 memory required",
            ));
        }
        Ok(Self {
            target,
            source: IdentitySource::Observed {
                serial: None,
                observer,
            },
            ancestors: Vec::new(),
        })
    }

    pub(super) fn establish_live(&mut self) -> Result<(), GuardError> {
        if let IdentitySource::Observed { serial, observer } = &mut self.source {
            let observation = Self::snapshot(&self.target, observer)?;
            if serial.is_some_and(|expected| expected != observation.serial) {
                return Err(GuardError::Identity(
                    "registered cgroup incarnation changed",
                ));
            }
            *serial = Some(observation.serial);
            self.ancestors = observation.ancestors.into_iter().rev().collect();
            return Ok(());
        }
        self.check_live()
    }

    fn snapshot(
        target: &CgroupTarget,
        observer: &super::SiblingObserver,
    ) -> Result<super::observed_identity::Observation, GuardError> {
        if target.kernel_boot_id
            != current_boot_id().map_err(|_| {
                GuardError::ObservationUnavailable("cannot read current kernel boot ID")
            })?
        {
            return Err(GuardError::Identity("kernel boot ID mismatch"));
        }
        let observation = super::observed_identity::observe(
            observer,
            &agentsight_enforcement_protocol::KubernetesCgroupIdentity {
                pod_uid: target.pod_uid,
                container_id: target.container_id.clone(),
                container_name: None,
            },
        )
        .map_err(|error| match error {
            GuardError::Bpf(_) => {
                log::warn!("mountless cgroup observation failed: {error}");
                GuardError::ObservationUnavailable("kernel sibling observer failed")
            }
            _ => error,
        })?;
        if observation.id != target.cgroup_id.get()
            || observation.ancestors.len() != target.root_level as usize + 1
        {
            return Err(GuardError::Identity(
                "observed cgroup ID or root level changed",
            ));
        }
        Ok(observation)
    }

    pub(super) fn directory(&self) -> Option<&File> {
        match &self.source {
            IdentitySource::Directory(directory) => Some(directory),
            IdentitySource::Observed { .. } => None,
        }
    }

    pub(super) fn check_observed_live(&self) -> Result<(), GuardError> {
        if let IdentitySource::Observed { serial, observer } = &self.source {
            let expected = serial.ok_or(GuardError::ObservationUnavailable(
                "target has not been registered",
            ))?;
            let found = Self::snapshot(&self.target, observer)?;
            if found.serial != expected
                || !found
                    .ancestors
                    .into_iter()
                    .rev()
                    .eq(self.ancestors.iter().copied())
            {
                return Err(GuardError::Identity(
                    "registered cgroup incarnation changed",
                ));
            }
        }
        Ok(())
    }

    pub(super) fn check_live(&self) -> Result<(), GuardError> {
        let Some(directory) = self.directory() else {
            return self.check_observed_live();
        };
        if directory.metadata()?.nlink() == 0 || self.target.kernel_boot_id != current_boot_id()? {
            return Err(GuardError::Identity("registered cgroup is no longer live"));
        }
        // O_PATH目录引用可在rmdir后继续存在，nlink不足以证明对应控制文件仍有效。
        let _membership = open_at(directory, c"cgroup.procs", libc::O_RDONLY)?;
        Ok(())
    }
}

/// 读取当前业务同内核实例标识；不使用宿主缓存代替客体内核。
pub fn current_boot_id() -> Result<Uuid, GuardError> {
    Uuid::parse_str(std::fs::read_to_string("/proc/sys/kernel/random/boot_id")?.trim())
        .map_err(|_| GuardError::Identity("invalid kernel boot ID"))
}

fn check_directory(
    target: &CgroupTarget,
    directory: &File,
) -> Result<std::fs::Metadata, GuardError> {
    target.validate()?;
    if target.kernel_boot_id != current_boot_id()? {
        return Err(GuardError::Identity("kernel boot ID mismatch"));
    }
    let metadata = directory.metadata()?;
    let mut stat = std::mem::MaybeUninit::<libc::statfs>::uninit();
    // SAFETY: 有效借用FD和完整输出结构，成功后完整初始化。
    if unsafe { libc::fstatfs(directory.as_raw_fd(), stat.as_mut_ptr()) } != 0 {
        return Err(std::io::Error::last_os_error().into());
    }
    let stat = unsafe { stat.assume_init() };
    let (magic, marker) = match target.hierarchy {
        agentsight_enforcement_protocol::CgroupHierarchy::V1Memory => {
            (0x27e0eb, c"memory.limit_in_bytes")
        }
        agentsight_enforcement_protocol::CgroupHierarchy::V2Unified => {
            (0x63677270, c"cgroup.procs")
        }
    };
    if stat.f_type != magic || !metadata.is_dir() || metadata.nlink() == 0 {
        return Err(GuardError::Identity(
            "not a live directory in the requested cgroup hierarchy",
        ));
    }
    let _controller = open_at(directory, marker, libc::O_RDONLY)?;
    if metadata.ino() != target.cgroup_id.get() {
        return Err(GuardError::Identity("cgroup FD and ID mismatch"));
    }
    Ok(metadata)
}

fn open_at(directory: &File, name: &CStr, flags: i32) -> Result<File, GuardError> {
    // SAFETY: 目录 FD 有效，CStr 终止正确；只打开固定控制器文件或父目录。
    let fd = unsafe {
        libc::openat(
            directory.as_raw_fd(),
            name.as_ptr(),
            flags | libc::O_CLOEXEC | libc::O_NOFOLLOW,
        )
    };
    if fd < 0 {
        return Err(std::io::Error::last_os_error().into());
    }
    // SAFETY: 成功的新 FD 唯一移交给 File。
    Ok(unsafe { File::from_raw_fd(fd) })
}
