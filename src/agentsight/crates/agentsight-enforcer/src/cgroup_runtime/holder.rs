//! Sight持有进程保留唯一执行核心；enforcer工作进程重启不清场、不新建登记。
use super::relay::DeadlineStream;
use super::{CgroupDeployment, CgroupExecution, CgroupRuntime, failure};
use agentsight_enforcement_protocol::{
    Command, PROTOCOL_VERSION, Request, Response, ResponseBody, read_frame, write_frame,
};
use std::fs::{File, OpenOptions};
use std::io::{self, BufReader};
use std::os::fd::AsRawFd;
use std::os::unix::fs::{MetadataExt, OpenOptionsExt};
use std::os::unix::net::UnixStream;
use std::os::unix::process::CommandExt;
use std::path::Path;
use std::process::{Child, Command as ProcessCommand};
use std::sync::atomic::{AtomicBool, Ordering};
use std::time::{Duration, Instant};

/// 工作进程仅使用父进程交付的FD3，普通控制接口不接受该变量作为对象证明。
pub const WORKER_ENV: &str = "AGENTSIGHT_CGROUP_WORKER";
/// 工作进程的唯一授权调用UID，由持有进程从可信部署配置取得。
pub const TRUSTED_UID_ENV: &str = "AGENTSIGHT_CGROUP_TRUSTED_UID";

