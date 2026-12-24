//! 受信文件视图提供者。业务路径按登记的目录句柄解析，不在服务自身根中替换。

use std::ffi::CString;
use std::fs::{File, OpenOptions};
use std::io;
use std::os::fd::{AsRawFd, FromRawFd};
use std::os::unix::fs::{MetadataExt, OpenOptionsExt};
use std::path::{Component, Path};

use agentsight_enforcement_protocol::{
    CgroupCoverageMode, CgroupPolicyRequest, FileProtectionExclusionKind, FileProtectionTargetKind,
};

use super::{ExactFileProtection, GuardError};

/// 明确已授权的本地视图，由同内核提供者创建；不能从普通客户端任意路径创建。
#[derive(Clone)]
pub struct RegisteredFileView {
    roots: std::sync::Arc<ViewRoots>,
    generation: u64,
}

const MAX_WORKLOAD_MOUNTS: usize = 256;

struct WorkloadMount {
    prefix: String,
    root: Option<File>,
}

enum ViewRoots {
    Single(File),
    Mapped(Vec<WorkloadMount>),
}

struct RootResolver<'a> {
    prefix: &'a str,
    root: &'a File,
}

impl RegisteredFileView {
    /// 提供者负责证明此目录属于目标容器的正确文件视图。
    pub fn new(root: File, generation: u64) -> Result<Self, GuardError> {
        if !root.metadata()?.is_dir() || generation == 0 {
            return Err(GuardError::InvalidFile(
                "directory view and nonzero generation required",
            ));
        }
        Ok(Self {
            roots: std::sync::Arc::new(ViewRoots::Single(root)),
            generation,
        })
    }

    /// Builds a snapshot from trusted workload mount boundaries and verified root handles.
    ///
    /// The provider must bind the snapshot to a specific workload instance and supply
    /// all non-root mount boundaries, including unmirrored ones (`None`). Each handle
    /// must refer to the corresponding workload mount root, not merely a readable directory.
    pub fn from_trusted_mounts(
        mounts: Vec<(String, Option<File>)>,
        generation: u64,
    ) -> Result<Self, GuardError> {
        if generation == 0 || !mounts.iter().any(|(_, root)| root.is_some()) {
            return Err(GuardError::InvalidFile(
                "mapped file view requires a root and nonzero generation",
            ));
        }
        if mounts.len() > MAX_WORKLOAD_MOUNTS {
            return Err(GuardError::Capacity("workload mount boundaries"));
        }
        let mut mounts = mounts
            .into_iter()
            .map(|(prefix, root)| {
                validate_path(&prefix)?;
                if let Some(file) = &root
                    && !file.metadata()?.is_dir()
                {
                    return Err(GuardError::InvalidFile("mapped root must be a directory"));
                }
                Ok(WorkloadMount { prefix, root })
            })
            .collect::<Result<Vec<_>, GuardError>>()?;
        // A matching child prefix is always longer than its matching parent.
        mounts.sort_unstable_by(|a, b| {
            b.prefix
                .len()
                .cmp(&a.prefix.len())
                .then_with(|| a.prefix.cmp(&b.prefix))
        });
        if mounts
            .windows(2)
            .any(|pair| pair[0].prefix == pair[1].prefix)
        {
            return Err(GuardError::InvalidFile("duplicate workload mount boundary"));
        }
        Ok(Self {
            roots: std::sync::Arc::new(ViewRoots::Mapped(mounts)),
            generation,
        })
    }

    pub(crate) fn generation(&self) -> u64 {
        self.generation
    }

