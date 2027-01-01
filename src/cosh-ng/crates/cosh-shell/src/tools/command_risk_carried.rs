//! Carried-payload classifier for the command-risk walker (#2064):
//! classifies the entire command string held by an inline-code option
//! (`su -c`, `sh -c`) or a rest-command carrier (`eval`) so a payload
//! program hidden behind a benign prefix cannot drop the verdict.

use super::command_risk::{CommandAssessment, CommandShape, RiskImpact, SideEffectClass};
use super::command_risk_launcher::{walk_launcher_chain, LauncherWalk};
use super::command_risk_parser::{is_env_assignment, parse_command};
use super::command_risk_verdict::launcher_walk_verdict;

/// Severity order used when a carried command holds several segments:
/// the worst segment decides the chain verdict.
fn walk_severity(walk: &LauncherWalk) -> u8 {
    match walk {
        LauncherWalk::SystemControl { .. } => 3,
        LauncherWalk::Unresolved { .. } => 2,
        LauncherWalk::Other { high: Some(_), .. } => 1,
        LauncherWalk::Other { high: None, .. } => 0,
    }
}

/// Reserved words that open shell control-flow constructs: a stage
/// headed by one executes whatever the construct decides at runtime
/// (`if true; then reboot; fi`), which a token-level walk cannot prove
/// safe — fail closed (I5).
const SHELL_RESERVED_WORDS: &[&str] = &[
    "if", "then", "else", "elif", "fi", "while", "until", "do", "done", "for", "case", "esac",
    "in", "select", "function", "coproc", "!", "{", "}", "[[", "]]",
];

/// Classifies the entire command string carried by an inline-code
/// option (`su -c`, `sh -c`) or a rest-command carrier (`eval`). Every
/// compound segment and pipeline stage is walked, and the worst verdict
/// wins, so `sh -c 'echo ok; reboot'` keeps the reboot payload instead
/// of being judged by its first word alone (#2064).
pub(super) fn classify_carried_command(command: &str, escalated: bool) -> LauncherWalk {
    let parsed = parse_command(command);
    // Opaque payloads fail closed (I5): command substitution executes
    // its inner command during expansion (`echo $(reboot)`), Complex
    // shapes hide executables behind grouping or background operators,
    // and Unparseable means nothing can be proven — in every case the
    // verdict may not drop below the high-risk gate.
    if matches!(
        parsed.shape,
        CommandShape::Unparseable | CommandShape::CommandSubstitution | CommandShape::Complex
    ) {
        return LauncherWalk::Unresolved { escalated };
    }
    // Compound payloads carry per-segment stage lists; simple and
    // pipeline payloads keep their stages flat.
    let segments: Vec<&[Vec<String>]> = if parsed.segments.is_empty() {
        vec![parsed.stages.as_slice()]
    } else {
        parsed.segments.iter().map(Vec::as_slice).collect()
    };
    let mut worst: Option<LauncherWalk> = None;
    for stages in segments {
        for stage in stages {
            let start = stage
                .iter()
                .position(|token| !is_env_assignment(token))
                .unwrap_or(stage.len());
            let stage_tokens = &stage[start..];
            // A control-flow construct decides the executed command at
            // runtime: the stage cannot be resolved token-wise (I5).
            if stage_tokens
                .first()
                .is_some_and(|head| SHELL_RESERVED_WORDS.contains(&head.as_str()))
            {
                return LauncherWalk::Unresolved { escalated };
            }
            let Some(walk) = walk_launcher_chain(stage_tokens) else {
                continue;
            };
            if worst
                .as_ref()
                .is_none_or(|current| walk_severity(&walk) >= walk_severity(current))
            {
                worst = Some(walk);
            }
        }
    }
    match worst {
        Some(mut walk) => {
            // Escalation earned by the outer chain is never dropped (I3).
            match &mut walk {
                LauncherWalk::SystemControl { escalated: inner }
                | LauncherWalk::Unresolved { escalated: inner }
                | LauncherWalk::Other {
                    escalated: inner, ..
                } => *inner |= escalated,
            }
            walk
        }
        // Every segment resolved to an ordinary program: the carrier
        // contributes nothing and the caller's verdict applies (I3).
        None => LauncherWalk::Other {
            escalated,
            high: None,
        },
    }
}