/// Sight持有者启动或监督失败，不触发空执行器回退。
#[derive(Debug, thiserror::Error)]
pub enum HolderError {
    /// 私有Socket、锁或工作进程操作失败。
    #[error("Sight holder I/O: {0}")]
    Io(#[from] io::Error),
    /// 内核或真实对象核验失败。
    #[error(transparent)]
    Guard(#[from] crate::cgroup_file_guard::GuardError),
    /// 可信部署配置无效。
    #[error("Sight holder configuration: {0}")]
    Configuration(String),
}

/// 载入一次原生执行核心，监督同容器enforcer；不提供整个sidecar重启保证。
///
/// # Errors
/// 私有锁、配置、内核或工作进程启动失败时返回；既有pins不会被清理。
pub fn serve(config: &Path, socket: &Path, stop: &AtomicBool) -> Result<(), HolderError> {
    #[cfg(not(feature = "cgroup-session-guard"))]
    crate::session_control::deployment_enabled()
        .map_err(|error| HolderError::Configuration(error.message))?;
    let _lock = acquire_lock(socket)?;
    let mut deployment = CgroupDeployment::read(config)
        .map_err(|error| HolderError::Configuration(error.to_string()))?;
    let uid = deployment.trusted_uid;
    if !super::CgroupProvider::observed_mode(&deployment.provider) {
        deployment
            .provider
            .enable_reload(config, uid, deployment.pin_directory.clone());
    }
    let mut runtime = match deployment.pin_directory {
        Some(path) => CgroupRuntime::load_pinned(deployment.provider, &path)?,
        None => CgroupRuntime::load(deployment.provider)?,
    };
    runtime.worker_restart_recovery = true;
    #[cfg(feature = "cgroup-session-guard")]
    if let Some(kernel) = crate::session_guard::NativeSessionKernel::from_deployment_env()
        .map_err(|error| HolderError::Configuration(format!("{}: {}", error.code, error.message)))?
    {
        runtime
            .attach_sessions(Box::new(crate::session_control::SessionController::new(
                kernel,
            )))
            .map_err(|error| {
                HolderError::Configuration(format!("{}: {}", error.code, error.message))
            })?;
    }
    log::warn!(
        "Sight cgroup holder active; worker restart preserves runtime; deletion and explicit file_syscalls protection enabled; full mapping admission and sidecar recovery unavailable"
    );
    let executable = std::env::current_exe()?;
    let mut window = Instant::now();
    let mut attempts = 0_u32;
    while !stop.load(Ordering::Acquire) {
        if window.elapsed() >= Duration::from_secs(10) {
            window = Instant::now();
            attempts = 0;
        }
        if attempts >= 5 {
            std::thread::sleep(Duration::from_millis(100));
            continue;
        }
        attempts += 1;
        let (mut stream, mut worker) = match spawn_worker(&executable, socket, uid) {
            Ok(worker) => worker,
            Err(error) => {
                log::warn!("enforcer worker spawn failed: {error}; Sight runtime retained");
                std::thread::sleep(Duration::from_millis(100));
                continue;
            }
        };
        log::info!(
            "Sight holder={} enforcer worker={}",
            std::process::id(),
            worker.id()
        );
        let result = serve_worker(&mut stream, &mut runtime, stop);
        if let Err(error) = result {
            log::warn!("Sight worker channel ended: {error}; runtime retained");
        }
        terminate_worker(&mut worker)?;
        if !stop.load(Ordering::Acquire) {
            std::thread::sleep(Duration::from_millis(100));
        }
    }
    // 持有者退出超出进程级保证，不能将pins当成对象/状态全部持久化。
    log::warn!("Sight holder stopping; whole-holder/sidecar recovery is not guaranteed");
    Ok(())
}

fn acquire_lock(socket: &Path) -> io::Result<File> {
    let parent = socket
        .parent()
        .ok_or_else(|| io::Error::other("private socket directory required"))?;
    let metadata = std::fs::symlink_metadata(parent)?;
    if !metadata.is_dir()
        || metadata.uid() != unsafe { libc::geteuid() }
        || metadata.mode() & 0o022 != 0
    {
        return Err(io::Error::new(
            io::ErrorKind::PermissionDenied,
            "owned non-writable socket parent required",
        ));
    }
    let name = socket
        .file_name()
        .ok_or_else(|| io::Error::other("socket filename required"))?;
    let mut lock_name = name.to_os_string();
    lock_name.push(".holder.lock");
    let file = OpenOptions::new()
        .read(true)
        .write(true)
        .create(true)
        .truncate(false)
        .mode(0o600)
        .custom_flags(libc::O_CLOEXEC | libc::O_NOFOLLOW | libc::O_NONBLOCK)
        .open(parent.join(lock_name))?;
    let metadata = file.metadata()?;
    if !metadata.is_file()
        || metadata.nlink() != 1
        || metadata.uid() != unsafe { libc::geteuid() }
        || metadata.mode() & 0o077 != 0
    {
        return Err(io::Error::new(
            io::ErrorKind::PermissionDenied,
            "private holder lock required",
        ));
    }
    // SAFETY: 独占锁与FD生命周期相同，避免两个持有者初始化不同内核策略。
    if unsafe { libc::flock(file.as_raw_fd(), libc::LOCK_EX | libc::LOCK_NB) } != 0 {
        return Err(io::Error::last_os_error());
    }
    Ok(file)
}

fn spawn_worker(executable: &Path, socket: &Path, uid: u32) -> io::Result<(UnixStream, Child)> {
    let (parent, child) = UnixStream::pair()?;
    let fd = child.as_raw_fd();
    let holder_pid = unsafe { libc::getpid() };
    let mut command = ProcessCommand::new(executable);
    command
        .env(WORKER_ENV, "1")
        .env(TRUSTED_UID_ENV, uid.to_string())
        .env("AGENTSIGHT_ENFORCER_SOCKET", socket)
        .env_remove("AGENTSIGHT_CGROUP_CONFIG")
        .env_remove("AGENTSIGHT_SESSION_ENABLED")
        .env_remove("AGENTSIGHT_SESSION_CONFIG")
        .env_remove("AGENTSIGHT_SESSION_BOOTSTRAP_FD");
    // SAFETY: exec前只调用固定参数syscall，不分配内存或访问父进程锁。
    unsafe {
        command.pre_exec(move || {
            // 不把失去持有者的工作进程留作仍在提供保护的孤儿入口。
            if libc::prctl(libc::PR_SET_PDEATHSIG, libc::SIGKILL) < 0 {
                return Err(io::Error::last_os_error());
            }
            if libc::getppid() != holder_pid {
                return Err(io::Error::from(io::ErrorKind::ConnectionAborted));
            }
            if fd != 3 && libc::dup2(fd, 3) < 0 {
                return Err(io::Error::last_os_error());
            }
            if libc::fcntl(3, libc::F_SETFD, 0) < 0 {
                return Err(io::Error::last_os_error());
            }
            Ok(())
        });
    }
    let worker = command.spawn()?;
    drop(child);
    Ok((parent, worker))
}

fn serve_worker(
    stream: &mut UnixStream,
    runtime: &mut impl CgroupExecution,
    stop: &AtomicBool,
) -> io::Result<()> {
    while !stop.load(Ordering::Acquire) {
        runtime.tick();
        let mut poll = libc::pollfd {
            fd: stream.as_raw_fd(),
            events: libc::POLLIN,
            revents: 0,
        };
        // SAFETY: 单个初始化的pollfd，有界等待，不阻塞停止检查。
        let ready = unsafe { libc::poll(&mut poll, 1, 100) };
        if ready < 0 {
            let error = io::Error::last_os_error();
            if error.kind() == io::ErrorKind::Interrupted {
                continue;
            }
            return Err(error);
        }
        if ready == 0 {
            continue;
        }
        let mut io = DeadlineStream {
            stream,
            deadline: Instant::now() + Duration::from_secs(5),
        };
        // 一旦读取超时/截断就关闭该工作进程通道，避免剩余字节成为新请求。
        let request: Request =
            match read_frame(&mut BufReader::new(&mut io)).map_err(io::Error::other)? {
                Some(request) => request,
                None => return Ok(()),
            };
        let result = match request.command {
            Command::Cgroup(request) => runtime.execute(request).map(ResponseBody::Cgroup),
            _ => Err(failure(
                "unsupported_command",
                "holder channel accepts cgroup requests only",
            )),
        };
        write_frame(
            &mut io,
            &Response {
                protocol_version: PROTOCOL_VERSION,
                request_id: request.request_id,
                result,
            },
        )
        .map_err(io::Error::other)?;
    }
    Ok(())
}

fn terminate_worker(worker: &mut Child) -> io::Result<()> {
    if worker.try_wait()?.is_none() {
        match worker.kill() {
            Ok(()) => {}
            Err(error) if error.kind() == io::ErrorKind::InvalidInput => {}
            Err(error) => return Err(error),
        }
    }
    worker.wait()?;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    struct NoMutation(usize);
    impl CgroupExecution for NoMutation {
        fn execute(
            &mut self,
            _: agentsight_enforcement_protocol::CgroupRequest,
        ) -> Result<
            agentsight_enforcement_protocol::CgroupResponse,
            agentsight_enforcement_protocol::RemoteError,
        > {
            self.0 += 1;
            Err(failure("unsupported_environment", "fixture"))
        }
    }
    #[test]
    fn truncated_internal_request_never_reaches_execution() {
        use std::io::Write;
        let (mut client, mut server) = UnixStream::pair().unwrap();
        client.write_all(b"{\"protocol_version\":5").unwrap();
        client.shutdown(std::net::Shutdown::Write).unwrap();
        let mut runtime = NoMutation(0);
        assert!(serve_worker(&mut server, &mut runtime, &AtomicBool::new(false)).is_err());
        assert_eq!(runtime.0, 0);
    }
    #[test]
    fn pid_request_on_private_holder_channel_is_not_executed() {
        let (mut client, mut server) = UnixStream::pair().unwrap();
        let worker = std::thread::spawn(move || {
            write_frame(&mut client, &Request::new(Command::Health)).unwrap();
            let reply: Response = read_frame(&mut BufReader::new(&client)).unwrap().unwrap();
            assert_eq!(reply.result.unwrap_err().code, "unsupported_command");
        });
        let mut runtime = NoMutation(0);
        serve_worker(&mut server, &mut runtime, &AtomicBool::new(false)).unwrap();
        assert_eq!(runtime.0, 0);
        worker.join().unwrap();
    }
    #[test]
    fn holder_lock_is_exclusive_and_reusable_after_exit() {
        let root = std::env::temp_dir().join(format!("sight-holder-{}", uuid::Uuid::new_v4()));
        std::fs::create_dir(&root).unwrap();
        let socket = root.join("control.sock");
        let first = acquire_lock(&socket).unwrap();
        assert!(acquire_lock(&socket).is_err());
        drop(first);
        assert!(acquire_lock(&socket).is_ok());
        std::fs::remove_dir_all(root).unwrap();
    }
}