    fn resolver(&self, path: &str, is_tree: bool) -> Result<RootResolver<'_>, GuardError> {
        let mounts = match self.roots.as_ref() {
            ViewRoots::Single(root) => return Ok(RootResolver { prefix: "/", root }),
            ViewRoots::Mapped(mounts) => mounts,
        };
        // Search all workload boundaries, not just the mounts visible to Sight.
        let mount = mounts
            .iter()
            .find(|mount| is_under(path, &mount.prefix))
            .ok_or_else(|| GuardError::FileViewUnavailable(path.to_owned()))?;
        let root = mount
            .root
            .as_ref()
            .ok_or_else(|| GuardError::FileViewUnavailable(path.to_owned()))?;
        if is_tree
            && let Some(nested) = mounts
                .iter()
                .rev()
                .find(|mount| mount.prefix != path && is_under(&mount.prefix, path))
        {
            return Err(GuardError::CrossMountTree {
                target: path.to_owned(),
                mount: nested.prefix.clone(),
            });
        }
        Ok(RootResolver {
            prefix: &mount.prefix,
            root,
        })
    }

    /// 解析固定视图中的精确目标和目录树，所有持有对象在准备期间稳定。
    ///
    /// 不跟随符号链接或跨挂载；不支持的拓扑显式失败，不静默忽略目录项。
    pub fn resolve(&self, request: &CgroupPolicyRequest) -> Result<ResolvedFilePolicy, GuardError> {
        request
            .validate()
            .map_err(|_| GuardError::InvalidFile("invalid structured policy"))?;
        let mut resolved = ResolvedFilePolicy {
            entries: Vec::new(),
            boundaries: Vec::new(),
            names: Vec::new(),
            held: Vec::new(),
            view_generation: self.generation,
            transaction_id: uuid::Uuid::new_v4(),
        };
        for (index, target) in request.file_protection_policy.targets.iter().enumerate() {
            validate_path(&target.path)?;
            let root = self.resolver(
                &target.path,
                target.kind == FileProtectionTargetKind::DirectoryTree,
            )?;
            let file = root.open(&target.path)?;
            let metadata = file.metadata()?;
            let mask = u32::from(target.protections.read)
                | (u32::from(target.protections.ordinary_write) << 1)
                | (u32::from(target.protections.delete) << 2);
            if target.kind == FileProtectionTargetKind::ExactFile {
                if !target.exclusions.is_empty() {
                    return Err(GuardError::InvalidFile(
                        "exact target exclusions unsupported",
                    ));
                }
                resolved
                    .entries
                    .push(ExactFileProtection::new(file, target.protections)?);
                continue;
            }
            if !metadata.is_dir() {
                return Err(GuardError::InvalidFile("tree target is not a directory"));
            }
            let dev = metadata.dev();
            // Workload ancestors above this mount have no matching local directory.
            for path in Path::new(&target.path)
                .ancestors()
                .skip(1)
                .take_while(|path| path.starts_with(root.prefix))
            {
                let directory = root.open(
                    path.to_str()
                        .ok_or(GuardError::InvalidFile("invalid ancestor path"))?,
                )?;
                resolved.boundaries.push(TreeBoundary {
                    file: directory,
                    target: index as u32,
                    mask: 8,
                    exclusion: false,
                });
            }
            resolved.boundaries.push(TreeBoundary {
                file: file.try_clone()?,
                target: index as u32,
                mask,
                exclusion: false,
            });
            // 扫描只用于已有映射身份/硬链接风险预检；运行时树规则能覆盖以后新建文件。
            root.scan(
                &target.path,
                target,
                dev,
                &mut resolved,
                &mut 0,
                request.coverage_mode == CgroupCoverageMode::Full,
            )?;
            for exclusion in &target.exclusions {
                validate_path(&exclusion.path)?;
                if !is_under(&exclusion.path, &target.path) || exclusion.path == target.path {
                    return Err(GuardError::InvalidFile(
                        "exclusion must be strictly below its target",
                    ));
                }
                if exclusion.kind == FileProtectionExclusionKind::ExactEntry {
                    let path = Path::new(&exclusion.path);
                    let parent = path
                        .parent()
                        .and_then(Path::to_str)
                        .ok_or(GuardError::InvalidFile("exclusion parent absent"))?;
                    let name = path
                        .file_name()
                        .and_then(|name| name.to_str())
                        .ok_or(GuardError::InvalidFile("exclusion name invalid"))?;
                    if name.len() > 255 {
                        return Err(GuardError::InvalidFile("exclusion name exceeds 255 bytes"));
                    }
                    let parent = root.open(parent)?;
                    if !parent.metadata()?.is_dir() || parent.metadata()?.dev() != dev {
                        return Err(GuardError::InvalidFile(
                            "exclusion requires same-mount parent directory",
                        ));
                    }
                    resolved.names.push(NameExclusion {
                        parent,
                        name: name.as_bytes().to_vec(),
                        target: index as u32,
                    });
                    continue;
                }
                let file = root.open(&exclusion.path)?;
                if !file.metadata()?.is_dir() || file.metadata()?.dev() != dev {
                    return Err(GuardError::InvalidFile(
                        "exclusion requires a same-mount directory",
                    ));
                }
                resolved.boundaries.push(TreeBoundary {
                    file,
                    target: index as u32,
                    mask: 0,
                    exclusion: true,
                });
            }
            resolved.held.push(file);
        }
        Ok(resolved)
    }
}

