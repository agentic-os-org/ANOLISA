//! 显式受信对象登记与文件视图缓存；不会从请求自报的宿主路径取得对象。

use std::collections::HashMap;
use std::fs::File;
use std::os::unix::fs::MetadataExt;
use std::path::{Path, PathBuf};

use agentsight_enforcement_protocol::{
    CgroupCoverageMode, CgroupPolicyRequest, CgroupTarget, RemoteError,
};
use uuid::Uuid;

use super::{CgroupDeployment, CgroupProvider, failure};
use crate::cgroup_file_guard::{RegisteredCgroup, RegisteredFileView};

struct Objects {
    target: CgroupTarget,
    directory: File,
    view: File,
}

/// 可信对象库；完整模式缺少映射保证时拒绝，普通调用必须显式选择范围。
#[derive(Default)]
pub struct CgroupObjectProvider {
    objects: HashMap<Uuid, Objects>,
    preconfigured: Vec<Objects>,
    reload: Option<ReloadSource>,
    observed: Option<ObservedView>,
}

pub(super) enum ObservedScope {
    Pod,
    Instance(String),
    ContainerName(String),
}

impl ObservedScope {
    fn admit(
        &self,
        identity: &agentsight_enforcement_protocol::KubernetesCgroupIdentity,
    ) -> Result<(), RemoteError> {
        match self {
            Self::Pod => Ok(()),
            Self::Instance(id) if *id == identity.container_id => Ok(()),
            Self::ContainerName(expected) => match identity.container_name.as_deref() {
                None => Err(failure(
                    "container_name_required",
                    "trusted container name is required for the configured file view",
                )),
                Some(name) if expected == name => Ok(()),
                Some(_) => Err(failure(
                    "target_stale",
                    "container name does not match the configured file view",
                )),
            },
            Self::Instance(_) => Err(failure(
                "target_stale",
                "container instance does not match the configured file view",
            )),
        }
    }
}

struct ObservedView {
    pod_uid: Uuid,
    scope: ObservedScope,
    view: RegisteredFileView,
    observer: std::sync::Arc<crate::cgroup_file_guard::SiblingObserver>,
}

impl CgroupObjectProvider {
    pub(super) fn set_observed_view(
        &mut self,
        pod_uid: Uuid,
        scope: ObservedScope,
        view: RegisteredFileView,
    ) -> Result<(), crate::cgroup_file_guard::GuardError> {
        self.observed = Some(ObservedView {
            pod_uid,
            scope,
            view,
            observer: std::sync::Arc::new(crate::cgroup_file_guard::SiblingObserver::load()?),
        });
        Ok(())
    }
}

struct ReloadSource {
    path: PathBuf,
    trusted_uid: u32,
    pin_directory: Option<PathBuf>,
}

impl CgroupObjectProvider {
    /// 固定持有者使用的私有配置来源；只在未知根登记时刷新，不轮询或改变授权。
    pub(super) fn enable_reload(&mut self, path: &Path, uid: u32, pins: Option<PathBuf>) {
        self.reload = Some(ReloadSource {
            path: path.to_path_buf(),
            trusted_uid: uid,
            pin_directory: pins,
        });
    }

    fn refresh(&mut self) -> Result<(), RemoteError> {
        let Some(source) = &self.reload else {
            return Ok(());
        };
        let deployment = CgroupDeployment::read(&source.path).map_err(|error| {
            failure(
                "target_identity_unavailable",
                format!("trusted configuration refresh: {error}"),
            )
        })?;
        if deployment.trusted_uid != source.trusted_uid
            || deployment.pin_directory != source.pin_directory
        {
            return Err(failure(
                "registration_conflict",
                "configuration refresh cannot change trusted_uid or pin_directory",
            ));
        }
        self.merge(deployment.provider.preconfigured)
    }

