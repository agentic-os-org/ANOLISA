//! OAuth local logout presentation.

use std::io::{self, Write};

use serde_json::Value;

use crate::adapter::AdapterInstance;
use crate::runtime::state::InlineState;

use super::prompt::{clear_active_auth_panel, render_current_auth_panel};

pub(crate) fn logout<W: Write>(
    adapter: &AdapterInstance,
    state: &mut InlineState,
    output: &mut W,
) -> io::Result<()> {
    let zh = state.language == crate::config::Language::ZhCn;
    let result = match adapter {
        AdapterInstance::CoshCore(core) => {
            core.registry_query("auth", "oauth_logout", serde_json::json!({}))
        }
        _ => Err(if zh {
            "当前适配器不支持阿里云账号登录"
        } else {
            "This adapter does not support Alibaba Cloud sign-in"
        }
        .to_string()),
    };
    let cleared = result
        .as_ref()
        .is_ok_and(|value| value.get("superseded").and_then(Value::as_bool) != Some(true));
    let message = match result {
        Ok(value) if value.get("superseded").and_then(Value::as_bool) == Some(true) => {
            if zh {
                "登录已变更，未退出新账号。".into()
            } else {
                "The login changed; the new account was not signed out.".into()
            }
        }
        Ok(value) => {
            let removed = value.get("removed_generation").and_then(Value::as_u64);
            let remote = if value.get("remote_revoked").and_then(Value::as_bool) == Some(true) {
                if zh {
                    "远端撤销：成功"
                } else {
                    "Remote revocation: successful"
                }
                .to_string()
            } else if let Some(code) = value.get("remote_error_code").and_then(Value::as_str) {
                if zh {
                    format!("远端撤销：失败（{code}），可在阿里云控制台管理授权")
                } else {
                    format!("Remote revocation: failed ({code}); manage authorization in the Alibaba Cloud console")
                }
            } else {
                if zh {
                    "远端撤销：未执行"
                } else {
                    "Remote revocation: not attempted"
                }
                .to_string()
            };
            match removed {
                Some(generation) if zh => {
                    format!("本机退出：完成（代际 {generation}）；{remote}。")
                }
                Some(generation) => {
                    format!("Local sign-out: completed (generation {generation}); {remote}.")
                }
                None => if zh {
                    "当前没有生效的阿里云登录。"
                } else {
                    "No Alibaba Cloud login is active."
                }
                .to_string(),
            }
        }
        Err(error) => {
            if zh {
                format!("退出失败：{error}")
            } else {
                format!("Sign-out failed: {error}")
            }
        }
    };
    if let Some(auth) = state.auth.state.as_mut().filter(|_| cleared) {
        auth.sysom.refresh_oauth("not_selected");
    }
    if let Some(auth) = state.auth.state.as_mut() {
        auth.error_message = Some(message);
    }
    clear_active_auth_panel(state, output)?;
    render_current_auth_panel(state, output)
}
