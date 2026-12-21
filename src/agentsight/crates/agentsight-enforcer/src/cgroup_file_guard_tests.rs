//! 无特权边界测试；真实挂接和隔离场景由独立有界夹具验证。

use super::*;
use agentsight_enforcement_protocol::{CgroupHierarchy, CgroupId, CgroupTarget};

fn target() -> CgroupTarget {
    CgroupTarget {
        registration_id: Uuid::new_v4(),
        kernel_boot_id: current_boot_id().unwrap(),
        pod_uid: Uuid::new_v4(),
        container_id: "synthetic-test-container".into(),
        hierarchy: CgroupHierarchy::V1Memory,
        cgroup_id: CgroupId::new(1).unwrap(),
        include_descendants: true,
        root_level: 1,
        file_view_generation: 1,
    }
}

#[test]
fn rejects_non_cgroup_descriptor() {
    assert!(matches!(
        RegisteredCgroup::verify(target(), File::open("/tmp").unwrap()),
        Err(GuardError::Identity(_))
    ));
}

#[test]
fn rejects_other_kernel_instance() {
    let mut target = target();
    target.kernel_boot_id = Uuid::new_v4();
    assert!(matches!(
        RegisteredCgroup::verify(target, File::open("/tmp").unwrap()),
        Err(GuardError::Identity("kernel boot ID mismatch"))
    ));
}

#[test]
fn refuses_directory_or_empty_exact_policy() {
    let ops = FileProtections {
        read: true,
        ordinary_write: false,
        delete: false,
    };
    assert!(matches!(
        ExactFileProtection::new(File::open("/tmp").unwrap(), ops),
        Err(GuardError::InvalidFile(_))
    ));
    assert!(matches!(
        ExactFileProtection::new(
            File::open("/etc/hosts").unwrap(),
            FileProtections {
                read: false,
                ordinary_write: false,
                delete: false
            }
        ),
        Err(GuardError::InvalidFile(_))
    ));
}

#[test]
fn full_device_identity_and_generation_have_exact_abi() {
    let dev = libc::makedev(259, 20000);
    let bytes = file_key(
        FileObjectIdentity {
            inode: u64::MAX,
            device: file_identity::encode_device(dev).unwrap(),
            allocation_generation: 0,
        },
        7,
        42,
    );
    assert_eq!(bytes.len(), 24);
    assert_eq!(&bytes[..8], &u64::MAX.to_ne_bytes());
    assert_eq!(&bytes[8..12], &((259_u32 << 20) | 20000).to_ne_bytes());
    assert_eq!(&bytes[12..16], &7_u32.to_ne_bytes());
    assert_eq!(&bytes[16..20], &42_u32.to_ne_bytes());
    assert_eq!(&bytes[20..24], &[0; 4]);
}

#[test]
fn refuses_device_truncation() {
    assert!(matches!(
        file_identity::encode_device(libc::makedev(5000, 1)),
        Err(GuardError::InvalidFile(_))
    ));
}