    fn merge(&mut self, candidates: Vec<Objects>) -> Result<(), RemoteError> {
        let mut additions = Vec::new();
        for candidate in candidates {
            if let Some(previous) = self
                .preconfigured
                .iter()
                .find(|item| same_root(&item.target, &candidate.target))
            {
                let mut identity = candidate.target.clone();
                // 配置中的临时登记ID不是Sight签发的ID；其余实例与视图字段必须保持不变。
                identity.registration_id = previous.target.registration_id;
                if identity != previous.target
                    || object_identity(&candidate.directory)?
                        != object_identity(&previous.directory)?
                    || object_identity(&candidate.view)? != object_identity(&previous.view)?
                {
                    return Err(failure(
                        "registration_conflict",
                        "configured root identity or file view changed; retained objects untouched",
                    ));
                }
            } else {
                additions.push(candidate);
            }
        }
        if self.preconfigured.len() + additions.len() > 8 {
            return Err(failure(
                "capacity_exceeded",
                "retained configured root limit; no roots replaced",
            ));
        }
        // 整份核验后才增加候选对象；配置删除条目不解绑、不释放、不复用旧根槽。
        self.preconfigured.extend(additions);
        Ok(())
    }

    /// 可信部署方登记容器对象及正确业务视图，普通控制JSON不能提交宿主路径。
    pub fn configure(
        &mut self,
        target: CgroupTarget,
        directory: File,
        view: File,
    ) -> Result<(), RemoteError> {
        if self.preconfigured.len() >= 8 {
            return Err(failure("capacity_exceeded", "configured root limit"));
        }
        let registered =
            RegisteredCgroup::verify_with_kernel(target, directory.try_clone().map_err(io_error)?)
                .map_err(|error| failure("target_identity_unavailable", error.to_string()))?;
        if !view.metadata().map_err(io_error)?.is_dir() {
            return Err(failure("invalid_file_object", "directory view required"));
        }
        if self.preconfigured.iter().any(|item| {
            item.target.cgroup_id == registered.target().cgroup_id
                && item.target.hierarchy == registered.target().hierarchy
        }) {
            return Err(failure(
                "registration_conflict",
                "duplicate configured object",
            ));
        }
        self.preconfigured.push(Objects {
            target: registered.target().clone(),
            directory,
            view,
        });
        Ok(())
    }

    /// 接入端负责认证来源和容器归属；此处再核验类型、内核身份和完整层级。
    pub fn provide(
        &mut self,
        target: CgroupTarget,
        directory: File,
        view: File,
    ) -> Result<(), RemoteError> {
        let registered = RegisteredCgroup::verify_with_kernel(
            target.clone(),
            directory.try_clone().map_err(io_error)?,
        )
        .map_err(|error| failure("target_identity_unavailable", error.to_string()))?;
        if registered.target() != &target || !view.metadata().map_err(io_error)?.is_dir() {
            return Err(failure("invalid_file_object", "view is not a directory"));
        }
        if let Some(previous) = self.objects.get(&target.registration_id) {
            if previous.target != target {
                return Err(failure("registration_conflict", "target changed"));
            }
            return Ok(());
        }
        if self.objects.len() >= 8 {
            return Err(failure("capacity_exceeded", "object registrations"));
        }
        self.objects.insert(
            target.registration_id,
            Objects {
                target,
                directory,
                view,
            },
        );
        Ok(())
    }

    fn objects(&self, target: &CgroupTarget) -> Result<&Objects, RemoteError> {
        let objects = self.objects.get(&target.registration_id).ok_or_else(|| {
            failure(
                "target_identity_unavailable",
                "trusted objects not provided",
            )
        })?;
        if objects.target != *target {
            return Err(failure(
                "registration_conflict",
                "target and provided objects mismatch",
            ));
        }
        Ok(objects)
    }
}

impl CgroupProvider for CgroupObjectProvider {
    fn observed_mode(&self) -> bool {
        self.observed.is_some()
    }

