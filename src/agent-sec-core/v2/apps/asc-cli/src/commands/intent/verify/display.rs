//! Human-readable verification output. Keep the status and scope of each check distinct.
use super::super::{guided::Language, render::escape};
use asc_intent::verify::{Report, VerificationError, Witness};
use std::io::{self, Write};

fn decision(lang: Language, name: &'static str) -> &'static str {
    match name {
        "ungranted" => lang.text("no grant", "未授权"),
        "forbid" => lang.text("explicitly forbidden", "明确禁止"),
        "allow" => lang.text("allowed", "允许"),
        "confirm" => lang.text("confirm per command", "每次执行命令前确认"),
        "confirmation_without_grant" => {
            lang.text("confirmation without a grant", "要求确认但未授权")
        }
        other => other,
    }
}

fn difference(out: &mut impl Write, lang: Language, w: &Witness) -> io::Result<()> {
    let view = if w.before.is_some() {
        lang.text("Sandbox with candidate", "追加候选后的 Sandbox")
    } else {
        lang.text("Candidate", "候选策略")
    };
    let operation = match (w.action.as_str(), w.operation.as_deref()) {
        ("file.write", Some("delete")) => lang.text("delete", "删除"),
        ("file.write", Some("rename")) => lang.text("rename", "重命名"),
        ("file.write", Some("setattr")) => lang.text("change attributes", "修改属性"),
        ("file.write", Some("create")) => lang.text("create", "创建"),
        ("file.write", _) => lang.text("write", "写入"),
        ("file.read", _) => lang.text("read", "读取"),
        ("file.exec", _) => lang.text("execute", "执行"),
        ("network.use", _) => lang.text("network access", "联网"),
        _ => &escape(&w.action),
    };
    let agent = escape(
        w.agent_type
            .as_deref()
            .unwrap_or(lang.text("untyped", "未指定类型")),
    );
    writeln!(
        out,
        "{view} · {} {agent} · {operation} {}",
        lang.text("Test agent type", "测试用智能体类型"),
        escape(&w.target)
    )?;
    write!(
        out,
        "  {} {}  →  {} {}",
        lang.text("Expected", "预期"),
        decision(lang, w.expected),
        lang.text("Actual", "实际"),
        decision(lang, w.actual)
    )?;
    if let Some(before) = w.before {
        write!(
            out,
            "  ({} {})",
            lang.text("before", "追加前"),
            decision(lang, before)
        )?;
    }
    for n in &w.requirements {
        write!(out, "  R{n}")?;
    }
    writeln!(out)?;
    let hint = match (w.expected, w.actual) {
        ("forbid", "ungranted") => lang.text(
            "Add an explicit prohibition. Without it, another policy could grant access.",
            "请补上明确禁令。当前没有授权，但其他策略仍可能放行。",
        ),
        ("ungranted", "allow" | "confirm") => lang.text(
            "Extra access. Narrow the matching grants to the reviewed scope.",
            "发现额外授权。请将允许规则收窄到已核对的范围。",
        ),
        ("confirm", "allow") => lang.text(
            "Require confirmation before each command.",
            "请补上每次执行命令前的确认要求。",
        ),
        _ => lang.text(
            "Check the matching grants and prohibitions.",
            "请核对相关的授权和禁止规则。",
        ),
    };
    writeln!(out, "  {hint}")?;
    if !w.matched.is_empty() {
        writeln!(
            out,
            "  {} {}",
            lang.text("Matched policies", "命中策略"),
            escape(&w.matched.join(", "))
        )?;
    }
    Ok(())
}

pub(super) fn summary(
    out: &mut impl Write,
    code: u8,
    active: bool,
    result: &Result<Report, VerificationError>,
    solver: Option<&Result<Option<String>, VerificationError>>,
) -> io::Result<()> {
    let lang = Language::detect("");
    let status = match code {
        0 => lang.text(
            "Passed within the checked scope",
            "验证通过（限本次检查范围）",
        ),
        3 => lang.text(
            "Policy differs from reviewed requirements",
            "验证未通过，策略与已核对的需求不一致",
        ),
        _ => lang.text("Inconclusive", "无法判定，检查未完成"),
    };
    writeln!(out, "{status}")?;
    let scope = if active {
        lang.text(
            "Candidate and additive Sandbox (ordinary writes only in Sandbox)",
            "候选策略及追加后的 Sandbox（Sandbox 仅检查普通写入、读取、执行和联网）",
        )
    } else {
        lang.text("Candidate only", "仅候选策略")
    };
    match result {
        Ok(report) => {
            writeln!(
                out,
                "{scope} · {} {}",
                report.checked,
                lang.text("requests checked", "个请求已检查")
            )?;
            for w in &report.violations {
                difference(out, lang, w)?;
            }
        }
        Err(error) => writeln!(out, "{scope} · {}", escape(&error.to_string()))?,
    }
    if let Some(check) = solver {
        let message = match check {
            Ok(None) => lang.text(
                "SymCC · Candidate allow/deny decisions match. This check cannot distinguish explicit bans from missing grants or verify confirmation requirements.",
                "SymCC · 候选的允许和拒绝结果一致。此项无法区分明确禁止和未授权，也不检查确认要求。",
            ),
            Ok(Some(_)) => lang.text(
                "SymCC · Candidate decisions differ. See --format json for the counterexample.",
                "SymCC · 候选的允许和拒绝结果有差异。使用 --format json 查看反例。",
            ),
            Err(_) => lang.text(
                "SymCC · Inconclusive. Check cvc5 and see --format json for details.",
                "SymCC · 无法判定。请检查 cvc5，使用 --format json 查看详情。",
            ),
        };
        writeln!(out, "{message}")?;
    }
    writeln!(out,"{}",lang.text(
        "This checks reviewed rules only. It does not publish policy or verify runtime enforcement.",
        "仅对照已核对的规则，未发布策略，也未验证运行时执行效果。",
    ))
}
