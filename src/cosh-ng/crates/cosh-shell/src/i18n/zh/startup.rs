use super::MessageId;

pub(super) fn message(id: MessageId) -> Option<&'static str> {
    Some(match id {
        MessageId::StartupTitle => "Cosh AI Shell",
        MessageId::StartupAdapterLine => {
            "Shell: {shell} · 审批: {approval}"
        }
        MessageId::StartupCwdLine => "cwd: {cwd}",
        MessageId::StartupCommandsLine => "可执行命令，也可直接提问。",
        MessageId::StartupAiDisabledLine => "AI 已关闭，仍可执行 Shell 命令。",
        MessageId::StartupHelpLabel => "帮助：",
        MessageId::StartupAskOnlyLine => "仅本次 --ask 使用 AI；后续输入仍保持 AI 关闭。",
        MessageId::StartupHooksRustProjectFinding => {
            "检测到 `Cargo.toml` Rust 项目；`/skill` 可查看面向项目的 Agent 能力。"
        }
        MessageId::StartupAuthHintLine => {
            "可先提问，按提示接入 AI · /auth 配置模型"
        }
        MessageId::StartupEcsAuthHintLine => "直接提问，开始 AI 问答",
        MessageId::StartupConfigureAuthHintLine => "使用 /auth 配置模型后，即可开始 AI 问答",
        MessageId::StartupUpgradeHintLine => {
            "\u{1f4e6} 发现 cosh-ng 更新：{current} → {latest}，运行 `{command}` 升级，完成后重新登录"
        }
        MessageId::StartupUpgradeNoticeTitle => "cosh-ng 有可用更新",
        MessageId::StartupLegacyBashNotice => "Bash 4.2/4.3 不提供精确命令边界，普通命令记录和自动失败分析不可用。/help 可以使用。请在启用 Readline 并清除 DEBUG trap 的 Bash 提示符下输入自然语言问题。",
        _ => return None,
    })
}
