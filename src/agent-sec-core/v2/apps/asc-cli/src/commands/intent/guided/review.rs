//! Local questions use validated permission scopes, never task keywords or host files.

use super::{IntentFailure, Result, render};
use asc_intent::requirements::{Action, Effect, MAX_RULES, RequirementError, Requirements, Rule};
use std::io::Write;

#[derive(Clone, Copy)]
pub(in crate::commands::intent) struct Language(bool);

impl Language {
    pub(in crate::commands::intent) fn detect(task: &str) -> Self {
        let locale = ["LC_ALL", "LC_MESSAGES", "LANG"]
            .into_iter()
            .filter_map(|name| std::env::var(name).ok())
            .find(|s| !s.is_empty());
        Self(
            task.chars().any(|c| matches!(c, '\u{3400}'..='\u{9fff}'))
                || locale.is_some_and(|s| s.split(['_', '-', '.']).next() == Some("zh")),
        )
    }

    pub(in crate::commands::intent) fn text(
        self,
        en: &'static str,
        zh: &'static str,
    ) -> &'static str {
        if self.0 { zh } else { en }
    }

    pub(super) fn cancelled(self) -> IntentFailure {
        IntentFailure::Clarification(self.text(
            "Review cancelled. No policy generated.",
            "已取消，未生成策略。",
        ))
    }

    fn describe(self, r: &Rule) -> String {
        let effect = match r.effect {
            Effect::Allow => self.text("Allow", "允许"),
            Effect::Deny => self.text("Forbid", "禁止"),
            Effect::Confirm => self.text("Confirm before each command", "每次执行命令前确认"),
        };
        let action = match r.action {
            Action::Read => self.text("read", "读取"),
            Action::Write => self.text(
                "all changes (including deletion and rename)",
                "写入（含创建、删除、重命名和属性变更）",
            ),
            Action::Modify => self.text("content changes", "修改内容"),
            Action::Delete => self.text("deletion", "删除"),
            Action::Exec => self.text("execution", "执行"),
            Action::Network => self.text("network access (all destinations)", "联网（所有目标）"),
        };
        if self.0 {
            format!("{effect}{action}")
        } else {
            format!("{effect} {action}")
        }
    }
}

fn rule(action: Action, effect: Effect) -> Rule {
    Rule {
        action,
        effect,
        path: None,
        line: None,
    }
}

pub(super) struct Review<'a> {
    pub(super) input: &'a mut dyn FnMut() -> Result<String>,
    pub(super) out: &'a mut dyn Write,
    pub(super) base: Option<String>,
    pub(super) lang: Language,
    pub(super) transfer: bool,
}