/// Adds the markers the Trust-mode gate reads to a verdict, for every program
/// the command or one of its substitutions runs.
pub(super) fn keep_irrecoverable_gate(result: &mut CommandAssessment, command: &str) {
    let bodies = substitution_bodies(command).into_iter();
    let texts = std::iter::once((command, false)).chain(bodies.map(|body| (body, true)));
    for (text, substituted) in texts {
        gate_programs(result, text, substituted);
        // A quote inside a comment or here-document can hide the lines after
        // it from the parser, so every line is read on its own as well.
        for line in text.lines().map(without_comment) {
            gate_programs(result, line, substituted);
            for body in substitution_bodies(line) {
                gate_programs(result, body, true);
            }
        }
    }
}

/// Marks the verdict when a stage of `text` runs a system-control program or an
/// unresolved launcher. In a substitution, control flow fails closed as it does
/// in [`classify_carried_command`].
fn gate_programs(result: &mut CommandAssessment, text: &str, substituted: bool) {
    let text = without_redirections(text);
    let parsed = parse_command(&text);
    // Quotes the parser cannot pair leave no stages: read the words as they
    // stand, so a comment or here-document cannot hide the program.
    let words = |part: &str| part.split_whitespace().map(str::to_string).collect();
    let loose: Vec<Vec<String>> = text
        .split([';', '&', '|', '(', ')', '\n'])
        .map(words)
        .collect();
    let parse_failed = parsed.segments.is_empty() && parsed.stages.is_empty();
    let stages: Vec<&Vec<String>> = if parse_failed {
        loose.iter().collect()
    } else if parsed.segments.is_empty() {
        parsed.stages.iter().collect()
    } else {
        parsed.segments.iter().flatten().collect()
    };
    // `f() {`, also written `f ( ) {`.
    let defines_function = text
        .split('(')
        .skip(1)
        .any(|rest| rest.trim_start().starts_with(')'));
    for stage in stages {
        let start = stage.iter().position(|token| !is_env_assignment(token));
        let tokens = &stage[start.unwrap_or(stage.len())..];
        let control_flow = tokens
            .first()
            .is_some_and(|head| SHELL_RESERVED_WORDS.contains(&head.as_str()));
        if control_flow && substituted && !parse_failed {
            keep_unresolved(result);
        }
        // Inside a construct the program is not the first word: `then reboot`,
        // `case x in x) reboot`, `f() { reboot; }`.
        let candidates = if control_flow || defines_function {
            tokens.len()
        } else {
            1
        };
        for offset in 0..candidates.min(tokens.len()) {
            let Some((effects, reasons, _)) = walk_launcher_chain(&tokens[offset..])
                .and_then(|walk| launcher_walk_verdict(&walk))
            else {
                continue;
            };
            if effects.contains(&SideEffectClass::SystemControl) {
                result.impact = RiskImpact::High;
                if !result
                    .side_effects
                    .contains(&SideEffectClass::SystemControl)
                {
                    result.side_effects.push(SideEffectClass::SystemControl);
                    result.reasons.push("system-control");
                }
            }
            if reasons.contains(&UNRESOLVED_REASON) {
                keep_unresolved(result);
            }
        }
    }
}

const UNRESOLVED_REASON: &str = "unresolvable-launcher-chain";

fn keep_unresolved(result: &mut CommandAssessment) {
    result.impact = RiskImpact::High;
    if !result.reasons.contains(&UNRESOLVED_REASON) {
        result.reasons.push(UNRESOLVED_REASON);
    }
}

/// The line up to an unquoted `#` at the start of a word.
fn without_comment(line: &str) -> &str {
    let mut scan = ShellScan::default();
    for (index, ch) in line.char_indices() {
        let before = &line[..index];
        if ch == '#'
            && scan.unquoted()
            && (before.is_empty() || before.ends_with([' ', '\t', ';', '|', '&', '(', ')', '`']))
        {
            return before;
        }
        scan.step(index, ch);
    }
    line
}

/// An open substitution or parenthesis.
struct OpenGroup {
    /// Start of the body; none for a plain parenthesis.
    body: Option<usize>,
    close: char,
    /// Whether the group itself is inside double quotes.
    double: bool,
}

/// Shell quoting and nesting while a command is read character by character.
#[derive(Default)]
struct ShellScan {
    open: Vec<OpenGroup>,
    single: bool,
    /// The single quotes are `$'…'`, where a backslash escapes.
    ansi: bool,
    double: bool,
    escaped: bool,
    /// The character before, if it is `$`, `<` or `>` with its shell meaning.
    previous: char,
}

impl ShellScan {
    fn unquoted(&self) -> bool {
        !(self.single || self.double || self.escaped)
    }