    fn register_observed(
        &self,
        request: &agentsight_enforcement_protocol::ObservedCgroupRegistrationRequest,
        registration_id: Uuid,
    ) -> Result<RegisteredCgroup, RemoteError> {
        let view = self
            .observed
            .as_ref()
            .ok_or_else(crate::backend::observed_target_unavailable)?;
        let identity = request
            .kubernetes_identity()
            .map_err(|error| failure("invalid_request", error.to_string()))?;
        if view.pod_uid != identity.pod_uid {
            return Err(failure(
                "target_stale",
                "target does not match the configured Pod",
            ));
        }
        view.scope.admit(identity)?;
        RegisteredCgroup::observed(
            CgroupTarget {
                registration_id,
                kernel_boot_id: request.kernel_boot_id,
                hierarchy: request.hierarchy,
                cgroup_id: request.cgroup_id,
                root_level: request.root_level,
                pod_uid: identity.pod_uid,
                container_id: identity.container_id.clone(),
                include_descendants: true,
                file_view_generation: view.view.generation(),
            },
            std::sync::Arc::clone(&view.observer),
        )
        .map_err(super::guard_error)
    }

    fn register(
        &mut self,
        request: &agentsight_enforcement_protocol::CgroupRegistrationRequest,
    ) -> Result<RegisteredCgroup, RemoteError> {
        let matches = |item: &Objects| {
            item.target.kernel_boot_id == request.kernel_boot_id
                && item.target.cgroup_id == request.cgroup_id
                && item.target.hierarchy == request.hierarchy
        };
        if !self.preconfigured.iter().any(matches) {
            self.refresh()?;
        }
        let source = self
            .preconfigured
            .iter()
            .find(|item| matches(item))
            .ok_or_else(|| {
                failure(
                    "target_identity_unavailable",
                    "trusted container object was not provided",
                )
            })?;
        let previous = self.objects.values().find(|item| {
            item.target.kernel_boot_id == request.kernel_boot_id
                && item.target.cgroup_id == request.cgroup_id
                && item.target.hierarchy == request.hierarchy
        });
        let id = previous.map_or_else(Uuid::new_v4, |item| item.target.registration_id);
        let registered = RegisteredCgroup::resolve(
            request,
            source.directory.try_clone().map_err(io_error)?,
            source.target.pod_uid,
            source.target.container_id.clone(),
            source.target.file_view_generation,
            id,
        )
        .map_err(|error| failure("target_stale", error.to_string()))?;
        let target = registered.target().clone();
        if let std::collections::hash_map::Entry::Vacant(entry) = self.objects.entry(id) {
            entry.insert(Objects {
                target,
                directory: source.directory.try_clone().map_err(io_error)?,
                view: source.view.try_clone().map_err(io_error)?,
            });
        }
        Ok(registered)
    }
    fn view(&mut self, target: &CgroupTarget) -> Result<RegisteredFileView, RemoteError> {
        if let Some(view) = &self.observed {
            // The runtime only supplies targets it already admitted under the immutable view.
            if target.pod_uid != view.pod_uid
                || matches!(&view.scope, ObservedScope::Instance(id) if *id != target.container_id)
                || target.file_view_generation != view.view.generation()
            {
                return Err(failure(
                    "file_view_unavailable",
                    "configured business view changed",
                ));
            }
            return Ok(view.view.clone());
        }
        RegisteredFileView::new(
            self.objects(target)?.view.try_clone().map_err(io_error)?,
            target.file_view_generation,
        )
        .map_err(|error| failure("file_view_unavailable", error.to_string()))
    }
    fn preflight(
        &mut self,
        target: &CgroupTarget,
        policy: &CgroupPolicyRequest,
    ) -> Result<(), RemoteError> {
        if self.observed.is_none() {
            self.objects(target)?;
        }
        deletion_admission(policy)
    }
    // 单进程自身持有对象不等于跨sidecar重启保证，能力保持关闭。
    fn persistent_lifetime(&self) -> bool {
        false
    }
}

