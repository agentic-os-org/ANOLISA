//! 部署侧可信容器视图配置；不接受普通控制请求提供任意宿主路径。
use super::{CgroupObjectProvider, provider::ObservedScope};
use crate::cgroup_file_guard::{RegisteredFileView, containerd_leaf, open_directory};
use agentsight_enforcement_protocol::KubernetesCgroupIdentity;
use serde_json::Value;
use std::collections::BTreeMap;
use std::fs::{File, OpenOptions};
use std::io::{self, Read};
use std::os::fd::AsRawFd;
use std::os::unix::fs::{MetadataExt, OpenOptionsExt};
use std::path::{Path, PathBuf};

/// 仅用于显式启用cgroup执行适配的可信部署配置，不改变旧PID服务默认配置。
pub struct CgroupDeployment {
    /// 逐对象核验后的提供者；不据此声称完整映射预检或恢复已完成。
    pub provider: CgroupObjectProvider,
    /// 唯一可信控制调用UID，必须显式提供。
    pub trusted_uid: u32,
    /// 可选私有空bpffs目录，部署侧准备；不会自动挂载或清理其他pins。
    pub pin_directory: Option<PathBuf>,
}

impl CgroupDeployment {
    /// 读取最多32KiB的本人拥有私有普通配置文件，拒绝链接和宽权限。
    ///
    /// targets为可信发现端的完整CgroupTarget、directory和view路径；普通注册仍是精简请求。
    pub fn read(path: &Path) -> anyhow::Result<Self> {
        let mut file = OpenOptions::new()
            .read(true)
            .custom_flags(libc::O_NOFOLLOW | libc::O_CLOEXEC | libc::O_NONBLOCK)
            .open(path)?;
        let metadata = file.metadata()?;
        anyhow::ensure!(
            metadata.is_file()
                && metadata.uid() == unsafe { libc::geteuid() }
                && metadata.nlink() == 1
                && metadata.mode() & 0o077 == 0
                && metadata.len() <= 32768,
            "cgroup deployment requires an owned private regular configuration file <=32KiB"
        );
        let mut data = String::new();
        file.by_ref().take(32769).read_to_string(&mut data)?;
        anyhow::ensure!(
            data.len() <= 32768,
            "cgroup configuration grew beyond size limit"
        );
        let value: Value = serde_json::from_str(&data)?;
        let root = value
            .as_object()
            .ok_or_else(|| anyhow::anyhow!("configuration object required"))?;
        anyhow::ensure!(
            root.keys().all(|key| matches!(
                key.as_str(),
                "version" | "trusted_uid" | "pin_directory" | "targets" | "observed_kubernetes"
            )),
            "unknown deployment field"
        );
        anyhow::ensure!(
            value["version"].as_u64() == Some(1),
            "unsupported deployment configuration version"
        );
        let trusted_uid = u32::try_from(
            value["trusted_uid"]
                .as_u64()
                .ok_or_else(|| anyhow::anyhow!("trusted_uid required"))?,
        )?;
        let pin_directory = match root.get("pin_directory") {
            None => None,
            Some(value) => Some(PathBuf::from(
                value
                    .as_str()
                    .filter(|path| Path::new(path).is_absolute())
                    .ok_or_else(|| anyhow::anyhow!("absolute pin_directory required"))?,
            )),
        };
        if let Some(observed) = root.get("observed_kubernetes") {
            anyhow::ensure!(
                !root.contains_key("targets") && pin_directory.is_none(),
                "mountless mode cannot mix directory targets or pinned recovery"
            );
            let (pod_uid, scope, view) = observed_view(observed)?;
            let mut provider = CgroupObjectProvider::default();
            provider.set_observed_view(pod_uid, scope, view)?;
            return Ok(Self {
                provider,
                trusted_uid,
                pin_directory,
            });
        }
        let targets = value["targets"]
            .as_array()
            .ok_or_else(|| anyhow::anyhow!("targets array required"))?;
        anyhow::ensure!(
            !targets.is_empty() && targets.len() <= 8,
            "expected 1..8 configured container objects"
        );
        let mut provider = CgroupObjectProvider::default();
        for value in targets {
            let object = value
                .as_object()
                .ok_or_else(|| anyhow::anyhow!("configured target object required"))?;
            anyhow::ensure!(
                object
                    .keys()
                    .all(|key| matches!(key.as_str(), "target" | "directory" | "view")),
                "unknown configured object field"
            );
            let target = serde_json::from_value(value["target"].clone())?;
            let directory = absolute_path(&value["directory"])?;
            let view = absolute_path(&value["view"])?;
            provider
                .configure(target, open_directory(directory)?, open_directory(view)?)
                .map_err(|error| {
                    anyhow::anyhow!(
                        "configured object verification: {}: {}",
                        error.code,
                        error.message
                    )
                })?;
        }
        Ok(Self {
            provider,
            trusted_uid,
            pin_directory,
        })
    }
}
fn observed_view(value: &Value) -> anyhow::Result<(uuid::Uuid, ObservedScope, RegisteredFileView)> {
    let fields = value
        .as_object()
        .ok_or_else(|| anyhow::anyhow!("observed_kubernetes object required"))?;
    let pod_uid: uuid::Uuid = serde_json::from_value(value["pod_uid"].clone())?;
    anyhow::ensure!(!pod_uid.is_nil(), "nonzero Pod UID required");
    let generation = value["file_view_generation"]
        .as_u64()
        .filter(|n| *n > 0)
        .ok_or_else(|| anyhow::anyhow!("nonzero file view generation required"))?;
    if let Some(path) = fields.get("view") {
        anyhow::ensure!(
            fields.len() == 3,
            "view cannot be combined with multi-view fields"
        );
        let view = RegisteredFileView::new(open_directory(absolute_path(path)?)?, generation)?;
        return Ok((pod_uid, ObservedScope::Pod, view));
    }
    anyhow::ensure!(
        fields.len() == 5
            && fields.contains_key("container_id") != fields.contains_key("container_name"),
        "mapped configuration requires exactly one of container_id or container_name alongside pod_uid, file_view_generation, workload_mounts and views"
    );
    let scope = if let Some(name) = fields.get("container_name") {
        let name = name
            .as_str()
            .filter(|name| KubernetesCgroupIdentity::valid_container_name(name))
            .ok_or_else(|| anyhow::anyhow!("valid target container_name required"))?;
        ObservedScope::ContainerName(name.to_owned())
    } else {
        let id = value["container_id"]
            .as_str()
            .filter(|id| containerd_leaf(id).is_some())
            .ok_or_else(|| {
                anyhow::anyhow!("container_id requires containerd:// and 64 lowercase hex digits")
            })?;
        ObservedScope::Instance(id.to_owned())
    };
    let boundaries = value["workload_mounts"]
        .as_array()
        .ok_or_else(|| anyhow::anyhow!("complete workload_mounts array required"))?;
    let mappings = value["views"]
        .as_array()
        .ok_or_else(|| anyhow::anyhow!("views array required"))?;
    anyhow::ensure!(
        !mappings.is_empty() && mappings.len() <= boundaries.len(),
        "invalid views count"
    );
    let mut mounts = BTreeMap::<String, Option<File>>::new();
    for boundary in boundaries {
        let path = boundary
            .as_str()
            .ok_or_else(|| anyhow::anyhow!("workload mount path required"))?;
        anyhow::ensure!(
            mounts.insert(path.to_owned(), None).is_none(),
            "duplicate workload mount boundary"
        );
    }
    for mapping in mappings {
        let fields = mapping
            .as_object()
            .ok_or_else(|| anyhow::anyhow!("view mapping object required"))?;
        anyhow::ensure!(
            fields.len() == 4,
            "view requires business_path, local_path, device and inode"
        );
        let business = mapping["business_path"]
            .as_str()
            .ok_or_else(|| anyhow::anyhow!("business_path required"))?;
        let slot = mounts
            .get_mut(business)
            .ok_or_else(|| anyhow::anyhow!("view {business} is not a declared workload mount"))?;
        anyhow::ensure!(
            slot.is_none(),
            "duplicate view for workload mount {business}"
        );
        let path = absolute_path(&mapping["local_path"])?;
        let device = mapping["device"]
            .as_u64()
            .ok_or_else(|| anyhow::anyhow!("workload root device required"))?;
        let inode = mapping["inode"]
            .as_u64()
            .filter(|value| *value != 0)
            .ok_or_else(|| anyhow::anyhow!("nonzero workload root inode required"))?;
        *slot = Some(
            verified_root(path, device, inode)
                .map_err(|error| anyhow::anyhow!("file view for {business}: {error}"))?,
        );
    }
    let view = RegisteredFileView::from_trusted_mounts(mounts.into_iter().collect(), generation)?;
    Ok((pod_uid, scope, view))
}