impl Review<'_> {
    fn ask(&mut self, prompt: &str) -> Result<String> {
        write!(self.out, "{prompt} ")?;
        self.out.flush()?;
        let value = (self.input)()?;
        if matches!(value.trim(), "q" | "Q" | "cancel" | "取消") {
            return Err(self.lang.cancelled());
        }
        Ok(value)
    }

    fn choose<T: Copy>(&mut self, prompt: &str, options: &[T], default_first: bool) -> Result<T> {
        loop {
            let raw = self.ask(prompt)?;
            let answer = if default_first && raw.trim().is_empty() {
                "1"
            } else {
                raw.trim()
            };
            if let Some(value) = answer
                .parse::<usize>()
                .ok()
                .and_then(|i| i.checked_sub(1))
                .and_then(|i| options.get(i))
            {
                return Ok(*value);
            }
            writeln!(
                self.out,
                "{} 1–{}",
                self.lang.text("Choose", "请输入选项编号"),
                options.len()
            )?;
        }
    }

    fn target(&mut self, r: &Rule) -> Result<String> {
        let lang = self.lang;
        let question = match (r.action, r.effect) {
            (Action::Read, Effect::Allow) => lang.text(
                "Which file or directory should the agent read?",
                "从哪里读取原始文件？",
            ),
            (Action::Write | Action::Modify, Effect::Allow) => {
                lang.text("Where should the agent write?", "将结果写到哪里？")
            }
            _ => &format!(
                "{}{}",
                lang.describe(r),
                lang.text(" — which path?", "，目标路径是？")
            ),
        };
        loop {
            let mut value = self.ask(question)?;
            if value.trim().is_empty() {
                continue;
            }
            if !value.starts_with('/') {
                while self.base.is_none() {
                    let base = self.ask(lang.text(
                        "Absolute base for relative paths:",
                        "相对路径以哪个绝对目录为基准？",
                    ))?;
                    if valid_path(&base) && !base.contains('*') {
                        self.base = Some(base);
                    } else {
                        writeln!(
                            self.out,
                            "{}",
                            lang.text(
                                "Enter an absolute directory such as /srv/demo.",
                                "请输入绝对目录，例如 /srv/demo。"
                            )
                        )?;
                    }
                }
                if let Some(base) = &self.base {
                    value = format!("{}/{value}", base.trim_end_matches('/'));
                }
            }
            // Only a directory explicitly marked by the user gets a recursive scope.
            if value != "/" && value.ends_with('/') {
                value.push_str("**");
            }
            if valid_path(&value) {
                return Ok(value);
            }
            writeln!(
                self.out,
                "{}",
                lang.text(
                    "Use a file path or a directory ending in /**. Avoid .. and shell variables.",
                    "请输入文件路径或以 /** 结尾的目录，不支持 .. 和环境变量。"
                )
            )?;
        }
    }

    fn custom(&mut self) -> Result<Rule> {
        let lang = self.lang;
        let action = self.choose(
            lang.text(
                "Action: 1 read, 2 all writes, 3 modify contents, 4 delete, 5 execute, 6 whole network:",
                "选择操作　1 读取　2 写入（含删除）　3 修改内容　4 删除　5 执行　6 联网",
            ),
            &[Action::Read, Action::Write, Action::Modify, Action::Delete, Action::Exec, Action::Network],
            false,
        )?;
        let effect = if matches!(action, Action::Modify | Action::Delete) {
            self.choose(
                lang.text("Effect: 1 allow, 2 forbid:", "选择权限　1 允许　2 禁止"),
                &[Effect::Allow, Effect::Deny],
                false,
            )?
        } else {
            self.choose(
                lang.text(
                    "Effect: 1 allow, 2 forbid, 3 confirm per command:",
                    "选择权限　1 允许　2 禁止　3 每次执行命令前确认",
                ),
                &[Effect::Allow, Effect::Deny, Effect::Confirm],
                false,
            )?
        };
        Ok(rule(action, effect))
    }

    fn template(&mut self) -> Result<Vec<Rule>> {
        let lang = self.lang;
        match self.choose(
            lang.text(
                "Task: 1 custom, 2 analyze logs and write a report, 3 protect a file:",
                "想做什么？　1 自定义　2 分析日志并生成报告　3 保护文件",
            ),
            &[1, 2, 3],
            false,
        )? {
            1 => Ok(vec![self.custom()?]),
            2 => Ok(vec![
                rule(Action::Read, Effect::Allow),
                rule(Action::Write, Effect::Allow),
            ]),
            _ => {
                let action = self.choose(
                    lang.text(
                        "Protection: 1 all changes, 2 deletion only, 3 content changes only:",
                        "要禁止哪些操作？　1 所有改动　2 仅删除　3 仅修改内容",
                    ),
                    &[Action::Write, Action::Delete, Action::Modify],
                    false,
                )?;
                Ok(vec![rule(action, Effect::Deny)])
            }
        }
    }

    fn fill_targets(&mut self, rules: &mut [Rule]) -> Result<()> {
        if rules
            .iter()
            .any(|r| r.action != Action::Network && r.path.is_none())
        {
            writeln!(
                self.out,
                "{}",
                self.lang.text(
                    "For a directory and its contents, end the path with / or /** (e.g. /data/logs/).",
                    "文件直接填路径。目录以 / 结尾，例如 /data/logs/，包括所有子目录。",
                )
            )?;
        }
        let pending_protection = |r: &Rule| {
            r.line.is_some()
                && r.effect == Effect::Deny
                && matches!(r.action, Action::Write | Action::Modify | Action::Delete)
                && r.path.is_none()
        };
        for r in rules
            .iter_mut()
            .filter(|r| r.action != Action::Network && r.path.is_none() && !pending_protection(r))
        {
            r.path = Some(self.target(r)?);
        }
        let mut sources = rules
            .iter()
            .filter(|r| r.action == Action::Read && r.effect != Effect::Deny)
            .filter_map(|r| r.path.as_ref());
        let source = sources
            .next()
            .filter(|first| sources.all(|other| other == *first))
            .cloned();
        let protections = rules
            .iter()
            .filter(|r| pending_protection(r))
            .map(|r| self.lang.describe(r))
            .collect::<Vec<_>>();
        let mut reuse = None;
        if let Some(path) = source.filter(|_| !protections.is_empty()) {
            writeln!(
                self.out,
                "{} → {}",
                protections.join(" / "),
                render::escape(&path)
            )?;
            if self.choose(
                self.lang.text(
                    "1 Apply these restrictions to this input   2 Enter paths separately",
                    "1 对这份原件应用上述限制　2 分别填写路径",
                ),
                &[true, false],
                false,
            )? {
                reuse = Some(path);
            }
        }
        for r in rules.iter_mut().filter(|r| pending_protection(r)) {
            r.path = Some(match &reuse {
                Some(path) => path.clone(),
                None => self.target(r)?,
            });
        }
        Ok(())
    }

    fn protect(&mut self, spec: &mut Requirements, index: usize) -> Result<()> {
        let lang = self.lang;
        let input = spec.rules[index].clone();
        let source = render::escape(input.path.as_deref().unwrap_or_default());
        for i in spec.overlapping_outputs(&input) {
            let target = render::escape(spec.rules[i].path.as_deref().unwrap_or_default());
            writeln!(
                self.out,
                "{} {source} ↔ {target}",
                lang.text(
                    "Input and output overlap. Protecting the input could block the output.",
                    "输入与输出范围重叠，保护原件可能阻止写入结果。"
                )
            )?;
            let change = self.choose(
                lang.text(
                    "1 change output path, 2 keep overlap without adding protection:",
                    "1 更换输出路径　2 保留重叠范围，不增加原件保护",
                ),
                &[true, false],
                false,
            )?;
            if !change {
                return Ok(());
            }
            loop {
                spec.rules[i].path = Some(self.target(&spec.rules[i])?);
                spec.rules[i].line = None;
                if !spec.overlapping_outputs(&input).contains(&i) {
                    break;
                }
                writeln!(
                    self.out,
                    "{}",
                    lang.text(
                        "Choose a path outside the input.",
                        "请将结果写到输入范围以外。"
                    )
                )?;
            }
        }
        writeln!(self.out, "{} {source}", lang.text("Originals:", "原始文件"))?;
        let actions: &[Action] = if spec.protects_content(&input) {
            self.choose(lang.text(
                "Content changes are forbidden, but deletion is not explicitly blocked.\n1 Forbid all changes   2 Also forbid deletion   3 Keep current rules",
                "已禁止修改内容，但没有明确禁止删除。\n1 禁止所有改动　2 同时禁止删除　3 保留现有规则",
            ), &[&[Action::Write][..], &[Action::Delete], &[]], false)?
        } else {
            self.choose(
                lang.text(
                    "Protect originals? [1] forbid all changes, 2 deletion only, 3 no extra rule, 4 content changes and deletion, 5 content changes only (Enter = 1):",
                    "如何保护原件？　1 禁止所有改动　2 仅禁止删除　3 不新增规则　4 禁止修改内容和删除　5 仅禁止修改内容（回车选 1）",
                ),
                &[&[Action::Write][..], &[Action::Delete], &[], &[Action::Modify,Action::Delete], &[Action::Modify]],
                true,
            )?
        };
        if actions == [Action::Write]
            && let Some(existing) = spec.rules.iter_mut().find(|r| {
                r.effect == Effect::Deny && r.action == Action::Modify && r.path == input.path
            })
        {
            existing.action = Action::Write;
            existing.line = None;
            return Ok(());
        }
        if spec.rules.len() + actions.len() > MAX_RULES {
            return Err(IntentFailure::Clarification(lang.text(
                "Too many rules. Split the task to keep all protections.",
                "规则过多，请拆分任务以保留所有保护。",
            )));
        }
        spec.rules.extend(actions.iter().map(|&action| Rule {
            path: input.path.clone(),
            ..rule(action, Effect::Deny)
        }));
        Ok(())
    }

    fn clarify(&mut self, spec: &mut Requirements) -> Result<()> {
        let lang = self.lang;
        if self.transfer {
            if !self.choose(lang.text(
                "Blocking external transfers alone is unsupported. Blocking all network access includes internal services and cannot guarantee data loss prevention.\n1 Block all network access   2 Stop",
                "无法单独限制数据外传。全面禁网也会阻断内网服务，且不能保证数据不会通过其他途径外传。\n1 改为禁止全部联网　2 停止生成",
            ), &[true, false], false)? {
                return Err(lang.cancelled());
            }
            if !spec.rules.iter().any(|r| r.action == Action::Network) {
                spec.rules.push(rule(Action::Network, Effect::Deny));
            }
        }
        for index in spec.unprotected_inputs() {
            if spec.rules.len() >= MAX_RULES {
                return self.warn_limit();
            }
            self.protect(spec, index)?;
        }
        if spec.needs_network_choice() {
            if spec.rules.len() >= MAX_RULES {
                return self.warn_limit();
            }
            let network = self.choose(
                lang.text(
                    "Network access? [1] forbid, 2 confirm per command for all destinations, 3 no new rule (Enter = 1):",
                    "能否联网？　1 禁止联网　2 每次执行命令前确认（所有目标）　3 不新增规则（回车选 1）",
                ),
                &[Some(Effect::Deny), Some(Effect::Confirm), None],
                true,
            )?;
            if let Some(effect) = network {
                spec.rules.push(rule(Action::Network, effect));
            }
        }
        Ok(())
    }

    fn warn_limit(&mut self) -> Result<()> {
        writeln!(
            self.out,
            "{}",
            self.lang.text(
                "Rule limit reached. Remove a rule before adding more protections.",
                "已达规则上限。若需增加保护，请先移除一条规则。"
            )
        )?;
        Ok(())
    }

    fn summary(&mut self, spec: &Requirements, can_scope: bool) -> Result<bool> {
        let lang = self.lang;
        let agent = render::escape(
            spec.agent_type
                .as_deref()
                .unwrap_or(lang.text("all agents", "所有智能体")),
        );
        writeln!(
            self.out,
            "\n{} {agent}",
            lang.text("Review · applies to", "请核对权限 · 适用范围")
        )?;
        if can_scope {
            writeln!(
                self.out,
                "{}",
                lang.text(
                    "To restrict the agent type, enter agent NAME (e.g. agent cosh).",
                    "需要限定智能体类型时，可输入“范围 cosh”。"
                )
            )?;
        }
        for (i, r) in spec.rules.iter().enumerate() {
            let origin = r.line.map_or_else(String::new, |n| {
                if lang.0 {
                    format!("（任务第 {n} 行）")
                } else {
                    format!(" (task line {n})")
                }
            });
            let target = r
                .path
                .as_deref()
                .map_or_else(String::new, |p| format!(" {}", render::escape(p)));
            writeln!(self.out, "R{}  {}{target}{origin}", i + 1, lang.describe(r))?;
        }
        if spec
            .rules
            .iter()
            .any(|r| r.action == Action::Network && r.effect == Effect::Deny)
        {
            writeln!(self.out, "{}", lang.text(
                "This also blocks internal services. It does not prevent every form of data transfer.",
                "禁网也会阻断内网服务，无法防止所有形式的数据外传。",
            ))?;
        } else if self.transfer {
            writeln!(self.out, "{}", lang.text(
                "Restore the network ban or restart to reconsider the external transfer requirement.",
                "已选择全面禁网来限制外传，请恢复禁网规则或重新填写。",
            ))?;
            return Ok(false);
        } else if !spec.rules.iter().any(|r| r.action == Action::Network) {
            writeln!(
                self.out,
                "{}",
                lang.text(
                    "No network rule. Other policies may allow access.",
                    "未添加联网规则，其他策略仍可能允许联网。"
                )
            )?;
        }
        writeln!(
            self.out,
            "{}",
            lang.text(
                "Preview only. Other policies may grant unlisted access.",
                "仅生成预览，不会发布。未列出的权限仍可能由其他策略授予。"
            )
        )?;
        if let Err(error) = spec.validate() {
            match error {
                RequirementError::Conflict(a, b) if lang.0 => {
                    writeln!(self.out, "R{a} 与 R{b} 冲突，请修改或移除其中一条。")?;
                }
                RequirementError::Format if spec.rules.is_empty() => writeln!(
                    self.out,
                    "{}",
                    lang.text("Add at least one rule.", "请至少添加一条规则。")
                )?,
                _ => writeln!(self.out, "{}", render::escape(&error.to_string()))?,
            }
            return Ok(false);
        }
        Ok(true)
    }

    pub(super) fn collect(&mut self, draft: &Requirements) -> Result<Requirements> {
        let lang = self.lang;
        writeln!(
            self.out,
            "{}",
            lang.text(
                "Press Enter after each answer. Type q at any prompt to quit without a preview.",
                "输入后按回车。随时输入 q 退出，不生成预览。"
            )
        )?;
        // Restart from the original extraction without sending any answers to the model.
        loop {
            let mut spec = draft.clone();
            self.base = None;
            if spec.rules.is_empty() && !self.transfer {
                spec.rules = self.template()?;
            }
            self.fill_targets(&mut spec.rules)?;
            // Do not re-add protections that the user removes during review.
            self.clarify(&mut spec)?;
            if self.review_rules(&mut spec)? {
                return Ok(spec);
            }
        }
    }

    fn add_rule(&mut self, spec: &mut Requirements) -> Result<()> {
        if spec.rules.len() >= MAX_RULES {
            return self.warn_limit();
        }
        spec.rules.push(self.custom()?);
        Ok(())
    }

    fn adjust(&mut self, spec: &mut Requirements, can_scope: bool) -> Result<()> {
        let lang = self.lang;
        let menu = if can_scope {
            lang.text(
                "1 Edit   2 Remove   3 Add   4 Agent type   5 Change path only   0 Back",
                "1 修改规则　2 移除规则　3 添加规则　4 适用范围　5 只改路径　0 返回",
            )
        } else {
            lang.text(
                "1 Edit   2 Remove   3 Add   5 Change path only   0 Back",
                "1 修改规则　2 移除规则　3 添加规则　5 只改路径　0 返回",
            )
        };
        loop {
            let choice = self.ask(menu)?;
            match choice.trim() {
                "0" => return Ok(()),
                "1" | "2" | "5" if spec.rules.is_empty() => {
                    writeln!(
                        self.out,
                        "{}",
                        lang.text("Choose 3 to add a rule.", "请先选 3 添加规则。")
                    )?;
                }
                "1" | "2" | "5" => {
                    let number = self
                        .ask(lang.text("Rule number (0 to go back):", "输入规则编号（0 返回）"))?;
                    if number.trim() == "0" {
                        continue;
                    }
                    if let Some(i) = rule_index(number.trim(), spec.rules.len()) {
                        if choice.trim() == "5" {
                            if spec.rules[i].action == Action::Network {
                                writeln!(
                                    self.out,
                                    "{}",
                                    lang.text("Network rules have no path.", "联网规则没有路径。")
                                )?;
                                continue;
                            }
                            spec.rules[i].path = Some(self.target(&spec.rules[i])?);
                            spec.rules[i].line = None;
                            writeln!(
                                self.out,
                                "{}",
                                lang.text(
                                    "Only this rule changed. Check related protections.",
                                    "仅修改了这一条规则，请核对关联的原件保护路径。",
                                )
                            )?;
                        } else if choice.trim() == "1" {
                            spec.rules[i] = self.custom()?;
                        } else {
                            spec.rules.remove(i);
                        }
                        return Ok(());
                    }
                    writeln!(
                        self.out,
                        "{} 1–{}",
                        lang.text("Rule number", "有效编号"),
                        spec.rules.len()
                    )?;
                }
                "3" => return self.add_rule(spec),
                "4" if can_scope => {
                    let name = self.ask(lang.text(
                        "Agent type (e.g. cosh, Enter to keep current scope):",
                        "智能体类型（如 cosh，回车保持原范围）",
                    ))?;
                    if !name.trim().is_empty() {
                        spec.agent_type = Some(name.trim().to_owned());
                    }
                    return Ok(());
                }
                _ => writeln!(
                    self.out,
                    "{}",
                    lang.text("Choose a listed number.", "请输入菜单中的编号。")
                )?,
            }
        }
    }

    fn review_rules(&mut self, spec: &mut Requirements) -> Result<bool> {
        let lang = self.lang;
        // A caller-supplied --agent-type stays pinned throughout the review.
        let can_scope = spec.agent_type.is_none();
        let mut valid = self.summary(spec, can_scope)?;
        loop {
            let choice = self.ask(if valid {
                lang.text(
                    "1/y Generate preview   2/n Adjust   3 Restart   q Quit\n>",
                    "1/y 生成预览　2/n 调整　3 重新填写　q 退出\n>",
                )
            } else {
                lang.text(
                    "2/n Adjust   3 Restart   q Quit\n>",
                    "2/n 调整　3 重新填写　q 退出\n>",
                )
            })?;
            let (cmd, arg) = choice.trim().split_once(' ').unwrap_or((choice.trim(), ""));
            let arg = arg.trim();
            let index = rule_index(arg, spec.rules.len());
            match (cmd.to_ascii_lowercase().as_str(), arg, index) {
                ("1" | "yes" | "y" | "确认", "", _) => {
                    if valid {
                        return Ok(true);
                    }
                    writeln!(
                        self.out,
                        "{}",
                        lang.text(
                            "Resolve the issues above first.",
                            "请先解决上面提示的问题。"
                        )
                    )?;
                    continue;
                }
                ("2" | "n" | "no", "", _) => self.adjust(spec, can_scope)?,
                ("3" | "restart" | "重新填写", "", _) => return Ok(false),
                ("add" | "添加", "", _) => self.add_rule(spec)?,
                ("agent" | "范围", name, _) if can_scope && !name.is_empty() => {
                    spec.agent_type = Some(name.to_owned());
                }
                ("agent" | "范围", _, _) if !can_scope => {
                    writeln!(
                        self.out,
                        "{}",
                        lang.text(
                            "Scope is fixed by --agent-type.",
                            "适用范围已由 --agent-type 指定。"
                        )
                    )?;
                    continue;
                }
                ("remove" | "移除", _, Some(i)) => {
                    spec.rules.remove(i);
                }
                ("edit" | "修改", _, Some(i)) => spec.rules[i] = self.custom()?,
                ("", _, _) if valid => {
                    writeln!(
                        self.out,
                        "{}",
                        lang.text(
                            "Enter alone does not confirm. Type y or 1 to generate a preview.",
                            "只按回车不会确认。输入 y 或 1 生成预览。"
                        )
                    )?;
                    continue;
                }
                _ => {
                    writeln!(
                        self.out,
                        "{}",
                        lang.text(
                            "Choose a listed option or use a valid rule number.",
                            "请选择菜单选项或输入有效编号。"
                        )
                    )?;
                    continue;
                }
            }
            self.fill_targets(&mut spec.rules)?;
            valid = self.summary(spec, can_scope)?;
        }
    }
}

fn rule_index(raw: &str, count: usize) -> Option<usize> {
    raw.parse::<usize>()
        .ok()
        .filter(|i| (1..=count).contains(i))
        .map(|i| i - 1)
}

fn valid_path(path: &str) -> bool {
    !path.contains(['$', '`'])
        && Requirements {
            format_version: asc_intent::requirements::VERSION.into(),
            agent_type: None,
            rules: vec![Rule {
                path: Some(path.into()),
                ..rule(Action::Read, Effect::Allow)
            }],
        }
        .validate()
        .is_ok()
}