    /// Reads one character. Returns the body start of a substitution it closes.
    fn step(&mut self, index: usize, ch: char) -> Option<usize> {
        let previous = std::mem::take(&mut self.previous);
        if self.escaped {
            self.escaped = false;
            if ch == '\n' {
                self.previous = previous;
            }
            return None;
        }
        if self.single {
            self.single = ch != '\'';
            self.escaped = self.ansi && ch == '\\';
            return None;
        }
        match ch {
            '\\' => {
                self.escaped = true;
                self.previous = previous;
            }
            '$' if previous != '$' => self.previous = ch,
            '<' | '>' if !self.double => self.previous = ch,
            '\'' if !self.double => {
                self.single = true;
                self.ansi = previous == '$';
            }
            '"' => self.double = !self.double,
            ')' | '`' if !self.double && self.closing() == Some(ch) => {
                let group = self.open.pop()?;
                self.double = group.double;
                return group.body;
            }
            '`' => self.push(Some(index + 1), '`'),
            '(' if previous != '\0' => self.push(Some(index + 1), ')'),
            '(' if !self.double => self.push(None, ')'),
            _ => {}
        }
        None
    }

    fn closing(&self) -> Option<char> {
        self.open.last().map(|group| group.close)
    }

    /// Quoting starts afresh inside a group.
    fn push(&mut self, body: Option<usize>, close: char) {
        let double = std::mem::take(&mut self.double);
        self.open.push(OpenGroup {
            body,
            close,
            double,
        });
    }
}

/// The text inside `$(…)`, backtick and process substitutions, nested ones
/// included. The parser folds it into the surrounding stage, so it has to be
/// read on its own. An unclosed body runs to the end of the command.
fn substitution_bodies(command: &str) -> Vec<&str> {
    let mut scan = ShellScan::default();
    let mut bodies = Vec::new();
    for (index, ch) in command.char_indices() {
        bodies.extend(scan.step(index, ch).map(|start| &command[start..index]));
    }
    let unclosed = scan.open.iter().filter_map(|group| group.body);
    bodies.extend(unclosed.map(|start| &command[start..]));
    bodies
}

/// The command without its redirections. The parser keeps a target as an
/// ordinary token, so in `>log reboot` it would pass for the program.
fn without_redirections(command: &str) -> String {
    let mut scan = ShellScan::default();
    let mut output = String::with_capacity(command.len());
    let mut resume = 0;
    for (index, ch) in command.char_indices() {
        if index < resume {
            continue;
        }
        let tail = &command[index + ch.len_utf8()..];
        if !matches!(ch, '<' | '>') || !scan.unquoted() || tail.starts_with('(') {
            scan.step(index, ch);
            output.push(ch);
            continue;
        }
        trim_descriptor(&mut output, ch);
        let operators: &[&str] = match ch {
            '>' => &[">", "|", "&"],
            _ => &["<<", "<-", "<", ">", "&"],
        };
        let mut word = operators
            .iter()
            .find_map(|operator| tail.strip_prefix(operator))
            .unwrap_or(tail);
        while let Some(rest) = word
            .strip_prefix([' ', '\t'])
            .or_else(|| word.strip_prefix("\\\n"))
        {
            word = rest;
        }
        resume = command.len() - word.len() + word_end(word, scan.closing());
        output.push(' ');
    }
    output
}

/// Removes what belongs to a redirection operator but stands before it: the
/// `2` of `2>`, the `{fd}` of `{fd}>` and the `&` of `&>`.
fn trim_descriptor(output: &mut String, operator: char) {
    if operator == '>' && output.ends_with('&') && !output.ends_with("&&") {
        output.pop();
        return;
    }
    let digits = output.trim_end_matches(|ch: char| ch.is_ascii_digit());
    let variable = output
        .strip_suffix('}')
        .map(|text| text.trim_end_matches(|ch: char| ch.is_ascii_alphanumeric() || ch == '_'))
        .and_then(|text| text.strip_suffix('{'));
    let kept = variable.unwrap_or(digits);
    if kept.is_empty() || kept.ends_with([' ', '\t', '\n', ';', '|', '&', '(', '`']) {
        output.truncate(kept.len());
    }
}

/// Length of the shell word at the start of `text`. `enclosing` closes the
/// group that the word is in.
fn word_end(text: &str, enclosing: Option<char>) -> usize {
    let mut scan = ShellScan::default();
    for (index, ch) in text.char_indices() {
        let ends = match ch {
            ' ' | '\t' | '\n' | ';' | '|' | '&' | ')' => true,
            '(' => scan.previous == '\0',
            '<' | '>' => !text[index + 1..].starts_with('('),
            '`' => enclosing == Some('`'),
            _ => false,
        };
        if ends && scan.open.is_empty() && scan.unquoted() {
            return index;
        }
        scan.step(index, ch);
    }
    text.len()
}
