//! 真实本地SEQPACKET附件传输回归，不需要BPF或root。

use std::fs::File;
use std::os::fd::{AsFd, AsRawFd, FromRawFd, OwnedFd};
use std::os::unix::fs::MetadataExt;

use agentsight_enforcement_protocol::{
    CGROUP_OBJECT_VERSION, CgroupHierarchy, CgroupId, CgroupObjectManifest, CgroupTarget,
};
use agentsight_enforcer::cgroup_object_channel::CgroupObjectChannel;
use uuid::Uuid;

fn pair(kind: i32) -> (OwnedFd, OwnedFd) {
    let mut fds = [-1; 2];
    // SAFETY: 两个FD输出位置有效，成功后分别唯一接管。
    assert_eq!(
        unsafe {
            libc::socketpair(
                libc::AF_UNIX,
                kind | libc::SOCK_CLOEXEC,
                0,
                fds.as_mut_ptr(),
            )
        },
        0
    );
    unsafe { (OwnedFd::from_raw_fd(fds[0]), OwnedFd::from_raw_fd(fds[1])) }
}
fn manifest() -> CgroupObjectManifest {
    CgroupObjectManifest {
        version: CGROUP_OBJECT_VERSION,
        target: CgroupTarget {
            registration_id: Uuid::new_v4(),
            kernel_boot_id: Uuid::new_v4(),
            pod_uid: Uuid::new_v4(),
            container_id: "fixture".into(),
            hierarchy: CgroupHierarchy::V1Memory,
            cgroup_id: CgroupId::new(123).unwrap(),
            include_descendants: true,
            root_level: 1,
            file_view_generation: 1,
        },
        policy: None,
    }
}

#[test]
fn seqpacket_preserves_real_object_and_cloexec() {
    let (a, b) = pair(libc::SOCK_SEQPACKET);
    let uid = unsafe { libc::geteuid() };
    let a = CgroupObjectChannel::from_connected(a, uid).unwrap();
    let b = CgroupObjectChannel::from_connected(b, uid).unwrap();
    let file = File::open("/tmp").unwrap();
    let expected = manifest();
    a.send(&expected, &[file.as_fd()]).unwrap();
    let received = b.receive().unwrap();
    assert_eq!(received.manifest, expected);
    let actual = File::from(received.descriptors.into_iter().next().unwrap());
    assert_eq!(
        actual.metadata().unwrap().ino(),
        file.metadata().unwrap().ino()
    );
    assert_ne!(
        unsafe { libc::fcntl(actual.as_raw_fd(), libc::F_GETFD) } & libc::FD_CLOEXEC,
        0
    );
}

#[test]
fn stream_is_rejected_and_untrusted_uid_is_not_implicitly_root_authorized() {
    let (a, _) = pair(libc::SOCK_STREAM);
    assert!(CgroupObjectChannel::from_connected(a, unsafe { libc::geteuid() }).is_err());
    let (a, _) = pair(libc::SOCK_SEQPACKET);
    assert!(
        CgroupObjectChannel::from_connected(a, unsafe { libc::geteuid() }.wrapping_add(1)).is_err()
    );
}

#[test]
fn rejects_wrong_descriptor_count_before_send() {
    let (a, _) = pair(libc::SOCK_SEQPACKET);
    let a = CgroupObjectChannel::from_connected(a, unsafe { libc::geteuid() }).unwrap();
    assert!(a.send(&manifest(), &[]).is_err());
}

#[test]
fn truncated_or_untyped_packet_cannot_become_a_manifest() {
    let (a, b) = pair(libc::SOCK_SEQPACKET);
    let b = CgroupObjectChannel::from_connected(b, unsafe { libc::geteuid() }).unwrap();
    let bytes = b"{\"untrusted\":true}";
    assert_eq!(
        unsafe {
            libc::send(
                a.as_raw_fd(),
                bytes.as_ptr().cast(),
                bytes.len(),
                libc::MSG_NOSIGNAL,
            )
        },
        bytes.len() as isize
    );
    assert!(b.receive().is_err());
}