fn verified_root(path: &Path, device: u64, inode: u64) -> anyhow::Result<File> {
    let path_text = path
        .to_str()
        .ok_or_else(|| anyhow::anyhow!("UTF-8 view root required"))?;
    anyhow::ensure!(
        path_text.len() <= 4096
            && !path_text.chars().any(char::is_control)
            && path_text.strip_prefix('/').is_some_and(|path| {
                path.split('/').all(|part| !matches!(part, "" | "." | ".."))
            }),
        "normalized non-root local path required"
    );
    let parent = path
        .parent()
        .ok_or_else(|| anyhow::anyhow!("view parent required"))?;
    let root = open_directory(path)?;
    let metadata = root.metadata()?;
    // Identity comes from the trusted workload-side view, not from the same local path.
    anyhow::ensure!(
        metadata.dev() == device && metadata.ino() == inode,
        "workload root identity mismatch"
    );
    let parent = open_directory(parent)?;
    anyhow::ensure!(
        mount_id(&root)? != mount_id(&parent)?,
        "local view must be a mount root"
    );
    let mut status = std::mem::MaybeUninit::<libc::statvfs>::uninit();
    // SAFETY: The root FD is live and fstatvfs writes the output on success.
    if unsafe { libc::fstatvfs(root.as_raw_fd(), status.as_mut_ptr()) } != 0 {
        return Err(io::Error::last_os_error().into());
    }
    // SAFETY: fstatvfs returned success.
    let status = unsafe { status.assume_init() };
    anyhow::ensure!(
        status.f_flag & libc::ST_RDONLY != 0,
        "local view mount must be read-only"
    );
    Ok(root)
}

