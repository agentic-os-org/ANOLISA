//! 部署侧可信容器视图配置；不接受普通控制请求提供任意宿主路径。
use super::CgroupObjectProvider;
use crate::cgroup_file_guard::open_directory;
use serde_json::Value;
use std::fs::OpenOptions;
use std::io::Read;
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
            let fields = observed
                .as_object()
                .ok_or_else(|| anyhow::anyhow!("observed_kubernetes object required"))?;
            anyhow::ensure!(
                fields.len() == 3,
                "mountless configuration requires pod_uid, view and file_view_generation"
            );
            let pod_uid: uuid::Uuid = serde_json::from_value(observed["pod_uid"].clone())?;
            anyhow::ensure!(!pod_uid.is_nil(), "nonzero Pod UID required");
            let generation = observed["file_view_generation"]
                .as_u64()
                .filter(|n| *n > 0)
                .ok_or_else(|| anyhow::anyhow!("nonzero file view generation required"))?;
            let view = open_directory(absolute_path(&observed["view"])?)?;
            let mut provider = CgroupObjectProvider::default();
            provider.set_observed_view(pod_uid, view, generation)?;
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
fn absolute_path(value: &Value) -> anyhow::Result<&Path> {
    let path = Path::new(
        value
            .as_str()
            .ok_or_else(|| anyhow::anyhow!("path string required"))?,
    );
    anyhow::ensure!(path.is_absolute(), "absolute configured path required");
    Ok(path)
}
