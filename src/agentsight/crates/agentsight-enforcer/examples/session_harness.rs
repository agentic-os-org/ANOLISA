//! 合成联调夹具的受信启动器；不属于生产 HTTP/UDS 管理接口。
use agentsight_enforcement_protocol::*;
use agentsight_enforcer::cgroup_file_guard::open_directory;
use agentsight_enforcer::cgroup_object_channel::CgroupObjectChannel;
use agentsight_enforcer::session_control::{SessionController, SessionKernel};
use agentsight_enforcer::session_guard::{
    NativeSessionKernel, SessionInstanceProof, inspect_instance,
};
use serde_json::{Value, json};
use std::io::{self, BufRead, Write};
use std::os::fd::{FromRawFd, OwnedFd};
use std::path::Path;

fn main() -> anyhow::Result<()> {
    let kernel = NativeSessionKernel::load(Vec::new()).map_err(remote)?;
    let mut controller = SessionController::new(kernel);
    println!("{}", json!({"ready": true}));
    io::stdout().flush()?;
    for line in io::stdin().lock().lines() {
        let line = line?;
        if line.len() > MAX_FRAME_BYTES {
            anyhow::bail!("fixture frame too large");
        }
        let value: Value = serde_json::from_str(&line)?;
        let result = command(&mut controller, value);
        let output = match result {
            Ok(data) => json!({"Ok": data}),
            Err(error) => json!({"Err": error.to_string()}),
        };
        println!("{output}");
        io::stdout().flush()?;
    }
    Ok(())
}
fn remote(error: RemoteError) -> anyhow::Error {
    anyhow::anyhow!("{}: {}", error.code, error.message)
}
fn command(
    controller: &mut SessionController<NativeSessionKernel>,
    value: Value,
) -> anyhow::Result<Value> {
    match value["fixture"].as_str() {
        Some("inspect") => {
            let pid = u32::try_from(
                value["pid"]
                    .as_u64()
                    .ok_or_else(|| anyhow::anyhow!("pid required"))?,
            )?;
            let namespace = value["namespace"]
                .as_u64()
                .ok_or_else(|| anyhow::anyhow!("namespace required"))?;
            let level = u32::try_from(
                value["level"]
                    .as_u64()
                    .ok_or_else(|| anyhow::anyhow!("level required"))?,
            )?;
            let (start, local) = inspect_instance(pid, namespace, level).map_err(remote)?;
            Ok(json!({"start": start, "local_pid": local}))
        }
        Some("provide") => {
            let target: CgroupTarget = serde_json::from_value(value["target"].clone())?;
            let path = value["view"]
                .as_str()
                .ok_or_else(|| anyhow::anyhow!("view required"))?;
            controller
                .kernel_mut()
                .provide_target(target, open_directory(Path::new(path))?)
                .map_err(remote)?;
            Ok(Value::Null)
        }
        Some("configure") => {
            let proof: SessionInstanceProof = serde_json::from_value(value["proof"].clone())?;
            controller
                .kernel_mut()
                .configure_instance(proof)
                .map_err(remote)?;
            Ok(Value::Null)
        }
        Some("delegate") => {
            let id = serde_json::from_value(value["registration_id"].clone())?;
            let path = value["socket"]
                .as_str()
                .ok_or_else(|| anyhow::anyhow!("socket required"))?;
            let socket = connect(path)?;
            let channel = CgroupObjectChannel::from_connected(socket, unsafe { libc::geteuid() })?;
            channel.set_timeout(std::time::Duration::from_secs(2))?;
            controller.kernel().delegate(id, &channel).map_err(remote)?;
            Ok(Value::Null)
        }
        Some("confirm") => {
            let id = serde_json::from_value(value["registration_id"].clone())?;
            let map_id = u32::try_from(
                value["map_id"]
                    .as_u64()
                    .ok_or_else(|| anyhow::anyhow!("map ID required"))?,
            )?;
            controller
                .kernel_mut()
                .confirm_delegation(id, map_id)
                .map_err(remote)?;
            Ok(Value::Null)
        }
        Some("audit") => {
            let SessionResponse::Audit(page) = controller
                .dispatch(SessionOperation::GetAudit {
                    after_sequence: 0,
                    limit: 64,
                })
                .map_err(remote)?
            else {
                anyhow::bail!("audit response expected");
            };
            Ok(
                json!({"events": page.events, "errors": page.kernel_errors + page.read_errors, "history_lost": page.history_lost}),
            )
        }
        None => {
            let operation: SessionOperation = serde_json::from_value(value)?;
            Ok(serde_json::to_value(
                controller.dispatch(operation).map_err(remote)?,
            )?)
        }
        _ => anyhow::bail!("unknown fixture command"),
    }
}
fn connect(path: &str) -> anyhow::Result<OwnedFd> {
    let bytes = std::ffi::CString::new(path)?;
    let mut address: libc::sockaddr_un = unsafe { std::mem::zeroed() };
    if bytes.as_bytes_with_nul().len() > address.sun_path.len() {
        anyhow::bail!("fixture socket path too long");
    }
    address.sun_family = libc::AF_UNIX as _;
    for (dst, src) in address.sun_path.iter_mut().zip(bytes.as_bytes_with_nul()) {
        *dst = *src as _;
    }
    // SAFETY: 成功的 socket FD 独占接管，完整 sockaddr_un 在 connect 期间有效。
    let fd = unsafe { libc::socket(libc::AF_UNIX, libc::SOCK_SEQPACKET | libc::SOCK_CLOEXEC, 0) };
    if fd < 0 {
        return Err(io::Error::last_os_error().into());
    }
    let fd = unsafe { OwnedFd::from_raw_fd(fd) };
    if unsafe {
        libc::connect(
            std::os::fd::AsRawFd::as_raw_fd(&fd),
            (&address as *const libc::sockaddr_un).cast(),
            std::mem::size_of_val(&address) as _,
        )
    } != 0
    {
        return Err(io::Error::last_os_error().into());
    }
    Ok(fd)
}