impl RootResolver<'_> {
    fn scan(
        &self,
        path: &str,
        target: &agentsight_enforcement_protocol::FileProtectionTarget,
        dev: u64,
        resolved: &mut ResolvedFilePolicy,
        count: &mut usize,
        exact_entries: bool,
    ) -> Result<(), GuardError> {
        if target.exclusions.iter().any(|item| {
            item.kind == FileProtectionExclusionKind::DirectorySubtree && is_under(path, &item.path)
        }) {
            return Ok(());
        }
        if path.split('/').count() > 64 {
            return Err(GuardError::Capacity("tree path depth"));
        }
        *count += 1;
        if *count > 4096 {
            return Err(GuardError::Capacity("tree preflight entries"));
        }
        let directory = self.open(path)?;
        let metadata = directory.metadata()?;
        if metadata.dev() != dev {
            return Err(GuardError::InvalidFile("cross-mount tree unsupported"));
        }
        // proc/self 是已持有 FD 的重新打开，不读取业务 PID 或借用服务根解析业务路径。
        let listing = std::fs::read_dir(format!("/proc/self/fd/{}", directory.as_raw_fd()))?;
        for entry in listing {
            let entry = entry?;
            let name = entry.file_name();
            let name = name
                .to_str()
                .ok_or(GuardError::InvalidFile("non-UTF8 tree entry unsupported"))?;
            let child = format!("{}/{}", path.trim_end_matches('/'), name);
            let file = self.open(&child)?;
            let metadata = file.metadata()?;
            if metadata.dev() != dev {
                return Err(GuardError::InvalidFile("cross-mount tree unsupported"));
            }
            if metadata.is_dir() {
                self.scan(&child, target, dev, resolved, count, exact_entries)?;
            } else if metadata.is_file() {
                *count += 1;
                if *count > 4096 {
                    return Err(GuardError::Capacity("tree preflight entries"));
                }
                if target.exclusions.iter().any(|item| match item.kind {
                    FileProtectionExclusionKind::DirectorySubtree => is_under(&child, &item.path),
                    FileProtectionExclusionKind::ExactEntry => child == item.path,
                }) {
                    continue;
                }
                // 仅删除目录树按目录项匹配，无需把现有别名变成全inode规则。
                if !target.protections.read && !target.protections.ordinary_write {
                    continue;
                }
                if metadata.nlink() > 1 {
                    return Err(GuardError::InvalidFile(
                        "preexisting tree hard-link alias unsupported",
                    ));
                }
                // 普通调用按目录项实时匹配，静态inode规则不能抵消精确名称排除。
                if exact_entries {
                    resolved
                        .entries
                        .push(ExactFileProtection::new(file, target.protections)?);
                }
            } else {
                return Err(GuardError::InvalidFile("special file in tree unsupported"));
            }
        }
        resolved.held.push(directory);
        Ok(())
    }

    fn open(&self, path: &str) -> Result<File, GuardError> {
        if path == self.prefix {
            return Ok(self.root.try_clone()?);
        }
        validate_path(path)?;
        let relative = if self.prefix == "/" {
            &path[1..]
        } else {
            path.strip_prefix(self.prefix)
                .and_then(|suffix| suffix.strip_prefix('/'))
                .ok_or(GuardError::InvalidFile(
                    "path outside selected workload mount",
                ))?
        };
        let relative = CString::new(relative).map_err(|_| GuardError::InvalidFile("NUL path"))?;
        #[repr(C)]
        struct OpenHow {
            flags: u64,
            mode: u64,
            resolve: u64,
        }
        let how = OpenHow {
            flags: (libc::O_PATH | libc::O_CLOEXEC) as u64,
            mode: 0,
            resolve: 0x08 | 0x04 | 0x02 | 0x01,
        }; // BENEATH、NO_SYMLINKS、NO_MAGICLINKS、NO_XDEV。
        // SAFETY: 有效根FD、NUL终止相对路径及完整open_how，返回FD唯一接管。
        let fd = unsafe {
            libc::syscall(
                libc::SYS_openat2,
                self.root.as_raw_fd(),
                relative.as_ptr(),
                &how,
                std::mem::size_of::<OpenHow>(),
            )
        };
        if fd < 0 {
            return Err(io::Error::last_os_error().into());
        }
        Ok(unsafe { File::from_raw_fd(fd as i32) })
    }
}

