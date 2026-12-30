//! Opt-in guided authoring. All answers stay local and only final output reaches stdout.

use super::{Format, InitFormat, IntentFailure, Propose, check_interrupt, render};
use asc_daemon_protocol::intent::{EXTRACT_VERSION, ExtractParams, INTENT_TASK_BYTES};
use asc_intent::requirements::{Action, Effect, Requirements, Rule, Suggestions};
mod review;
pub(super) use review::Language;
use review::Review;
use rustix::event::{PollFd, PollFlags, Timespec, poll};
use serde_json::json;
use std::io::{self, IsTerminal, Write};
use std::path::Path;
use std::sync::atomic::AtomicBool;
use std::time::Duration;

pub(super) const VERSION: &str = "asc.intent.guided.v1";
type Result<T> = std::result::Result<T, IntentFailure>;
fn terminal(lang: Language) -> Result<()> {
    if !io::stdin().is_terminal() || !io::stderr().is_terminal() {
        return Err(IntentFailure::Clarification(lang.text(
            "--interactive requires terminal stdin and stderr",
            "--interactive 需要在终端中读取输入并显示提示，标准输出可重定向。",
        )));
    }
    Ok(())
}

fn answer(flag: &AtomicBool, lang: Language) -> Result<String> {
    let stdin = io::stdin();
    let mut buffer = [0u8; 8192];
    loop {
        check_interrupt(flag)?;
        match poll(
            &mut [PollFd::new(&stdin, PollFlags::IN)],
            Some(&Timespec {
                tv_sec: 0,
                tv_nsec: 100_000_000,
            }),
        ) {
            Ok(0) | Err(rustix::io::Errno::INTR) => continue,
            Err(e) => return Err(io::Error::from(e).into()),
            Ok(_) => {}
        }
        let count = rustix::io::read(&stdin, &mut buffer).map_err(io::Error::from)?;
        if count == 0 || buffer[count - 1] != b'\n' {
            return Err(lang.cancelled());
        }
        return String::from_utf8(buffer[..count - 1].to_vec())
            .map_err(|_| IntentFailure::Input("expected UTF-8 input"));
    }
}

pub(super) fn local(format: InitFormat, flag: &AtomicBool) -> Result<u8> {
    let lang = Language::detect("");
    terminal(lang)?;
    review(vec![], None, format.into(), flag, lang, false)
}

impl From<InitFormat> for Format {
    fn from(format: InitFormat) -> Self {
        match format {
            InitFormat::Json => Self::Json,
            InitFormat::Cedar => Self::Cedar,
        }
    }
}

fn retry_prompt(flag: &AtomicBool, lang: Language) -> Result<()> {
    let prompt = lang.text(
        "Request limit reached. Wait or shorten the task. 1 Retry (may incur charges)   q Quit\n>",
        "请求超出服务限制。可稍等后重试，或退出后缩短任务。1 重试（可能计费）　q 退出\n>",
    );
    let mut err = io::stderr().lock();
    loop {
        write!(err, "{prompt} ")?;
        err.flush()?;
        match answer(flag, lang)?.trim() {
            "1" | "r" | "R" => return Ok(()),
            "q" | "Q" | "取消" | "cancel" => return Err(lang.cancelled()),
            _ => {}
        }
    }
}

pub(super) fn prefill(
    args: &Propose,
    socket: &Path,
    timeout: Duration,
    flag: &AtomicBool,
) -> Result<u8> {
    let lang = Language::detect(&args.task);
    terminal(lang)?;
    if args.task.trim().is_empty() || args.task.len() > INTENT_TASK_BYTES {
        return Err(IntentFailure::Limit);
    }
    writeln!(
        io::stderr(),
        "{}",
        lang.text(
            "The task will be sent to the configured model and may incur charges. Your answers stay local.",
            "任务描述会发送给已配置的模型，可能产生费用。后续回答不会发送给模型。",
        )
    )?;
    let draft: Suggestions = loop {
        match super::request(
            socket,
            timeout,
            flag,
            asc_daemon_protocol::method::INTENT_EXTRACT,
            ExtractParams {
                format_version: EXTRACT_VERSION.into(),
                task: args.task.clone(),
            },
        ) {
            Err(IntentFailure::Daemon { code, .. })
                if code.as_str() == asc_daemon_protocol::error_code::RESOURCE_EXHAUSTED =>
            {
                retry_prompt(flag, lang)?;
            }
            response => break response?,
        }
    };
    draft
        .check(&args.task)
        .map_err(|_| IntentFailure::Response)?;
    for (i, line) in args.task.lines().enumerate() {
        let cited = draft.rules.iter().any(|r| r.line == Some(i + 1));
        writeln!(
            io::stderr(),
            "[{}] {}{}",
            i + 1,
            render::escape(line),
            if cited {
                ""
            } else {
                lang.text(" (not mapped)", "（未对应到规则，请核对）")
            }
        )?;
    }
    let transfer = check_constraints(&draft, lang)?;
    review(
        draft.rules,
        args.agent_type.clone(),
        args.format,
        flag,
        lang,
        transfer,
    )
}

