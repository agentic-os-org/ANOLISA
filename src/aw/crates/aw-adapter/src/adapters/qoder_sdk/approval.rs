//! The pinned SDK-owned entrypoint installs only the foreground Bash tool.
use crate::{adapter::catalog, Result};
use aw_core::admission::AdapterCapabilities;

pub(crate) const ENTRY: &str = "foreground-bash-approval";
pub(crate) const VERSION: &str = "1.0.56";

pub(crate) fn capabilities() -> AdapterCapabilities {
    let mut caps = catalog::QODER_SDK.capabilities(VERSION, ENTRY);
    caps.events = [
        (
            "tool.before".into(),
            vec![
                "observe".into(),
                "block".into(),
                "ask".into(),
                "replace_input".into(),
            ],
        ),
        (
            "permission.request".into(),
            vec!["observe".into(), "block".into(), "ask".into()],
        ),
    ]
    .into();
    caps
}

pub(crate) fn ordinary(caps: &AdapterCapabilities) -> Result<()> {
    if caps.post_permission
        || caps.events.contains_key("permission.request")
        || caps.events.values().flatten().any(|effect| effect == "ask")
    {
        return Err("ordinary Qoder SDK callbacks cannot present single-use approvals".into());
    }
    Ok(())
}

pub(crate) fn validate(caps: &AdapterCapabilities) -> Result<()> {
    let allowed = capabilities();
    if caps.version != VERSION
        || caps.events != allowed.events
        || !caps.post_permission
        || !caps.failure_actions.is_empty()
    {
        return Err("unsupported Qoder SDK Bash approval profile".into());
    }
    Ok(())
}