/// 完整已解析数据，与请求代际一致；不是静态文件枚举的目录保护替代。
pub struct ResolvedFilePolicy {
    pub(super) entries: Vec<ExactFileProtection>,
    pub(super) boundaries: Vec<TreeBoundary>,
    pub(super) names: Vec<NameExclusion>,
    pub(super) held: Vec<File>,
    pub(super) view_generation: u64,
    /// 对应独立引用托管事务；提交时与代际一并写入内核激活记录。
    pub transaction_id: uuid::Uuid,
}

impl ResolvedFilePolicy {
    /// 准备代际的真实文件引用；内核提交前由独立受信持有者确认接管。
    pub fn object_references(&self) -> Result<Vec<File>, GuardError> {
        let mut files = Vec::new();
        for entry in &self.entries {
            files.push(entry.file.try_clone()?);
        }
        for boundary in &self.boundaries {
            files.push(boundary.file.try_clone()?);
        }
        for entry in &self.names {
            files.push(entry.parent.try_clone()?);
        }
        for file in &self.held {
            files.push(file.try_clone()?);
        }
        Ok(files)
    }
}

pub(super) struct NameExclusion {
    pub parent: File,
    pub name: Vec<u8>,
    pub target: u32,
}

pub(super) struct TreeBoundary {
    pub file: File,
    pub target: u32,
    pub mask: u32,
    pub exclusion: bool,
}

/// 授权部署侧显式配置的可读业务目录；不接受请求内自报宿主路径。
pub fn open_directory(path: &Path) -> Result<File, GuardError> {
    Ok(OpenOptions::new()
        .read(true)
        .custom_flags(libc::O_PATH | libc::O_DIRECTORY | libc::O_CLOEXEC | libc::O_NOFOLLOW)
        .open(path)?)
}

fn validate_path(path: &str) -> Result<(), GuardError> {
    if path == "/"
        || !path.starts_with('/')
        || path.len() > 4096
        || path.chars().any(char::is_control)
        || path
            .trim_start_matches('/')
            .split('/')
            .any(|part| part.is_empty() || matches!(part, "." | ".."))
        || path.starts_with("//")
        || Path::new(path)
            .components()
            .any(|item| matches!(item, Component::ParentDir | Component::CurDir))
    {
        return Err(GuardError::InvalidFile(
            "non-root normalized absolute path required",
        ));
    }
    Ok(())
}
fn is_under(path: &str, root: &str) -> bool {
    path == root
        || path
            .strip_prefix(root)
            .is_some_and(|suffix| suffix.starts_with('/'))
}

#[cfg(test)]
mod tests {
    use super::*;
    use agentsight_enforcement_protocol::{CgroupPolicyRequest, FileProtectionPolicy, PolicyMode};
    use uuid::Uuid;

