//! enforcer工作进程仅代理请求；持有者丢失时失败，不另起空执行器。
use super::{CgroupExecution, failure};
use agentsight_enforcement_protocol::{
    CgroupRequest, CgroupResponse, Command, RemoteError, Request, Response, ResponseBody,
    read_frame, write_frame,
};
use std::io::{self, BufReader, Read, Write};
use std::os::fd::{AsRawFd, FromRawFd};
use std::os::unix::net::UnixStream;
use std::time::{Duration, Instant};

/// 由Sight持有进程建立的socketpair，不暴露额外路径或TCP端口。
pub struct CgroupRelay {
    stream: Option<UnixStream>,
}

impl CgroupRelay {
    /// 只接受父进程socketpair；FD3唯一接管并设CLOEXEC，不把普通JSON数字当FD交付。
    ///
    /// # Errors
    /// 缺少FD、Socket类型不符、来源不是同UID父进程时拒绝启动。
    pub fn from_parent() -> io::Result<Self> {
        // 先复制为唯一拥有的FD；伪造worker变量时FD3可能已被其他初始化代码使用。
        let copied = unsafe { libc::fcntl(3, libc::F_DUPFD_CLOEXEC, 4) };
        if copied < 0 {
            return Err(io::Error::last_os_error());
        }
        // SAFETY: fcntl成功创建的新FD由UnixStream唯一接管，不重复持有原FD3。
        let stream = unsafe { UnixStream::from_raw_fd(copied) };
        let mut credentials = std::mem::MaybeUninit::<libc::ucred>::uninit();
        let mut size = std::mem::size_of::<libc::ucred>() as libc::socklen_t;
        // SAFETY: 借用FD和完整输出结构有效，返回长度核对后才读取。
        if unsafe {
            libc::getsockopt(
                stream.as_raw_fd(),
                libc::SOL_SOCKET,
                libc::SO_PEERCRED,
                credentials.as_mut_ptr().cast(),
                &mut size,
            )
        } != 0
        {
            return Err(io::Error::last_os_error());
        }
        if size as usize != std::mem::size_of::<libc::ucred>() {
            return Err(io::Error::other("holder peer ABI mismatch"));
        }
        let credentials = unsafe { credentials.assume_init() };
        if credentials.pid != unsafe { libc::getppid() }
            || credentials.uid != unsafe { libc::geteuid() }
        {
            return Err(io::Error::new(
                io::ErrorKind::PermissionDenied,
                "holder must be the same-UID parent",
            ));
        }
        if unsafe { libc::fcntl(stream.as_raw_fd(), libc::F_SETFD, libc::FD_CLOEXEC) } != 0 {
            return Err(io::Error::last_os_error());
        }
        let mut kind = 0_i32;
        let mut length = std::mem::size_of_val(&kind) as libc::socklen_t;
        // SAFETY: 只核验固定Socket类型，完整i32输出空间有效。
        if unsafe {
            libc::getsockopt(
                stream.as_raw_fd(),
                libc::SOL_SOCKET,
                libc::SO_TYPE,
                (&mut kind as *mut i32).cast(),
                &mut length,
            )
        } != 0
        {
            return Err(io::Error::last_os_error());
        }
        if kind != libc::SOCK_STREAM || length as usize != std::mem::size_of_val(&kind) {
            return Err(io::Error::other("holder relay requires STREAM socketpair"));
        }
        stream.peer_addr()?;
        // 已证明原FD3是父进程交接的连接，关闭原引用使错误销毁通道时能通知持有者。
        if unsafe { libc::close(3) } != 0 {
            return Err(io::Error::last_os_error());
        }
        Ok(Self {
            stream: Some(stream),
        })
    }
}

impl CgroupExecution for CgroupRelay {
    fn execute(&mut self, request: CgroupRequest) -> Result<CgroupResponse, RemoteError> {
        request
            .validate()
            .map_err(|error| failure("invalid_request", error.to_string()))?;
        let stream = self.stream.as_mut().ok_or_else(|| {
            failure(
                "commit_indeterminate",
                "Sight holder channel unavailable; query after worker reconnects",
            )
        })?;
        let result = relay(stream, request);
        match result {
            Ok(value) => value,
            Err(error) => {
                // 超时后可能残留迟到回应；业务拒绝不销毁仍可信的连接。
                self.stream = None;
                Err(error)
            }
        }
    }
}

fn relay(
    stream: &mut UnixStream,
    request: CgroupRequest,
) -> Result<Result<CgroupResponse, RemoteError>, RemoteError> {
    let request = Request::new(Command::Cgroup(request));
    let mut io = DeadlineStream {
        stream,
        deadline: Instant::now() + Duration::from_secs(5),
    };
    write_frame(&mut io, &request).map_err(transport)?;
    let reply: Response = read_frame(&mut BufReader::new(&mut io))
        .map_err(transport)?
        .ok_or_else(|| {
            failure(
                "commit_indeterminate",
                "Sight holder disconnected; reconcile before retry",
            )
        })?;
    if reply.request_id != request.request_id {
        return Err(failure(
            "commit_indeterminate",
            "Sight holder response correlation mismatch",
        ));
    }
    match reply.result {
        Ok(ResponseBody::Cgroup(value)) => Ok(Ok(value)),
        Err(error) => Ok(Err(error)),
        _ => Err(failure(
            "commit_indeterminate",
            "unexpected Sight holder response type",
        )),
    }
}
fn transport(error: impl std::fmt::Display) -> RemoteError {
    failure(
        "commit_indeterminate",
        format!("Sight holder transport failed: {error}; reconcile before retry"),
    )
}