fn check_constraints(draft: &Suggestions, lang: Language) -> Result<bool> {
    // Only a specific, explicitly reviewed substitution is possible. Never
    // interpret free-form model explanations as permission to drop a constraint.
    let mut transfer = false;
    let mut blocked = false;
    for gap in &draft.unresolved {
        if gap == "ask:external_transfer" {
            transfer = true;
            continue;
        }
        blocked = true;
        let reason = if gap == "unsupported:host" {
            lang.text(
                    "Domain and IP filters require a separate network control. This policy can only cover all destinations.",
                    "当前策略只能控制全部联网。按域名或 IP 放行需单独配置网络访问控制，不能用放开全部联网代替。",
                ).to_string()
        } else {
            render::escape(gap)
        };
        writeln!(
            io::stderr(),
            "{} {}",
            lang.text("Unresolved:", "无法表达的条件"),
            reason
        )?;
    }
    if blocked {
        return Err(IntentFailure::Clarification(lang.text(
            "Resolve unsupported conditions and retry.",
            "请调整上述条件后重试，未生成策略。",
        )));
    }
    if transfer
        && draft
            .rules
            .iter()
            .any(|r| r.action == Action::Network && r.effect != Effect::Deny)
    {
        return Err(IntentFailure::Clarification(lang.text(
            "Blocking all network access conflicts with the requested access. Separate these tasks and retry.",
            "全面禁网与任务中的联网要求冲突。请拆分任务后重试，未生成策略。",
        )));
    }
    Ok(transfer)
}

fn review(
    rules: Vec<Rule>,
    agent_type: Option<String>,
    format: Format,
    flag: &AtomicBool,
    lang: Language,
    transfer: bool,
) -> Result<u8> {
    let spec = Review {
        lang,
        input: &mut || answer(flag, lang),
        out: &mut io::stderr().lock(),
        base: None,
        transfer,
    }
    .collect(&Requirements {
        format_version: asc_intent::requirements::VERSION.into(),
        agent_type,
        rules,
    })?;
    emit(&spec, format, flag)
}

pub(super) fn emit(spec: &Requirements, format: Format, flag: &AtomicBool) -> Result<u8> {
    check_interrupt(flag)?;
    let preview = spec
        .compile()
        .map_err(|e| IntentFailure::Spec(render::escape(&e.to_string())))?;
    let report = asc_intent::verify::verify(spec, &preview.artifact.text, None)
        .map_err(|e| IntentFailure::Spec(render::escape(&e.to_string())))?;
    if !report.violations.is_empty() {
        return Err(IntentFailure::Input(
            "generated policy differs from reviewed requirements",
        ));
    }
    check_interrupt(flag)?;
    let mut out = io::stdout().lock();
    match format {
        Format::Json => writeln!(
            out,
            "{}",
            json!({
                "format_version": VERSION,
                "requirements": spec,
                "approved": false,
                "schema_sha256": preview.artifact.schema_sha256,
                "policy": preview.artifact.text,
                "statements": preview.statements,
                "verification": report
            })
        )?,
        Format::Cedar | Format::Text => {
            writeln!(
                out,
                "// LOCAL: guided preview, not approved, not effective."
            )?;
            if matches!(format, Format::Text) {
                writeln!(
                    out,
                    "// Checked {} candidate requests. No active or execution check.",
                    report.checked
                )?;
            }
            writeln!(out, "{}", preview.artifact.text)?;
        }
    }
    Ok(0)
}