    fn request(policy: serde_json::Value) -> CgroupPolicyRequest {
        CgroupPolicyRequest {
            registration_id: Uuid::new_v4(),
            binding_id: Uuid::new_v4(),
            file_view_generation: None,
            policy_id: "fixture".into(),
            policy_revision: "1".into(),
            expected_generation: 0,
            policy_mode: PolicyMode::Enforce,
            coverage_mode: Default::default(),
            file_protection_policy: serde_json::from_value::<FileProtectionPolicy>(policy).unwrap(),
        }
    }
    #[test]
    fn paths_reject_parent_and_noncanonical_components() {
        for path in ["/", "//a", "/a/./b", "/a/../b", "/a//b", "/a/", "a"] {
            assert!(validate_path(path).is_err(), "{path}");
        }
        assert!(validate_path("/a/b").is_ok());
        assert!(!is_under("/ab", "/a"));
    }
    #[test]
    fn tree_preparation_has_dynamic_boundaries_and_holds_objects() {
        let root = std::env::temp_dir().join(format!("sight-view-{}", Uuid::new_v4()));
        std::fs::create_dir_all(root.join("tree/excluded")).unwrap();
        std::fs::write(root.join("tree/secret"), b"synthetic").unwrap();
        std::fs::write(root.join("tree/excluded/allowed"), b"allowed").unwrap();
        let view = RegisteredFileView::new(open_directory(&root).unwrap(), 1).unwrap();
        let policy = request(
            serde_json::json!({"version":1,"topology_mode":"static_at_apply","targets":[{
            "path":"/tree","kind":"directory_tree","protections":{"read":true,"ordinary_write":false,"delete":false},
            "exclusions":[{"path":"/tree/excluded","kind":"directory_subtree"}]}]}),
        );
        let resolved = view.resolve(&policy).unwrap();
        assert_eq!(resolved.entries.len(), 1);
        assert_eq!(resolved.boundaries.len(), 3);
        assert!(resolved.boundaries.iter().any(|entry| entry.mask == 8));
        assert!(resolved.boundaries.iter().any(|entry| entry.exclusion));
        assert!(resolved.object_references().unwrap().len() >= 3);
        drop(resolved);
        drop(view);
        std::fs::remove_dir_all(root).unwrap();
    }
    #[test]
    fn exact_name_excludes_no_descendants_or_same_inode_aliases() {
        let root = std::env::temp_dir().join(format!("sight-name-{}", Uuid::new_v4()));
        std::fs::create_dir_all(root.join("tree/entry")).unwrap();
        std::fs::write(root.join("tree/entry/child"), b"synthetic").unwrap();
        std::fs::write(root.join("tree/excluded"), b"synthetic").unwrap();
        std::fs::hard_link(root.join("tree/excluded"), root.join("tree/alias")).unwrap();
        let view = RegisteredFileView::new(open_directory(&root).unwrap(), 1).unwrap();
        let policy = request(
            serde_json::json!({"version":1,"topology_mode":"static_at_apply","targets":[{
            "path":"/tree","kind":"directory_tree","protections":{"read":false,"ordinary_write":false,"delete":true},
            "exclusions":[{"path":"/tree/entry","kind":"exact_entry"},{"path":"/tree/excluded","kind":"exact_entry"},
                {"path":"/tree/future","kind":"exact_entry"}]}]}),
        );
        let resolved = view.resolve(&policy).unwrap();
        assert!(resolved.entries.is_empty());
        assert_eq!(resolved.names.len(), 3);
        assert!(resolved.names.iter().any(|entry| entry.name == b"future"));
        assert!(resolved.held.len() >= 3);
        drop(resolved);
        drop(view);
        std::fs::remove_dir_all(root).unwrap();
    }
    #[test]
    fn one_policy_resolves_separate_roots_and_the_nested_mount_root() {
        let fixture = std::env::temp_dir().join(format!("sight-roots-{}", Uuid::new_v4()));
        let a = fixture.join("local-a");
        let b = fixture.join("local-b");
        std::fs::create_dir_all(a.join("logs")).unwrap();
        std::fs::create_dir_all(&b).unwrap();
        std::fs::write(a.join("config"), b"a").unwrap();
        std::fs::write(b.join("member"), b"b").unwrap();
        let view = RegisteredFileView::from_trusted_mounts(
            vec![
                ("/work/data".into(), Some(open_directory(&a).unwrap())),
                (
                    "/work/data/secret".into(),
                    Some(open_directory(&b).unwrap()),
                ),
            ],
            7,
        )
        .unwrap();
        let mut policy = request(serde_json::json!({
            "version": 1, "topology_mode": "static_at_apply", "targets": [
                {"path": "/work/data/config", "kind": "exact_file", "exclusions": [],
                 "protections": {"read": true, "ordinary_write": false, "delete": false}},
                {"path": "/work/data/logs", "kind": "directory_tree", "exclusions": [],
                 "protections": {"read": true, "ordinary_write": false, "delete": false}},
                {"path": "/work/data/secret", "kind": "directory_tree",
                 "protections": {"read": true, "ordinary_write": false, "delete": false},
                 "exclusions": [{"path": "/work/data/secret/ignore", "kind": "exact_entry"}]}
            ]
        }));
        policy.coverage_mode = CgroupCoverageMode::FileSyscalls;
        let resolved = view.resolve(&policy).unwrap();
        assert_eq!(resolved.view_generation, 7);
        assert_eq!(resolved.entries.len(), 1);
        assert_eq!(
            resolved.entries[0].file.metadata().unwrap().ino(),
            std::fs::metadata(a.join("config")).unwrap().ino()
        );
        assert_eq!(resolved.boundaries.len(), 3);
        assert_eq!(resolved.names.len(), 1);
        assert_eq!(
            resolved.names[0].parent.metadata().unwrap().ino(),
            std::fs::metadata(&b).unwrap().ino()
        );
        assert!(matches!(
            view.resolver("/work/database/config", false),
            Err(GuardError::FileViewUnavailable(_))
        ));
        std::fs::remove_dir_all(fixture).unwrap();
    }

