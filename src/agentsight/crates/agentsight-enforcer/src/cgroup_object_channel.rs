//! 同内核对象传递：有限 SEQPACKET 报文与 SCM_RIGHTS，不在控制 JSON 中传 FD 数字。
//!
//! 调用者须提供已连接的私有 Socket、可信对端 UID 和读写超时；没有自动授权 UID0。
//! 该模块不注册公网服务，不将对象接收成功当作策略生效。

use std::io;
use std::mem::{size_of, zeroed};
use std::os::fd::{AsFd, AsRawFd, BorrowedFd, FromRawFd, OwnedFd};
use std::ptr;

use agentsight_enforcement_protocol::{
    CgroupObjectManifest, MAX_CGROUP_OBJECT_BYTES, MAX_CGROUP_OBJECT_FDS,
};
use thiserror::Error;

/// 对象通道失败时全部已接收附件自动关闭，不留下可重用的半份对象集合。
#[derive(Debug, Error)]
pub enum ObjectChannelError {
    /// Socket 操作或权限核验失败。
    #[error("cgroup object channel I/O: {0}")]
    Io(#[from] io::Error),
    /// 元数据不是合法的类型化协议。
    #[error("cgroup object channel JSON: {0}")]
    Json(#[from] serde_json::Error),
    /// 对端不属于显式信任的 UID。
    #[error("cgroup object channel peer is not authorized")]
    Unauthorized,
    /// 截断、附件错数或类型不符。
    #[error("invalid cgroup object packet: {0}")]
    InvalidPacket(&'static str),
    /// 内容校验失败。
    #[error("invalid cgroup object manifest: {0}")]
    InvalidManifest(String),
}

/// 全部对象由接收端独占持有，索引只代表本次报文的附件位置。
pub struct ReceivedCgroupObjects {
    /// 可信来源交付的目标/策略描述，仍需执行面做内核对象核验。
    pub manifest: CgroupObjectManifest,
    /// FD 0 为 cgroup 目录，其后按 target 顺序排列；持有到消费或 Drop。
    pub descriptors: Vec<OwnedFd>,
}

/// 已连接的私有对象通道。使用前由部署侧限制 Socket 可见性和来源身份。
pub struct CgroupObjectChannel {
    socket: OwnedFd,
    trusted_uid: u32,
}

impl CgroupObjectChannel {
    /// 拒绝普通 STREAM Socket，不隐式创建路径或放宽文件权限。
    pub fn from_connected(socket: OwnedFd, trusted_uid: u32) -> Result<Self, ObjectChannelError> {
        let kind: libc::c_int = socket_option(socket.as_fd(), libc::SO_TYPE)?;
        if kind != libc::SOCK_SEQPACKET {
            return Err(ObjectChannelError::InvalidPacket(
                "SEQPACKET socket required",
            ));
        }
        let channel = Self {
            socket,
            trusted_uid,
        };
        channel.check_peer()?;
        Ok(channel)
    }

    /// 设置有界Socket读写等待，不改变对端权限或传输类型。
    pub fn set_timeout(&self, timeout: std::time::Duration) -> Result<(), ObjectChannelError> {
        let value = libc::timeval {
            tv_sec: timeout.as_secs().min(i64::MAX as u64) as libc::time_t,
            tv_usec: timeout
                .subsec_micros()
                .max(u32::from(timeout.as_secs() == 0)) as libc::suseconds_t,
        };
        for option in [libc::SO_RCVTIMEO, libc::SO_SNDTIMEO] {
            // SAFETY: 借用Socket有效，timeval固定类型完整且指针在syscall期间有效。
            if unsafe {
                libc::setsockopt(
                    self.socket.as_raw_fd(),
                    libc::SOL_SOCKET,
                    option,
                    (&value as *const libc::timeval).cast(),
                    std::mem::size_of::<libc::timeval>() as libc::socklen_t,
                )
            } != 0
            {
                return Err(io::Error::last_os_error().into());
            }
        }
        Ok(())
    }

    /// 原子发送一份完整元数据及对象引用；发送者保留原 FD 所有权。
    pub fn send(
        &self,
        manifest: &CgroupObjectManifest,
        files: &[BorrowedFd<'_>],
    ) -> Result<(), ObjectChannelError> {
        self.check_peer()?;
        validate_manifest(manifest)?;
        if files.len() != manifest.fd_count() || files.len() > MAX_CGROUP_OBJECT_FDS {
            return Err(ObjectChannelError::InvalidPacket(
                "descriptor count mismatch",
            ));
        }
        let data = serde_json::to_vec(manifest)?;
        self.send_packet(&data, files)
    }

    pub(crate) fn send_packet(
        &self,
        data: &[u8],
        files: &[BorrowedFd<'_>],
    ) -> Result<(), ObjectChannelError> {
        self.check_peer()?;
        if files.len() > MAX_CGROUP_OBJECT_FDS {
            return Err(ObjectChannelError::InvalidPacket("too many descriptors"));
        }
        if data.is_empty() || data.len() > MAX_CGROUP_OBJECT_BYTES {
            return Err(ObjectChannelError::InvalidPacket("metadata exceeds limit"));
        }
        let raw: Vec<libc::c_int> = files.iter().map(AsRawFd::as_raw_fd).collect();
        let rights_size = raw.len() * size_of::<libc::c_int>();
        let mut control = aligned_control(rights_size);
        // SAFETY: 全零 msghdr 合法，所有实际指针随后设置并在 syscall 返回前保持有效。
        let mut message: libc::msghdr = unsafe { zeroed() };
        let mut vector = libc::iovec {
            iov_base: data.as_ptr().cast_mut().cast(),
            iov_len: data.len(),
        };
        message.msg_iov = &mut vector;
        message.msg_iovlen = 1;
        if !raw.is_empty() {
            message.msg_control = control.as_mut_ptr().cast();
            message.msg_controllen = control.len() * size_of::<usize>();
            // SAFETY: 对齐空间覆盖完整SCM_RIGHTS，所有对象FD有效。
            unsafe {
                let header = libc::CMSG_FIRSTHDR(&message);
                (*header).cmsg_level = libc::SOL_SOCKET;
                (*header).cmsg_type = libc::SCM_RIGHTS;
                (*header).cmsg_len = libc::CMSG_LEN(rights_size as u32) as usize;
                ptr::copy_nonoverlapping(raw.as_ptr(), libc::CMSG_DATA(header).cast(), raw.len());
            }
        }
        loop {
            // SAFETY: Socket 借用有效，iovec/辅助缓冲覆盖上述完整报文。
            let sent =
                unsafe { libc::sendmsg(self.socket.as_raw_fd(), &message, libc::MSG_NOSIGNAL) };
            if sent >= 0 {
                if sent as usize != data.len() {
                    return Err(ObjectChannelError::InvalidPacket("partial packet send"));
                }
                return Ok(());
            }
            let error = io::Error::last_os_error();
            if error.kind() != io::ErrorKind::Interrupted {
                return Err(error.into());
            }
        }
    }

    /// CLOEXEC 接收整份对象，拒绝截断和附件类型/数量不符。
    pub fn receive(&self) -> Result<ReceivedCgroupObjects, ObjectChannelError> {
        let (data, descriptors) = self.receive_packet()?;
        let manifest: CgroupObjectManifest = serde_json::from_slice(&data)?;
        validate_manifest(&manifest)?;
        if descriptors.len() != manifest.fd_count() {
            return Err(ObjectChannelError::InvalidPacket(
                "descriptor count mismatch",
            ));
        }
        Ok(ReceivedCgroupObjects {
            manifest,
            descriptors,
        })
    }

    pub(crate) fn receive_packet(&self) -> Result<(Vec<u8>, Vec<OwnedFd>), ObjectChannelError> {
        self.check_peer()?;
        let mut data = vec![0_u8; MAX_CGROUP_OBJECT_BYTES];
        let mut control = aligned_control(MAX_CGROUP_OBJECT_FDS * size_of::<libc::c_int>());
        let mut vector = libc::iovec {
            iov_base: data.as_mut_ptr().cast(),
            iov_len: data.len(),
        };
        // SAFETY: 全零 msghdr 合法，输出缓冲由当前函数独占持有。
        let mut message: libc::msghdr = unsafe { zeroed() };
        message.msg_iov = &mut vector;
        message.msg_iovlen = 1;
        message.msg_control = control.as_mut_ptr().cast();
        message.msg_controllen = control.len() * size_of::<usize>();
        let received = loop {
            // SAFETY: 所有输出指针有效，MSG_CMSG_CLOEXEC 在安装附件时设置 close-on-exec。
            let result = unsafe {
                libc::recvmsg(
                    self.socket.as_raw_fd(),
                    &mut message,
                    libc::MSG_CMSG_CLOEXEC,
                )
            };
            if result >= 0 {
                break result as usize;
            }
            let error = io::Error::last_os_error();
            if error.kind() != io::ErrorKind::Interrupted {
                return Err(error.into());
            }
        };
        // 必须先接管内核已交付的 FD，再检查截断/JSON，以保证任何错误路径自动关闭。
        let descriptors = collect_rights(&message)?;
        if received == 0 {
            return Err(io::Error::from(io::ErrorKind::UnexpectedEof).into());
        }
        if message.msg_flags & (libc::MSG_TRUNC | libc::MSG_CTRUNC) != 0 {
            return Err(ObjectChannelError::InvalidPacket(
                "truncated packet or descriptors",
            ));
        }
        if descriptors.len() > MAX_CGROUP_OBJECT_FDS {
            return Err(ObjectChannelError::InvalidPacket("too many descriptors"));
        }
        data.truncate(received);
        Ok((data, descriptors))
    }

    /// Query this socket synchronously so the holder can also verify its kernel peer.
    pub(crate) fn check_peer(&self) -> Result<(), ObjectChannelError> {
        let credentials: libc::ucred = socket_option(self.socket.as_fd(), libc::SO_PEERCRED)?;
        if credentials.uid != self.trusted_uid {
            return Err(ObjectChannelError::Unauthorized);
        }
        Ok(())
    }
}

fn validate_manifest(manifest: &CgroupObjectManifest) -> Result<(), ObjectChannelError> {
    manifest
        .validate()
        .map_err(|error| ObjectChannelError::InvalidManifest(error.to_string()))
}

fn aligned_control(data_size: usize) -> Vec<usize> {
    // SAFETY: 数量已限制至 65 个 FD，空间计算不会溢出 u32。
    let bytes = unsafe { libc::CMSG_SPACE(data_size as u32) } as usize;
    vec![0; bytes.div_ceil(size_of::<usize>())]
}

fn collect_rights(message: &libc::msghdr) -> Result<Vec<OwnedFd>, ObjectChannelError> {
    let mut files = Vec::new();
    let mut unexpected = false;
    // SAFETY: 内核填充的辅助消息位于对齐缓冲中，CMSG 宏按 msg_controllen 遍历。
    unsafe {
        let mut header = libc::CMSG_FIRSTHDR(message);
        while !header.is_null() {
            if (*header).cmsg_level == libc::SOL_SOCKET && (*header).cmsg_type == libc::SCM_RIGHTS {
                let base = libc::CMSG_LEN(0) as usize;
                if (*header).cmsg_len < base {
                    return Err(ObjectChannelError::InvalidPacket("short rights header"));
                }
                let length = (*header).cmsg_len - base;
                if !length.is_multiple_of(size_of::<libc::c_int>()) {
                    unexpected = true;
                }
                let count = length / size_of::<libc::c_int>();
                for offset in 0..count {
                    let raw = ptr::read(libc::CMSG_DATA(header).cast::<libc::c_int>().add(offset));
                    // SCM_RIGHTS 每个 FD 均由内核新建，此处唯一接管一次。
                    files.push(OwnedFd::from_raw_fd(raw));
                }
            } else {
                unexpected = true;
            }
            header = libc::CMSG_NXTHDR(message, header);
        }
    }
    if unexpected {
        return Err(ObjectChannelError::InvalidPacket(
            "unexpected ancillary data",
        ));
    }
    Ok(files)
}

fn socket_option<T>(socket: BorrowedFd<'_>, name: libc::c_int) -> io::Result<T> {
    let mut value = std::mem::MaybeUninit::<T>::uninit();
    let mut length = size_of::<T>() as libc::socklen_t;
    // SAFETY: 私有调用只使用固定 SO_TYPE/i32 或 SO_PEERCRED/ucred，输出类型完整。
    if unsafe {
        libc::getsockopt(
            socket.as_raw_fd(),
            libc::SOL_SOCKET,
            name,
            value.as_mut_ptr().cast(),
            &mut length,
        )
    } != 0
    {
        return Err(io::Error::last_os_error());
    }
    if length as usize != size_of::<T>() {
        return Err(io::Error::other("socket option size mismatch"));
    }
    // SAFETY: getsockopt 成功且返回长度等于 T，完整初始化。
    Ok(unsafe { value.assume_init() })
}
