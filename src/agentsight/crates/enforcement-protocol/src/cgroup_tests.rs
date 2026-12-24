//! cgroup 身份线协议边界：精度、层级范围和旧身份拒绝。

use super::*;

fn valid_target() -> CgroupTarget {
    CgroupTarget {
        registration_id: Uuid::new_v4(),
        kernel_boot_id: Uuid::new_v4(),
        pod_uid: Uuid::new_v4(),
        container_id: "containerd://fixture-container-instance".into(),
        hierarchy: CgroupHierarchy::V1Memory,
        cgroup_id: CgroupId::new(u64::MAX).unwrap(),
        include_descendants: true,
        root_level: 32,
        file_view_generation: 1,
    }
}

#[test]
fn preserves_full_id_without_json_number_precision_loss() {
    for number in [1, (1_u64 << 53) + 1, u64::MAX] {
        let id = CgroupId::new(number).unwrap();
        let encoded = serde_json::to_string(&id).unwrap();
        assert_eq!(encoded, format!("\"{number}\""));
        assert_eq!(serde_json::from_str::<CgroupId>(&encoded).unwrap(), id);
        assert_eq!(id.get(), number);
    }
}

#[test]
fn rejects_noncanonical_or_ambiguous_ids() {
    for invalid in [
        "0",
        "1",
        "9007199254740993",
        "null",
        "true",
        "{}",
        "[]",
        "\"\"",
        "\"0\"",
        "\"01\"",
        "\"+1\"",
        "\"-1\"",
        "\" 1\"",
        "\"1 \"",
        "\"1.0\"",
        "\"1e3\"",
        "\"18446744073709551616\"",
        "\"１\"",
    ] {
        assert!(
            serde_json::from_str::<CgroupId>(invalid).is_err(),
            "{invalid}"
        );
    }
    assert_eq!(CgroupId::new(0), Err(CgroupValidationError::InvalidId));
}

#[test]
fn validates_and_round_trips_registered_identity() {
    let target = valid_target();
    target.validate().unwrap();
    let json = serde_json::to_value(&target).unwrap();
    assert_eq!(json["hierarchy"], "v1_memory");
    assert_eq!(json["cgroup_id"], u64::MAX.to_string());
    assert_eq!(
        serde_json::from_value::<CgroupTarget>(json).unwrap(),
        target
    );
}

#[test]
fn refuses_unknown_hierarchy_and_fields() {
    let mut json = serde_json::to_value(valid_target()).unwrap();
    json["hierarchy"] = "v2".into();
    assert!(serde_json::from_value::<CgroupTarget>(json).is_err());
    let mut json = serde_json::to_value(valid_target()).unwrap();
    json["root_pid"] = 0.into();
    assert!(serde_json::from_value::<CgroupTarget>(json).is_err());
}

#[test]
fn refuses_incomplete_instance_identity() {
    let original = valid_target();
    let mut invalid = original.clone();
    invalid.registration_id = Uuid::nil();
    assert_eq!(
        invalid.validate(),
        Err(CgroupValidationError::MissingIdentity)
    );
    let mut invalid = original.clone();
    invalid.kernel_boot_id = Uuid::nil();
    assert_eq!(
        invalid.validate(),
        Err(CgroupValidationError::MissingIdentity)
    );
    let mut invalid = original;
    invalid.pod_uid = Uuid::nil();
    assert_eq!(
        invalid.validate(),
        Err(CgroupValidationError::MissingIdentity)
    );
}

#[test]
fn bounds_container_identity_and_checks_subtree_contract() {
    for id in [
        "".into(),
        "  ".into(),
        "container\nspoof".into(),
        "x".repeat(257),
    ] {
        let mut target = valid_target();
        target.container_id = id;
        assert_eq!(
            target.validate(),
            Err(CgroupValidationError::InvalidContainer)
        );
    }
    let mut target = valid_target();
    target.include_descendants = false;
    assert_eq!(
        target.validate(),
        Err(CgroupValidationError::SubtreeRequired)
    );
    target.include_descendants = true;
    target.file_view_generation = 0;
    assert_eq!(
        target.validate(),
        Err(CgroupValidationError::MissingFileView)
    );
}

#[test]
fn enforces_registered_depth_limits() {
    let mut target = valid_target();
    for depth in [0, 4096, u32::MAX] {
        target.root_level = depth;
        assert_eq!(
            target.validate(),
            Err(CgroupValidationError::UnsupportedDepth(depth))
        );
    }
    for depth in [1, 4095] {
        target.root_level = depth;
        target.validate().unwrap();
    }
}
