//! 本机有界验证驱动，只接受 stdin；合成身份不能用于 ACS 正式登记。

use std::collections::HashMap;
use std::fs::{File, OpenOptions};
use std::io::{self, BufRead, Write};
use std::os::unix::fs::{MetadataExt, OpenOptionsExt};
use std::path::Path;

use agentsight_enforcement_protocol::{CgroupHierarchy, CgroupId, CgroupTarget, FileProtections};
use agentsight_enforcer::cgroup_file_guard::{
    CgroupFileGuard, ExactFileProtection, RegisteredCgroup, RegisteredFileView, current_boot_id,
};
use serde_json::{Value, json};
use uuid::Uuid;

fn path_fd(path: &Path) -> io::Result<File> {
    OpenOptions::new()
        .read(true)
        .custom_flags(libc::O_PATH | libc::O_NOFOLLOW | libc::O_CLOEXEC)
        .open(path)
}

fn main() -> anyhow::Result<()> {
    let mut guard = match std::env::var_os("SIGHT_FIXTURE_REOPEN_PINS") {
        Some(path) => CgroupFileGuard::open_existing(Path::new(&path))?,
        None => CgroupFileGuard::load()?,
    };
    let mut ids = HashMap::new();
    println!(
        "{}",
        json!({"phase":"ready", "kind":"component_fixture", "pid":std::process::id()})
    );
    for line in io::stdin().lock().lines() {
        let line = line?;
        let result = (|| -> anyhow::Result<Value> {
            let request: Value = serde_json::from_str(&line)?;
            match request["action"].as_str().unwrap_or("") {
                "register" => {
                    let path = Path::new(
                        request["path"]
                            .as_str()
                            .ok_or_else(|| anyhow::anyhow!("missing path"))?,
                    );
                    let directory = path_fd(path)?;
                    let level = request["level"]
                        .as_u64()
                        .ok_or_else(|| anyhow::anyhow!("missing level"))?;
                    let target = CgroupTarget {
                        registration_id: Uuid::new_v4(),
                        kernel_boot_id: current_boot_id()?,
                        pod_uid: Uuid::new_v4(),
                        container_id: "synthetic-fixture-only".into(),
                        hierarchy: if request["hierarchy"] == "v2_unified" {
                            CgroupHierarchy::V2Unified
                        } else {
                            CgroupHierarchy::V1Memory
                        },
                        cgroup_id: CgroupId::new(directory.metadata()?.ino())?,
                        include_descendants: true,
                        root_level: u32::try_from(level)?,
                        file_view_generation: 1,
                    };
                    let registered = if request["kernel"] == true {
                        RegisteredCgroup::verify_with_kernel(target, directory)?
                    } else {
                        RegisteredCgroup::verify(target, directory)?
                    };
                    let target = registered.target().clone();
                    let id = guard.register(registered)?;
                    let name = request["name"]
                        .as_str()
                        .ok_or_else(|| anyhow::anyhow!("missing name"))?;
                    ids.insert(name.to_string(), id);
                    Ok(
                        json!({"ok":true,"registered":id.to_string(),"committed":false,"target":target}),
                    )
                }
                "apply" | "apply_structured" | "detach" => {
                    let name = request["name"]
                        .as_str()
                        .ok_or_else(|| anyhow::anyhow!("missing name"))?;
                    let id = *ids
                        .get(name)
                        .ok_or_else(|| anyhow::anyhow!("unknown registration"))?;
                    let expected = u32::try_from(
                        request["expected"]
                            .as_u64()
                            .ok_or_else(|| anyhow::anyhow!("missing generation"))?,
                    )?;
                    if request["action"] == "detach" {
                        guard.detach(id, expected)?;
                        return Ok(json!({"ok":true,"detached":true}));
                    }
                    if request["action"] == "apply_structured" {
                        let root = path_fd(Path::new(
                            request["view"]
                                .as_str()
                                .ok_or_else(|| anyhow::anyhow!("missing view"))?,
                        ))?;
                        let view = RegisteredFileView::new(root, 1)?;
                        let policy = agentsight_enforcement_protocol::CgroupPolicyRequest {
                            registration_id: id,
                            binding_id: Uuid::new_v4(),
                            file_view_generation: None,
                            policy_id: "tree".into(),
                            policy_revision: "fixture".into(),
                            expected_generation: expected,
                            policy_mode: agentsight_enforcement_protocol::PolicyMode::Enforce,
                            coverage_mode: Default::default(),
                            file_protection_policy: serde_json::from_value(
                                request["policy"].clone(),
                            )?,
                        };
                        let commit = guard.apply_resolved(id, expected, view.resolve(&policy)?)?;
                        return Ok(
                            json!({"ok":true,"generation":commit.generation,"transaction_id":commit.transaction_id}),
                        );
                    }
                    let mut files = Vec::new();
                    for item in request["files"]
                        .as_array()
                        .ok_or_else(|| anyhow::anyhow!("missing files"))?
                    {
                        let fd = path_fd(Path::new(
                            item["path"]
                                .as_str()
                                .ok_or_else(|| anyhow::anyhow!("missing file path"))?,
                        ))?;
                        let operations =
                            serde_json::from_value::<FileProtections>(item["protections"].clone())?;
                        files.push(ExactFileProtection::new(fd, operations)?);
                    }
                    let commit = guard.apply(id, expected, files)?;
                    Ok(
                        json!({"ok":true,"generation":commit.generation,"transaction_id":commit.transaction_id}),
                    )
                }
                "pin" => {
                    guard.pin_kernel(Path::new(
                        request["path"]
                            .as_str()
                            .ok_or_else(|| anyhow::anyhow!("missing pin path"))?,
                    ))?;
                    Ok(json!({"ok":true,"pinned":guard.kernel_pinned()}))
                }
                "kernel_state" => {
                    let values: Vec<_> = guard
                        .kernel_states()?
                        .iter()
                        .map(|state| {
                            json!({
                        "cgroup_id":state.cgroup_id.to_string(),"level":state.root_level,
                        "generation":state.generation,"transaction_id":state.transaction_id})
                        })
                        .collect();
                    Ok(json!({"ok":true,"values":values}))
                }
                "restore" => {
                    let target: CgroupTarget = serde_json::from_value(request["target"].clone())?;
                    let directory = path_fd(Path::new(
                        request["path"]
                            .as_str()
                            .ok_or_else(|| anyhow::anyhow!("missing cgroup path"))?,
                    ))?;
                    let mut objects = Vec::new();
                    for value in request["files"]
                        .as_array()
                        .ok_or_else(|| anyhow::anyhow!("missing objects"))?
                    {
                        objects.push(path_fd(Path::new(
                            value
                                .as_str()
                                .ok_or_else(|| anyhow::anyhow!("invalid file path"))?,
                        ))?);
                    }
                    let id = target.registration_id;
                    guard.restore_active(
                        RegisteredCgroup::verify_with_kernel(target, directory)?,
                        u32::try_from(
                            request["generation"]
                                .as_u64()
                                .ok_or_else(|| anyhow::anyhow!("missing generation"))?,
                        )?,
                        serde_json::from_value(request["transaction_id"].clone())?,
                        objects,
                    )?;
                    ids.insert(
                        request["name"]
                            .as_str()
                            .ok_or_else(|| anyhow::anyhow!("missing name"))?
                            .into(),
                        id,
                    );
                    Ok(json!({"ok":true,"restored":id}))
                }
                "identities" => {
                    let file = path_fd(Path::new(
                        request["path"]
                            .as_str()
                            .ok_or_else(|| anyhow::anyhow!("missing path"))?,
                    ))?;
                    let identities =
                        agentsight_enforcer::cgroup_file_guard::inspect_file_objects(&[&file])?;
                    Ok(
                        json!({"ok":true,"inode":identities[0].inode,"device":identities[0].device,
                        "object_generation":identities[0].allocation_generation}),
                    )
                }
                "status" => Ok(
                    json!({"ok":true,"committed":guard.committed().len(),"identity_errors":guard.identity_errors()?}),
                ),
                "exit" => Ok(json!({"ok":true,"exit":true})),
                _ => Err(anyhow::anyhow!("unknown fixture action")),
            }
        })();
        let value = match result {
            Ok(value) => value,
            Err(error) => json!({"ok":false,"error":error.to_string()}),
        };
        println!("{value}");
        io::stdout().flush()?;
        if value["exit"] == true {
            break;
        }
    }
    Ok(())
}
