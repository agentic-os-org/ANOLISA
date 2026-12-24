use chrono::Duration;
use ws_ckpt_common::SnapshotMeta;

use super::*;

/// Build an index from (ID, age rank, pinned, missing); a higher rank is newer.
fn index(entries: &[(&str, i64, bool, bool)]) -> SnapshotIndex {
    let mut index = SnapshotIndex::new("/ws".into());
    for &(id, rank, pinned, missing) in entries {
        index.snapshots.insert(
            id.into(),
            SnapshotMeta {
                message: None,
                metadata: None,
                pinned,
                created_at: DateTime::UNIX_EPOCH + Duration::seconds(rank),
                missing,
                parent_id: None,
                child_ids: vec![],
            },
        );
    }
    index
}

fn ids<'a>(entries: &[(DateTime<Utc>, &'a str)]) -> Vec<&'a str> {
    entries.iter().map(|&(_, id)| id).collect()
}

#[test]
fn keeps_the_newest_eligible_snapshots() {
    let index = index(&[
        ("gone", 0, false, true),
        ("pinned", 1, true, false),
        ("pinned-gone", 2, true, true),
        ("c", 3, false, false),
        ("a", 4, false, false),
        ("b", 5, false, false),
    ]);
    for (keep, remove, retain) in [
        (0, &["c", "a", "b"][..], &[][..]),
        (1, &["c", "a"], &["b"]),
        (3, &[], &["c", "a", "b"]),
        (u32::MAX, &[], &["c", "a", "b"]),
    ] {
        let plan = plan(&index, Some(keep));
        assert_eq!(ids(&plan.remove), remove, "keep {keep}");
        assert_eq!(ids(&plan.retain), retain, "keep {keep}");
        assert_eq!((plan.keep, plan.pinned, plan.missing), (keep, 2, 1));
    }
}

#[test]
fn removes_nothing_without_eligible_snapshots() {
    for index in [
        index(&[]),
        index(&[("pinned", 0, true, false), ("gone", 1, false, true)]),
    ] {
        let plan = plan(&index, Some(0));
        assert!(plan.remove.is_empty() && plan.retain.is_empty());
    }
}

#[test]
fn keeps_twenty_by_default() {
    let names: Vec<_> = (0..21).map(|rank| format!("s{rank}")).collect();
    let entries: Vec<_> = names
        .iter()
        .zip(0..)
        .map(|(id, rank)| (id.as_str(), rank, false, false))
        .collect();
    let index = index(&entries);
    let plan = plan(&index, None);
    assert_eq!(ids(&plan.remove), ["s0"]);
    assert_eq!((plan.keep, plan.retain.len()), (20, 20));
}

#[test]
fn equal_timestamps_are_ordered_by_id() {
    // Each new map iterates in a different order.
    for _ in 0..64 {
        let index = index(&[
            ("c", 7, false, false),
            ("a", 7, false, false),
            ("d", 7, false, false),
            ("b", 7, false, false),
        ]);
        let plan = plan(&index, Some(2));
        assert_eq!(ids(&plan.remove), ["a", "b"]);
        assert_eq!(ids(&plan.retain), ["c", "d"]);
    }
}
