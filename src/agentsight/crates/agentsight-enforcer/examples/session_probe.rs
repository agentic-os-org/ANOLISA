//! 仅加载候选内核模块；没有目标登记，不拦截宿主业务或修改控制资源。
use agentsight_enforcer::session_control::SessionKernel;
use agentsight_enforcer::session_guard::NativeSessionKernel;

fn main() -> anyhow::Result<()> {
    let kernel = NativeSessionKernel::load(Vec::new())
        .map_err(|error| anyhow::anyhow!("{}: {}", error.code, error.message))?;
    println!("{}", serde_json::to_string(&kernel.capabilities())?);
    Ok(())
}