fn deletion_admission(policy: &CgroupPolicyRequest) -> Result<(), RemoteError> {
    use agentsight_enforcement_protocol::FileProtectionTargetKind;
    policy
        .validate()
        .map_err(|error| failure("invalid_request", error.to_string()))?;
    if policy.coverage_mode == CgroupCoverageMode::Full
        && policy
            .file_protection_policy
            .targets
            .iter()
            .any(|target| target.protections.read || target.protections.ordinary_write)
    {
        return Err(failure(
            "unsupported_environment",
            "nonfreezing mapping admission unavailable for read/write protection; no policy changed",
        ));
    }
    if policy.file_protection_policy.targets.iter().any(|target| {
        (policy.coverage_mode == CgroupCoverageMode::Full && !target.protections.delete)
            || (target.kind == FileProtectionTargetKind::ExactFile && !target.exclusions.is_empty())
    }) {
        return Err(failure(
            "unsupported_policy",
            "exact files require no exclusions; directory rules need a verified same-mount view; no policy changed",
        ));
    }
    // 完整模式只准入删除；普通调用模式由调用方显式选择，不把无锁扫描当完整映射证明。
    // 所有操作位仍进入真实对象解析和LSM提交，未覆盖的映射/异步入口在回执中单列。
    Ok(())
}

fn same_root(left: &CgroupTarget, right: &CgroupTarget) -> bool {
    left.kernel_boot_id == right.kernel_boot_id
        && left.hierarchy == right.hierarchy
        && left.cgroup_id == right.cgroup_id
}

fn object_identity(file: &File) -> Result<(u64, u64), RemoteError> {
    let metadata = file.metadata().map_err(io_error)?;
    Ok((metadata.dev(), metadata.ino()))
}

fn io_error(error: std::io::Error) -> RemoteError {
    failure("invalid_file_object", error.to_string())
}

#[cfg(test)]
mod tests {
    use super::*;
    use agentsight_enforcement_protocol::{KubernetesCgroupIdentity, PolicyMode};

    #[test]
    fn named_scope_admits_a_replacement_instance_but_not_a_different_container() {
        let mut identity = KubernetesCgroupIdentity {
            pod_uid: Uuid::new_v4(),
            container_id: "containerd://first".into(),
            container_name: None,
        };
        let named = ObservedScope::ContainerName("agent".into());
        let fixed = ObservedScope::Instance(identity.container_id.clone());
        assert_eq!(
            named.admit(&identity).unwrap_err().code,
            "container_name_required"
        );
        identity.container_name = Some("agent".into());
        assert!(named.admit(&identity).is_ok());
        assert!(fixed.admit(&identity).is_ok());
        identity.container_id = "containerd://replacement".into();
        assert!(named.admit(&identity).is_ok());
        assert_eq!(fixed.admit(&identity).unwrap_err().code, "target_stale");
        identity.container_name = Some("other-role".into());
        assert_eq!(named.admit(&identity).unwrap_err().code, "target_stale");
    }