fn mount_id(file: &File) -> io::Result<u64> {
    let mut stat = std::mem::MaybeUninit::<libc::statx>::uninit();
    // SAFETY: AT_EMPTY_PATH uses a live FD and writes the provided stat buffer on success.
    let result = unsafe {
        libc::statx(
            file.as_raw_fd(),
            c"".as_ptr(),
            libc::AT_EMPTY_PATH,
            libc::STATX_MNT_ID,
            stat.as_mut_ptr(),
        )
    };
    if result != 0 {
        return Err(io::Error::last_os_error());
    }
    // SAFETY: statx returned success; check the requested field is present.
    let stat = unsafe { stat.assume_init() };
    if stat.stx_mask & libc::STATX_MNT_ID == 0 {
        return Err(io::Error::other("mount identity unavailable"));
    }
    Ok(stat.stx_mnt_id)
}

fn absolute_path(value: &Value) -> anyhow::Result<&Path> {
    let path = Path::new(
        value
            .as_str()
            .ok_or_else(|| anyhow::anyhow!("path string required"))?,
    );
    anyhow::ensure!(path.is_absolute(), "absolute configured path required");
    Ok(path)
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn legacy_view_is_accepted_but_cannot_mix_with_multiple_roots() {
        let mut value = json!({
            "pod_uid": uuid::Uuid::new_v4(), "view": "/", "file_view_generation": 1,
        });
        let (_, scope, view) = observed_view(&value).unwrap();
        assert!(matches!(scope, ObservedScope::Pod));
        assert_eq!(view.generation(), 1);
        value["views"] = json!([]);
        assert!(observed_view(&value).is_err());
    }

    #[test]
    fn mapped_views_require_container_and_declared_workload_boundary() {
        let mut value = json!({
            "pod_uid": uuid::Uuid::new_v4(), "file_view_generation": 1,
            "workload_mounts": ["/data"],
            "views": [{"business_path":"/work", "local_path":"/views/work", "device": 1, "inode": 1}],
        });
        for invalid in [
            "workload".to_owned(),
            format!("docker://{}", "a".repeat(64)),
            format!("containerd://{}", "a".repeat(63)),
            format!("containerd://{}", "a".repeat(65)),
            format!("containerd://{}", "A".repeat(64)),
            format!("containerd://{}", "g".repeat(64)),
        ] {
            value["container_id"] = json!(invalid);
            let error = observed_view(&value).err().unwrap();
            assert!(
                error.to_string().contains("container_id"),
                "{invalid}: {error}"
            );
        }
        value["container_id"] = json!(format!("containerd://{}", "a9".repeat(32)));
        assert!(
            observed_view(&value)
                .err()
                .unwrap()
                .to_string()
                .contains("not a declared workload mount")
        );
    }

    #[test]
    #[ignore = "requires two independently mounted and read-only mirrored fixture directories"]
    fn opens_verified_roots_on_two_real_mounts() {
        let fixture = PathBuf::from(std::env::var_os("SIGHT_MAPPED_VIEW_FIXTURE").unwrap());
        let views: Vec<_> = ["a", "b"]
            .into_iter()
            .map(|name| {
                let identity = std::fs::metadata(fixture.join(format!("source-{name}"))).unwrap();
                json!({
                    "business_path": format!("/work/{name}"),
                    "local_path": fixture.join(format!("view-{name}")),
                    "device": identity.dev(), "inode": identity.ino(),
                })
            })
            .collect();
        let mut config = json!({
            "pod_uid": uuid::Uuid::new_v4(), "file_view_generation": 7,
            "container_name": "agent", "workload_mounts": ["/work/a", "/work/b"],
            "views": views,
        });
        let (pod, scope, view) = observed_view(&config).unwrap();
        assert!(!pod.is_nil());
        assert!(matches!(scope, ObservedScope::ContainerName(name) if name == "agent"));
        assert_eq!(view.generation(), 7);
        let expected_id = format!("containerd://{}", "a9".repeat(32));
        config["container_id"] = json!(expected_id);
        assert!(observed_view(&config).is_err());
        config.as_object_mut().unwrap().remove("container_name");
        let (_, scope, view) = observed_view(&config).unwrap();
        assert!(matches!(scope, ObservedScope::Instance(id) if id == expected_id));
        assert_eq!(view.generation(), 7);
    }

    #[test]
    fn mapped_root_requires_expected_identity_and_a_mount_root() {
        let temporary = std::env::temp_dir().join(format!("sight-root-{}", uuid::Uuid::new_v4()));
        std::fs::create_dir(&temporary).unwrap();
        let metadata = std::fs::metadata(&temporary).unwrap();
        let wrong_identity = verified_root(&temporary, metadata.dev(), metadata.ino() ^ 1);
        let ordinary_directory = verified_root(&temporary, metadata.dev(), metadata.ino());
        std::fs::remove_dir(&temporary).unwrap();
        assert!(
            wrong_identity
                .unwrap_err()
                .to_string()
                .contains("identity mismatch")
        );
        assert!(ordinary_directory.is_err());
    }
}
