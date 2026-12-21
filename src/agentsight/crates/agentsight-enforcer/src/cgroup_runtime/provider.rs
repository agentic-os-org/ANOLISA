//! 显式受信对象登记与文件视图缓存；不会从请求自报的宿主路径取得对象。

use std::collections::HashMap;
use std::fs::File;

use agentsight_enforcement_protocol::{CgroupPolicyRequest, CgroupTarget, RemoteError};
use uuid::Uuid;

use super::{CgroupProvider, failure};
use crate::cgroup_file_guard::{RegisteredCgroup, RegisteredFileView};

struct Objects {
    target: CgroupTarget,
    directory: File,
    view: File,
}

/// 部署侧可信提供者登记的对象库。真实完整预检和持续持有条件缺少时保持失败。
#[derive(Default)]
pub struct CgroupObjectProvider {
    objects: HashMap<Uuid, Objects>,
    preconfigured: Vec<Objects>,
}

impl CgroupObjectProvider {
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
    fn register(
        &mut self,
        request: &agentsight_enforcement_protocol::CgroupRegistrationRequest,
    ) -> Result<RegisteredCgroup, RemoteError> {
        let source = self
            .preconfigured
            .iter()
            .find(|item| {
                item.target.kernel_boot_id == request.kernel_boot_id
                    && item.target.cgroup_id == request.cgroup_id
                    && item.target.hierarchy == request.hierarchy
            })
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
        self.objects(target)?;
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
    if policy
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
        !target.protections.delete
            || (target.kind == FileProtectionTargetKind::ExactFile && !target.exclusions.is_empty())
    }) {
        return Err(failure(
            "unsupported_policy",
            "deletion requires exact files without exclusions or same-mount directory rules; no policy changed",
        ));
    }
    // 已存在的内存映射不会执行目录项删除；真实inode/分配代际和删除hooks仍由执行面核验。
    // 不把这个准入条件推广为读写或任意目录树的无冻结映射预检。
    Ok(())
}

fn io_error(error: std::io::Error) -> RemoteError {
    failure("invalid_file_object", error.to_string())
}

#[cfg(test)]
mod tests {
    use super::*;
    use agentsight_enforcement_protocol::PolicyMode;
    fn policy() -> CgroupPolicyRequest {
        CgroupPolicyRequest { registration_id: Uuid::new_v4(), binding_id: Uuid::new_v4(),
            policy_id: "delete".into(), policy_revision: "1".into(), expected_generation: 0,
            policy_mode: PolicyMode::Enforce, file_view_generation: None,
            file_protection_policy: serde_json::from_value(serde_json::json!({"version":1,"topology_mode":"static_at_apply",
                "targets":[{"path":"/secret","kind":"exact_file","protections":{"read":false,"ordinary_write":false,"delete":true},"exclusions":[]}]})).unwrap() }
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