    fn policy() -> CgroupPolicyRequest {
        CgroupPolicyRequest { coverage_mode: Default::default(), registration_id: Uuid::new_v4(), binding_id: Uuid::new_v4(),
            policy_id: "delete".into(), policy_revision: "1".into(), expected_generation: 0,
            policy_mode: PolicyMode::Enforce, file_view_generation: None,
            file_protection_policy: serde_json::from_value(serde_json::json!({"version":1,"topology_mode":"static_at_apply",
                "targets":[{"path":"/secret","kind":"exact_file","protections":{"read":false,"ordinary_write":false,"delete":true},"exclusions":[]}]})).unwrap() }
    }
    fn object(root: &Path, id: u64) -> Objects {
        use agentsight_enforcement_protocol::{CgroupHierarchy, CgroupId};
        Objects {
            target: CgroupTarget {
                registration_id: Uuid::new_v4(),
                kernel_boot_id: Uuid::from_u128(1),
                pod_uid: Uuid::from_u128(2),
                container_id: "fixture".into(),
                hierarchy: CgroupHierarchy::V1Memory,
                cgroup_id: CgroupId::new(id).unwrap(),
                root_level: 2,
                include_descendants: true,
                file_view_generation: 1,
            },
            directory: File::open(root).unwrap(),
            view: File::open(root).unwrap(),
        }
    }
    #[test]
    fn refresh_merge_retains_missing_roots_and_original_descriptors() {
        let root = Path::new("/");
        let mut provider = CgroupObjectProvider::default();
        let original = object(root, 1);
        let id = original.target.registration_id;
        provider.preconfigured.push(original);
        provider
            .merge(vec![object(root, 1), object(root, 2)])
            .unwrap();
        assert_eq!(provider.preconfigured.len(), 2);
        assert_eq!(provider.preconfigured[0].target.registration_id, id);
        provider.merge(vec![object(root, 3)]).unwrap();
        assert_eq!(provider.preconfigured.len(), 3);
    }
    #[test]
    fn refresh_changed_view_or_instance_rejects_entire_candidate_batch() {
        let root = Path::new("/");
        let other = Path::new("/proc");
        let mut provider = CgroupObjectProvider::default();
        provider.preconfigured.push(object(root, 1));
        let id = provider.preconfigured[0].target.registration_id;
        for change in 0..3 {
            let mut candidate = object(root, 1);
            match change {
                0 => candidate.view = File::open(other).unwrap(),
                1 => candidate.target.container_id = "other-instance".into(),
                _ => candidate.target.file_view_generation = 2,
            }
            assert_eq!(
                provider
                    .merge(vec![object(root, 2), candidate])
                    .unwrap_err()
                    .code,
                "registration_conflict"
            );
            assert_eq!(provider.preconfigured.len(), 1);
            assert_eq!(provider.preconfigured[0].target.registration_id, id);
        }
    }
    #[test]
    fn refresh_capacity_failure_does_not_evict_retained_roots() {
        let root = Path::new("/");
        let mut provider = CgroupObjectProvider {
            preconfigured: (1..=8).map(|id| object(root, id)).collect(),
            ..Default::default()
        };
        assert_eq!(
            provider.merge(vec![object(root, 9)]).unwrap_err().code,
            "capacity_exceeded"
        );
        assert_eq!(provider.preconfigured.len(), 8);
    }
    #[test]
    fn exact_deletion_does_not_require_memory_mapping_admission() {
        assert!(deletion_admission(&policy()).is_ok());
    }
    #[test]
    fn read_or_write_is_never_silently_dropped_from_deletion_request() {
        for read in [true, false] {
            let mut policy = policy();
            policy.file_protection_policy.targets[0].protections.read = read;
            policy.file_protection_policy.targets[0]
                .protections
                .ordinary_write = !read;
            assert_eq!(
                deletion_admission(&policy).unwrap_err().code,
                "unsupported_environment"
            );
        }
    }
    #[test]
    fn file_syscall_mode_is_explicit_and_never_discards_operations() {
        for kind in [
            agentsight_enforcement_protocol::FileProtectionTargetKind::ExactFile,
            agentsight_enforcement_protocol::FileProtectionTargetKind::DirectoryTree,
        ] {
            for read in [true, false] {
                let mut request = policy();
                request.coverage_mode = CgroupCoverageMode::FileSyscalls;
                request.file_protection_policy.targets[0].kind = kind;
                request.file_protection_policy.targets[0].protections.read = read;
                request.file_protection_policy.targets[0]
                    .protections
                    .ordinary_write = !read;
                request.file_protection_policy.targets[0].protections.delete = false;
                let original = request.clone();
                assert!(deletion_admission(&request).is_ok());
                assert_eq!(request, original);
                request.coverage_mode = CgroupCoverageMode::Full;
                assert_eq!(
                    deletion_admission(&request).unwrap_err().code,
                    "unsupported_environment"
                );
            }
        }
    }
    #[test]
    fn directory_deletion_is_supported_but_empty_policy_is_rejected() {
        let mut policy = policy();
        policy.file_protection_policy.targets[0].kind =
            agentsight_enforcement_protocol::FileProtectionTargetKind::DirectoryTree;
        assert!(deletion_admission(&policy).is_ok());
        policy.file_protection_policy.targets.clear();
        assert_eq!(
            deletion_admission(&policy).unwrap_err().code,
            "invalid_request"
        );
    }
}