    #[test]
    fn unmirrored_mount_boundaries_reject_trees_and_prevent_parent_fallback() {
        let fixture = std::env::temp_dir().join(format!("sight-boundaries-{}", Uuid::new_v4()));
        std::fs::create_dir(&fixture).unwrap();
        let view = RegisteredFileView::from_trusted_mounts(
            vec![
                ("/data".into(), Some(open_directory(&fixture).unwrap())),
                ("/data/other".into(), None),
            ],
            1,
        )
        .unwrap();
        let mut policy = request(serde_json::json!({
            "version": 1, "topology_mode": "static_at_apply", "targets": [
                {"path": "/data", "kind": "directory_tree", "exclusions": [],
                 "protections": {"ordinary_write": false, "delete": true}}
            ]
        }));
        assert!(matches!(
            view.resolve(&policy),
            Err(GuardError::CrossMountTree { target, mount })
                if target == "/data" && mount == "/data/other"
        ));
        policy.file_protection_policy.targets[0].path = "/data/other/file".into();
        policy.file_protection_policy.targets[0].kind = FileProtectionTargetKind::ExactFile;
        assert!(matches!(
            view.resolve(&policy),
            Err(GuardError::FileViewUnavailable(path)) if path == "/data/other/file"
        ));
        assert!(matches!(
            RegisteredFileView::from_trusted_mounts(
                vec![
                    ("/data".into(), None),
                    ("/data".into(), Some(open_directory(&fixture).unwrap())),
                ],
                1,
            ),
            Err(GuardError::InvalidFile("duplicate workload mount boundary"))
        ));
        std::fs::remove_dir_all(fixture).unwrap();
    }

    #[test]
    fn symlink_escape_fails_instead_of_using_service_view() {
        let root = std::env::temp_dir().join(format!("sight-view-{}", Uuid::new_v4()));
        std::fs::create_dir(&root).unwrap();
        std::os::unix::fs::symlink("/etc/passwd", root.join("escape")).unwrap();
        let view = RegisteredFileView::new(open_directory(&root).unwrap(), 1).unwrap();
        let policy = request(
            serde_json::json!({"version":1,"topology_mode":"static_at_apply","targets":[{
            "path":"/escape","kind":"exact_file","protections":{"read":true,"ordinary_write":false,"delete":false},"exclusions":[]}]}),
        );
        assert!(view.resolve(&policy).is_err());
        drop(view);
        std::fs::remove_dir_all(root).unwrap();
    }
}