pub(super) struct DeadlineStream<'a> {
    pub stream: &'a mut UnixStream,
    pub deadline: Instant,
}
impl DeadlineStream<'_> {
    fn remaining(&self) -> io::Result<Duration> {
        self.deadline
            .checked_duration_since(Instant::now())
            .filter(|value| !value.is_zero())
            .ok_or_else(|| io::Error::from(io::ErrorKind::TimedOut))
    }
}
impl Read for DeadlineStream<'_> {
    fn read(&mut self, buffer: &mut [u8]) -> io::Result<usize> {
        self.stream.set_read_timeout(Some(self.remaining()?))?;
        self.stream.read(buffer)
    }
}
impl Write for DeadlineStream<'_> {
    fn write(&mut self, buffer: &[u8]) -> io::Result<usize> {
        self.stream.set_write_timeout(Some(self.remaining()?))?;
        self.stream.write(buffer)
    }
    fn flush(&mut self) -> io::Result<()> {
        self.stream.flush()
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use agentsight_enforcement_protocol::{CgroupCapabilities, CgroupOperation, PROTOCOL_VERSION};
    #[test]
    fn correlates_and_preserves_typed_holder_response() {
        let (mut client, mut server) = UnixStream::pair().unwrap();
        let worker = std::thread::spawn(move || {
            let request: Request = read_frame(&mut BufReader::new(&server)).unwrap().unwrap();
            write_frame(
                &mut server,
                &Response {
                    protocol_version: PROTOCOL_VERSION,
                    request_id: request.request_id,
                    result: Ok(ResponseBody::Cgroup(CgroupResponse::Capabilities(
                        CgroupCapabilities::default(),
                    ))),
                },
            )
            .unwrap();
        });
        assert!(matches!(
            relay(
                &mut client,
                CgroupRequest::new(CgroupOperation::GetCapabilities)
            ),
            Ok(Ok(CgroupResponse::Capabilities(_)))
        ));
        worker.join().unwrap();
    }
    #[test]
    fn business_error_does_not_break_following_request() {
        let (client, mut server) = UnixStream::pair().unwrap();
        let worker = std::thread::spawn(move || {
            for index in 0..2 {
                let request: Request = read_frame(&mut BufReader::new(&server)).unwrap().unwrap();
                let result = if index == 0 {
                    Err(failure("unsupported_environment", "preflight unavailable"))
                } else {
                    Ok(ResponseBody::Cgroup(CgroupResponse::Capabilities(
                        CgroupCapabilities::default(),
                    )))
                };
                write_frame(
                    &mut server,
                    &Response {
                        protocol_version: 5,
                        request_id: request.request_id,
                        result,
                    },
                )
                .unwrap();
            }
        });
        let mut proxy = CgroupRelay {
            stream: Some(client),
        };
        let request = CgroupRequest::new(CgroupOperation::GetCapabilities);
        assert_eq!(
            proxy.execute(request.clone()).unwrap_err().code,
            "unsupported_environment"
        );
        assert!(proxy.stream.is_some());
        assert!(matches!(
            proxy.execute(request),
            Ok(CgroupResponse::Capabilities(_))
        ));
        worker.join().unwrap();
    }
    #[test]
    fn partial_read_cannot_reset_total_deadline() {
        let (mut client, mut server) = UnixStream::pair().unwrap();
        let worker = std::thread::spawn(move || {
            for _ in 0..20 {
                if server.write_all(b"{").is_err() {
                    break;
                }
                std::thread::sleep(Duration::from_millis(10));
            }
        });
        let start = Instant::now();
        let mut io = DeadlineStream {
            stream: &mut client,
            deadline: start + Duration::from_millis(50),
        };
        let result: Result<Option<Response>, _> = read_frame(&mut BufReader::new(&mut io));
        assert!(result.is_err());
        assert!(start.elapsed() < Duration::from_millis(150));
        drop(client);
        worker.join().unwrap();
    }
    #[test]
    fn disconnected_holder_never_returns_success() {
        let (client, server) = UnixStream::pair().unwrap();
        drop(server);
        let mut proxy = CgroupRelay {
            stream: Some(client),
        };
        assert_eq!(
            proxy
                .execute(CgroupRequest::new(CgroupOperation::GetCapabilities))
                .unwrap_err()
                .code,
            "commit_indeterminate"
        );
        assert!(proxy.stream.is_none());
    }
    #[test]
    fn stale_response_and_disconnect_invalidate_channel() {
        let (client, mut server) = UnixStream::pair().unwrap();
        let worker = std::thread::spawn(move || {
            let _: Request = read_frame(&mut BufReader::new(&server)).unwrap().unwrap();
            write_frame(
                &mut server,
                &Response {
                    protocol_version: 5,
                    request_id: uuid::Uuid::new_v4(),
                    result: Ok(ResponseBody::Cgroup(CgroupResponse::Capabilities(
                        CgroupCapabilities::default(),
                    ))),
                },
            )
            .unwrap();
        });
        let mut proxy = CgroupRelay {
            stream: Some(client),
        };
        let request = CgroupRequest::new(CgroupOperation::GetCapabilities);
        assert_eq!(
            proxy.execute(request.clone()).unwrap_err().code,
            "commit_indeterminate"
        );
        assert!(proxy.stream.is_none());
        assert_eq!(
            proxy.execute(request).unwrap_err().code,
            "commit_indeterminate"
        );
        worker.join().unwrap();
    }
}
