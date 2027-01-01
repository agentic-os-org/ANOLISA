//! SKILL.md conditional compiler.
//!
//! Transforms generic SKILL.md content into environment-specific output via two strategies:
//!
//! 1. **Precise compilation** (when `<!-- @if ... -->` directives are present):
//!    Evaluates conditional blocks and emits only the content relevant to the
//!    current environment. Directive lines are stripped from output.
//!
//! 2. **Heuristic normalization** (no directives present):
//!    Applies built-in substitution rules (e.g. `pip install` → `uv pip install`
//!    when `uv` is available) to existing SKILL.md files without modification.
//!
//! # Directive Syntax
//!
//! ```markdown
//! <!-- @if has_command("uv") -->
//! Use uv: `uv pip install -r requirements.txt`
//! <!-- @else -->
//! Use pip: `pip install -r requirements.txt`
//! <!-- @endif -->
//!
//! <!-- @if os == darwin -->
//! macOS specific content
//! <!-- @endif -->
//! ```
//!
//! # Supported Expressions
//!
//! | Expression | Description |
//! |---|---|
//! | `os == darwin\|linux\|windows` | OS comparison |
//! | `os != darwin` | Negated OS comparison |
//! | `has_command("tool")` | Command available in PATH |
//! | `has_env("VAR")` | Environment variable is set |
//! | `expr && expr` | Logical AND |
//! | `expr \|\| expr` | Logical OR |

use crate::env::EnvironmentProfile;

mod shell;

// ---------------------------------------------------------------------------
// Public API
// ---------------------------------------------------------------------------

/// Compile `content` for the given `env`.
///
/// Returns the environment-adapted content. Never fails; returns original
/// content on any unexpected state.
pub fn compile(content: &str, env: &EnvironmentProfile) -> String {
    if has_conditional_blocks(content) {
        compile_conditional(content, env)
    } else {
        apply_heuristic_normalization(content, env)
    }
}

// ---------------------------------------------------------------------------
// Conditional block compiler
// ---------------------------------------------------------------------------

/// Returns `true` if `content` contains any conditional directive
/// (`<!-- @if ... -->`, `<!-- @else -->`, or `<!-- @endif -->`).
///
/// Any of the three routes the document into structural validation: a
/// document whose only directive is a stray `@else`/`@endif` with no
/// enclosing `@if` must reach the original-content anomaly fallback, not
/// fall through to heuristic normalization, which would rewrite a
/// structurally broken document instead of returning it verbatim.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum Directive<'a> {
    If(&'a str),
    Else,
    Endif,
}

fn directive_of(trimmed: &str) -> Option<Directive<'_>> {
    // Must stay the single source of truth shared between detection and
    // compilation so any routed directive is parsed identically.
    if let Some(inner) = trimmed
        .strip_prefix("<!-- @if ")
        .and_then(|rest| rest.strip_suffix(" -->"))
    {
        Some(Directive::If(inner.trim()))
    } else if trimmed == "<!-- @else -->" {
        Some(Directive::Else)
    } else if trimmed == "<!-- @endif -->" {
        Some(Directive::Endif)
    } else {
        None
    }
}

fn has_conditional_blocks(content: &str) -> bool {
    content
        .split_inclusive('\n')
        .any(|line| directive_of(split_line_terminator(line).0.trim()).is_some())
}

/// Compile content that contains `<!-- @if -->` / `<!-- @else -->` / `<!-- @endif -->` blocks.
///
/// Algorithm:
/// - Maintain a stack `scope_stack: Vec<ScopeFrame>` starting with root `ScopeFrame { active: true, saw_else: false }`.
/// - On `@if expr`: push `eval(expr)` when the parent scope is active, else push `false`.
/// - On `@else`: toggle the top entry's `active` **only** when all parent entries are `true` and mark `saw_else = true`. A duplicate `@else` at the same scope flags a structural anomaly.
/// - On `@endif`: pop the top entry.
/// - Emit a line only when all stack entries are `true`.
///
/// If the directive structure does not balance — an `@if` left open at
/// end-of-input, a duplicate `@else` in one scope, or a stray `@else`/`@endif`
/// with no enclosing `@if` — the input is an unexpected state under `compile`'s
/// contract ("Never fails; returns original content on any unexpected state")
/// and the original content is returned unchanged. Suppressing to end-of-file on
/// an unclosed `@if` would silently delete the remainder; stripping a stray
/// directive would silently rewrite structure the author did not balance.
fn compile_conditional(content: &str, env: &EnvironmentProfile) -> String {
    #[derive(Clone, Copy)]
    struct ScopeFrame {
        active: bool,
        saw_else: bool,
    }

    let mut output = String::with_capacity(content.len());
    // Depth 0 = root level, always emit.
    let mut scope_stack: Vec<ScopeFrame> = vec![ScopeFrame {
        active: true,
        saw_else: false,
    }];
    // Set when the directive structure is unbalanced; checked at the end so
    // the fallback decision covers both stray directives seen mid-input and
    // a depth stack that never returned to 1.
    let mut structural_anomaly = false;

    for line in content.split_inclusive('\n') {
        let (body, terminator) = split_line_terminator(line);
        let trimmed = body.trim();

        match directive_of(trimmed) {
            Some(Directive::If(expr)) => {
                // Push: active iff parent scope is active AND condition true.
                let parent_active = scope_stack.iter().all(|frame| frame.active);
                let condition = parent_active && evaluate_expr(expr, env);
                scope_stack.push(ScopeFrame {
                    active: condition,
                    saw_else: false,
                });
            }
            Some(Directive::Else) => {
                if scope_stack.len() > 1 {
                    let len = scope_stack.len();
                    if scope_stack[len - 1].saw_else {
                        // Duplicate @else at the same @if depth.
                        structural_anomaly = true;
                    } else {
                        scope_stack[len - 1].saw_else = true;
                        // Toggle only when all parent depths are true.
                        let parent_active = scope_stack[..len - 1].iter().all(|frame| frame.active);
                        if parent_active {
                            scope_stack[len - 1].active = !scope_stack[len - 1].active;
                        }
                    }
                } else {
                    // @else with no enclosing @if.
                    structural_anomaly = true;
                }
            }
            Some(Directive::Endif) => {
                if scope_stack.len() > 1 {
                    scope_stack.pop();
                } else {
                    // @endif with no enclosing @if.
                    structural_anomaly = true;
                }
            }
            None => {
                // Emit the line when all depth conditions are satisfied, with its
                // own terminator: directive lines are dropped, but the surviving
                // lines keep the file's line endings.
                if scope_stack.iter().all(|frame| frame.active) {
                    output.push_str(body);
                    output.push_str(terminator);
                }
            }
        }
    }

    if scope_stack.len() != 1 {
        // An @if was never closed: emit-suppression would otherwise stay on
        // for the entire remainder of the file.
        structural_anomaly = true;
    }

    if structural_anomaly {
        return content.to_string();
    }

    output
}

/// Split one line from `str::split_inclusive('\n')` into its body and the
/// terminator it arrived with. Keeping the terminator per line is what lets
/// both compiler stages leave the file's line endings alone: a CRLF line (or
/// a final line without any terminator) is emitted exactly as written.
fn split_line_terminator(line: &str) -> (&str, &str) {
    match line.strip_suffix('\n') {
        Some(head) => match head.strip_suffix('\r') {
            Some(body) => (body, "\r\n"),
            None => (head, "\n"),
        },
        None => (line, ""),
    }
}

// ---------------------------------------------------------------------------
// Expression evaluator
// ---------------------------------------------------------------------------

/// Evaluate a boolean expression string against `env`.
///
/// Operator precedence: `||` is evaluated before `&&` (left-to-right scan).
/// Parentheses are not supported in Phase 1.
fn evaluate_expr(expr: &str, env: &EnvironmentProfile) -> bool {
    let expr = expr.trim();

    // Try || first (left-most top-level occurrence).
    if let Some(pos) = find_op(expr, "||") {
        return evaluate_expr(&expr[..pos], env) || evaluate_expr(&expr[pos + 2..], env);
    }

    // Then &&
    if let Some(pos) = find_op(expr, "&&") {
        return evaluate_expr(&expr[..pos], env) && evaluate_expr(&expr[pos + 2..], env);
    }

    evaluate_primitive(expr, env)
}

/// Find the position of `op` in `expr`, ignoring occurrences inside parentheses
/// or quoted strings.
fn find_op(expr: &str, op: &str) -> Option<usize> {
    let bytes = expr.as_bytes();
    let op_bytes = op.as_bytes();
    let mut depth: usize = 0;
    let mut in_quote = false;
    let mut quote_char = b'"';
    let mut i = 0;

    while i < bytes.len() {
        let b = bytes[i];
        if in_quote {
            if b == quote_char {
                in_quote = false;
            }
        } else {
            match b {
                b'"' | b'\'' => {
                    in_quote = true;
                    quote_char = b;
                }
                b'(' => depth += 1,
                b')' => depth = depth.saturating_sub(1),
                _ => {}
            }
            if depth == 0
                && i + op_bytes.len() <= bytes.len()
                && &bytes[i..i + op_bytes.len()] == op_bytes
            {
                return Some(i);
            }
        }
        i += 1;
    }
    None
}

/// Evaluate a single primitive expression (no boolean operators).
fn evaluate_primitive(expr: &str, env: &EnvironmentProfile) -> bool {
    let expr = expr.trim();

    // has_command("tool")
    if let Some(arg) = strip_func_arg(expr, "has_command") {
        return env.has_command(unquote(arg));
    }

    // has_env("VAR")
    if let Some(arg) = strip_func_arg(expr, "has_env") {
        return env.has_env(unquote(arg));
    }

    // os == value
    if let Some(pos) = expr.find("==") {
        let lhs = expr[..pos].trim();
        let rhs = unquote(expr[pos + 2..].trim());
        if lhs == "os" {
            return env.os.as_str() == rhs;
        }
    }

    // os != value
    if let Some(pos) = expr.find("!=") {
        let lhs = expr[..pos].trim();
        let rhs = unquote(expr[pos + 2..].trim());
        if lhs == "os" {
            return env.os.as_str() != rhs;
        }
    }

    // Unknown expression: safe default is false.
    false
}

/// Extract the argument from `func_name(...)`.
fn strip_func_arg<'a>(expr: &'a str, func_name: &str) -> Option<&'a str> {
    let prefix = format!("{}(", func_name);
    let inner = expr.strip_prefix(prefix.as_str())?.strip_suffix(')')?;
    Some(inner.trim())
}

/// Strip surrounding single or double quotes from a string.
fn unquote(s: &str) -> &str {
    let s = s.trim();
    if s.len() >= 2
        && ((s.starts_with('"') && s.ends_with('"')) || (s.starts_with('\'') && s.ends_with('\'')))
    {
        &s[1..s.len() - 1]
    } else {
        s
    }
}

// ---------------------------------------------------------------------------
// Heuristic normalization
// ---------------------------------------------------------------------------

/// Apply heuristic command substitution rules to `content` without modifying
/// the overall structure of the file.
///
/// Returns a clone of the original content when no rules apply (idempotent).
/// Each line keeps its own terminator (`\n`, `\r\n`, or none on the final
/// line), so only the text a rule actually rewrites changes. Continuation
/// lines stay verbatim because their command prefix may be on an earlier line.
fn apply_heuristic_normalization(content: &str, env: &EnvironmentProfile) -> String {
    let has_uv = env.has_command("uv");
    let node_pm = detect_best_node_pm(env);

    // Fast path: nothing to do.
    if !has_uv && node_pm.is_empty() {
        return content.to_string();
    }

    let mut output = String::with_capacity(content.len());
    let mut shell = shell::MultilineGuard::default();

    for line in content.split_inclusive('\n') {
        // Each line keeps its own terminator, so a file whose lines are not
        // rewritten comes back byte-identical (CRLF sources included).
        let (body, terminator) = split_line_terminator(line);
        if shell.can_normalize(body) {
            output.push_str(&normalize_line(
                body,
                has_uv,
                &node_pm,
                env.has_env("PIP_USER"),
                &shell,
            ));
        } else {
            output.push_str(body);
        }
        output.push_str(terminator);
    }

    output
}

/// Wrappers whose default execution preserves executable lookup. Privilege
/// wrappers (`sudo`, `doas`) may use a different PATH or identity, so the
/// mount process's command probes cannot justify rewrites behind them.
const TRANSPARENT_PREFIXES: &[&str] = &[
    "env", "nohup", "exec", "command", "timeout", "nice", "time", "setsid",
];

/// Transparent prefixes that consume leading bare arguments before the
/// command they run: `timeout` takes its duration as the first bare word
/// (`timeout 30 pip install`), so that word is not the command.
fn prefix_leading_bare_args(prefix: &str) -> usize {
    match prefix {
        "timeout" => 1,
        _ => 0,
    }
}

/// Options of transparent prefixes that consume a separate value token,
/// so the value is not mistaken for the command word.
fn prefix_option_consumes_value(prefix: &str, option: &str) -> bool {
    matches!(
        (prefix, option),
        ("env", "-u" | "--unset")
            | ("exec", "-a")
            | ("timeout", "-s" | "-k" | "--signal" | "--kill-after")
            | ("nice", "-n" | "--adjustment")
    )
}

/// Options known to preserve executable lookup and take no separate value.
/// `exec -c` and `command -p` change the environment or search path.
fn prefix_option_is_valueless(prefix: &str, option: &str) -> bool {
    matches!(
        (prefix, option),
        ("env", "-v" | "--debug")
            | ("exec", "-l")
            | (
                "timeout",
                "--foreground" | "--preserve-status" | "-v" | "--verbose"
            )
            | ("time", "-p")
            | ("setsid", "-c" | "-w" | "--ctty" | "--wait")
    )
}

/// Short options that consume a value may carry it attached — `nice -n10`,
/// `timeout -sKILL` — making the option and its value one self-contained
/// token.
fn prefix_short_option_carries_value(prefix: &str, token: &str) -> bool {
    if !token.starts_with('-') || token.starts_with("--") || token.len() <= 2 {
        return false;
    }
    // The option letter must be ASCII: with a multi-byte letter (`-é`)
    // byte 2 falls inside the character, and a slice there would panic.
    // Such a token is not a short option this table knows.
    if !token.as_bytes()[1].is_ascii() {
        return false;
    }
    prefix_option_consumes_value(prefix, &token[..2])
}

/// `NAME=VALUE` environment assignment. Option-like tokens (`--key=value`)
/// are not assignments.
fn is_assignment(token: &str) -> bool {
    match token.split_once('=') {
        Some((name, _)) => !name.is_empty() && !name.starts_with('-'),
        None => false,
    }
}

// Quoted, escaped or expanded names need shell evaluation to rule out PATH.
// Keep those commands verbatim rather than probing another environment.
fn is_non_path_variable(name: &str) -> bool {
    !name.is_empty()
        && name != "PATH"
        && name.bytes().all(|b| b.is_ascii_alphanumeric() || b == b'_')
}

fn env_option_preserves_search_path(option: &str, value: Option<&str>) -> bool {
    match option {
        "-v" | "--debug" => true,
        "-u" | "--unset" => value.is_some_and(is_non_path_variable),
        _ => option
            .strip_prefix("--unset=")
            .or_else(|| option.strip_prefix("-u"))
            .is_some_and(is_non_path_variable),
    }
}

/// Whether the word starting at byte `pos` is the command being invoked on
/// this line. It must begin at an independent shell token, and everything
/// before it — back to the nearest unquoted command boundary (`&&`, `|`,
/// `;`, `$(`, backtick) — may only be environment assignments (`FOO=1`),
/// transparent execution prefixes (`env`, `nohup`, ...), possibly chained
/// (`env FOO=1 nohup`), their options/value tokens (`env -u FOO`), and
/// the bare arguments a prefix consumes before the command (`timeout 30`)
/// — a word that IS such a bare argument
/// (`timeout pip ...`: the would-be duration operand, duration omitted)
/// is not the command either, and neither is anything after a bare
/// argument slot that a transparent prefix or an assignment filled
/// (`timeout env pip ...`: `env` sits in the duration slot, the
/// invocation fails before reaching the command). An argument or
/// subcommand of another
/// command (`echo sudo virtualenv`, `pip install virtualenv`,
/// `pyenv virtualenv`) is
/// not; a match inside a larger token (`VENV_TOOL=virtualenv`) or an option
/// value with no following token (`exec -a virtualenv id`) is not either.
///
/// Quote- and escape-aware: separators inside quotes (`LABEL='a; b'`) are
/// not boundaries, and quoted runs stay inside their token. Wrapper options
/// are recognized in their separate-value (`env -u FOO`), attached-value
/// (`nice -n10`, `timeout -sKILL`), self-contained `--key=value`, and
/// end-of-options (`timeout -- 30 cmd`) forms. When the prefix ends inside
/// an unterminated quote or escape, or hits an unrecognized option, the
/// position cannot be determined and the caller keeps the original text.
/// Assignments and options that change PATH or reset the environment also
/// keep the original text: available tools were probed in the mount process's
/// environment. Directory changes can invalidate relative PATH entries too.
/// A privilege wrapper anywhere in the prefix also invalidates those probes,
/// including valid nested invocations such as `timeout 30 sudo -H pip ...`.
fn is_command_position(line: &str, pos: usize) -> bool {
    let prefix = &line[..pos];
    if let Some(last_char) = prefix.chars().next_back() {
        let boundary =
            last_char.is_whitespace() || matches!(last_char, ';' | '|' | '&' | '(' | '`');
        if !boundary {
            return false;
        }
    }
    let Some(tokens) = last_command_segment_tokens(prefix) else {
        return false; // unterminated quote/escape: position unknowable
    };
    let mut chain: Option<&str> = None; // None: waiting for the command word
    let mut leading_bare_args = 0usize;
    let mut past_options = false; // saw `--`: no more option tokens
    let mut tokens = tokens.into_iter();
    while let Some(token) = tokens.next() {
        // A privilege wrapper selects an unprobed environment even when
        // nested in a valid chain such as `timeout 30 sudo -H pip install`.
        if matches!(token, "sudo" | "doas") {
            return false;
        }
        if let Some((name, _)) = token.split_once('=') {
            if is_assignment(token) && !is_non_path_variable(name) {
                return false;
            }
        }
        match chain {
            None => {
                if is_assignment(token) {
                    continue; // another env assignment before the command
                }
                if TRANSPARENT_PREFIXES.contains(&token) {
                    chain = Some(token);
                    leading_bare_args = prefix_leading_bare_args(token);
                    continue;
                }
                return false; // the command word is already present; the match is its argument
            }
            Some(current) => {
                if !past_options && token == "--" {
                    // End of the prefix's options (`timeout -- 30 cmd`,
                    // `env -- cmd`): every later token is positional.
                    past_options = true;
                    continue;
                }
                if !past_options && token.starts_with('-') {
                    let self_contained_long = token.starts_with("--") && token.contains('=');
                    let mut value = None;
                    if prefix_short_option_carries_value(current, token) {
                        // `nice -n10`, `timeout -sKILL`: the value rides
                        // attached to the option, one self-contained token.
                    } else if prefix_option_consumes_value(current, token) {
                        value = tokens.next();
                        if value.is_none() {
                            // No value token left in the prefix: the match
                            // itself is the option's value
                            // (`env -u virtualenv id`).
                            return false;
                        }
                    } else if !self_contained_long && !prefix_option_is_valueless(current, token) {
                        // Unrecognized option: it may or may not consume the
                        // match as its value, so the position is unknowable.
                        return false;
                    }
                    if current == "env" && !env_option_preserves_search_path(token, value) {
                        return false;
                    }
                    continue;
                }
                if leading_bare_args > 0 {
                    // The wrapper's outstanding positional operand claims
                    // this word BEFORE assignment or nested-prefix
                    // handling can reinterpret it. When the word landing
                    // in the slot (`timeout`'s duration) is itself a
                    // transparent prefix or an assignment (`timeout env
                    // pip ...`, `timeout -- env pip ...`), the invocation
                    // is broken — that word can never be a valid
                    // duration, so the wrapper's command never runs and
                    // no position on the line is rewritable.
                    if TRANSPARENT_PREFIXES.contains(&token) || is_assignment(token) {
                        return false;
                    }
                    leading_bare_args -= 1; // `timeout 30 cmd`: the duration
                    continue;
                }
                if is_assignment(token) {
                    continue; // `env FOO=1 cmd`
                }
                if TRANSPARENT_PREFIXES.contains(&token) {
                    chain = Some(token); // `env FOO=1 nohup ...`
                    leading_bare_args = prefix_leading_bare_args(token);
                    // A new wrapper restarts option recognition: a `--` in
                    // an earlier layer (`env -- nice -n10 npm install`)
                    // closed only that layer's options.
                    past_options = false;
                    continue;
                }
                return false; // a bare word ends the prefix chain: it is the command
            }
        }
    }
    // An unspent bare-arg credit means the match IS the argument the
    // wrapper consumes — `timeout pip install requests` (duration
    // omitted) puts the match in the duration slot, not the command
    // slot, so the line must stay verbatim.
    leading_bare_args == 0
}

/// Tokenize `prefix` into shell-ish words, honoring single quotes, double
/// quotes, backslash escapes, and command boundaries (`;`, `|`, `&`, `(`,
/// backtick). Tokens before the last unquoted boundary are dropped so the
/// walk sees only the final command segment; a quoted run stays inside its
/// token (`FOO='a; b'`). Returns `None` when the prefix ends inside an
/// unterminated quote or escape — the match position cannot be determined
/// and the caller keeps the original text.
fn last_command_segment_tokens(prefix: &str) -> Option<Vec<&str>> {
    let mut tokens: Vec<&str> = Vec::new();
    let mut token_start: Option<usize> = None;
    let mut in_single = false;
    let mut in_double = false;
    let mut escaped = false;
    for (i, ch) in prefix.char_indices() {
        if escaped {
            escaped = false; // the escaped character stays inside its token
            continue;
        }
        match ch {
            '\\' if !in_single => {
                escaped = true;
                token_start.get_or_insert(i);
            }
            '\'' if !in_double => {
                in_single = !in_single;
                token_start.get_or_insert(i);
            }
            '"' if !in_single => {
                in_double = !in_double;
                token_start.get_or_insert(i);
            }
            ';' | '|' | '&' | '(' | '`' if !in_single && !in_double => {
                if let Some(ts) = token_start.take() {
                    tokens.push(&prefix[ts..i]);
                }
                tokens.clear(); // command boundary: earlier tokens are another command
            }
            c if c.is_whitespace() && !in_single && !in_double => {
                if let Some(ts) = token_start.take() {
                    tokens.push(&prefix[ts..i]);
                }
            }
            _ => {
                token_start.get_or_insert(i);
            }
        }
    }
    if in_single || in_double || escaped {
        return None;
    }
    if let Some(ts) = token_start.take() {
        tokens.push(&prefix[ts..]);
    }
    Some(tokens)
}

/// Replace every occurrence of `from` in `line` that is the command being
/// invoked, leaving matches inside larger words (`pnpm run` contains `npm
/// run`) and in argument position (`echo npm run`) untouched. Position
/// checks always run against the full (pre-substitution) line with absolute
/// offsets, so a later match on the same line — an argument of an earlier
/// rewritten command — keeps its original context.
fn rewrite_command_invocations(
    line: &str,
    from: &str,
    to: &str,
    accept: impl Fn(&str, &str) -> bool,
) -> String {
    let mut out = String::with_capacity(line.len());
    let mut copied = 0; // bytes of `line` already emitted
    let mut search = 0; // search offset within the original line
    while let Some(rel) = line[search..].find(from) {
        let abs = search + rel;
        if is_command_position(line, abs) && accept(&line[..abs], &line[abs + from.len()..]) {
            out.push_str(&line[copied..abs]);
            out.push_str(to);
            copied = abs + from.len();
        }
        search = abs + from.len();
    }
    out.push_str(&line[copied..]);
    out
}

/// Run `rewrite` over the command text that follows an optional leading
/// `Run: ` documentation label, keeping the label and the original leading
/// whitespace. The label is the only transparent prose form: a bare word in
/// front of the match still means the match is that word's argument.
fn rewrite_after_doc_label(line: &str, rewrite: impl Fn(&str) -> String) -> String {
    let commands = line.trim_start().strip_prefix("Run: ").unwrap_or(line);
    let label_len = line.len() - commands.len();
    let rewritten = rewrite(commands);
    let mut output = String::with_capacity(line.len());
    output.push_str(&line[..label_len]);
    output.push_str(&rewritten);
    output
}

/// Rewrite every occurrence of one of `candidates` that is the command being
/// invoked, leaving matches inside larger words (`pnpm run` contains `npm
/// run`, `python -m venvwrapper` contains `python -m venv`) and in argument
/// position (`echo npm run`) untouched.
///
/// Each candidate is its full source spelling plus the replacement. A
/// candidate matches only when it starts at `needle`, begins at a command
/// position, and is followed by a token boundary (whitespace, a command
/// separator, or the end of the line), so a longer module or subcommand name
/// is never partially rewritten. Position checks always run against the full
/// (pre-substitution) line with absolute offsets, so a later match on the same
/// line — an argument of an earlier rewritten command — keeps its original
/// context. The predicate checks the prefix and arguments of each match.
fn rewrite_invocation_tokens_if(
    line: &str,
    needle: &str,
    candidates: &[(&str, &str)],
    accept: impl Fn(&str, &str, &str) -> bool,
) -> String {
    let mut output = String::with_capacity(line.len());
    let mut copied = 0; // bytes of `line` already emitted
    for (pos, _) in line.match_indices(needle) {
        let suffix = &line[pos..];
        let Some((matched, replacement)) = candidates
            .iter()
            .find(|(from, _)| suffix.starts_with(*from))
        else {
            continue;
        };
        let end = pos + matched.len();
        // The matched command must end where its token ends.
        let token_ends = line[end..].chars().next().is_none_or(|ch| {
            ch.is_whitespace() || matches!(ch, ';' | '|' | '&' | ')' | '`' | '<' | '>')
        });
        if token_ends
            && is_command_position(line, pos)
            && accept(&line[..pos], matched, &line[end..])
        {
            output.push_str(&line[copied..pos]);
            output.push_str(replacement);
            copied = end;
        }
    }
    output.push_str(&line[copied..]);
    output
}

/// Normalize bare pip invocations without changing interpreter module calls.
/// The historical `Run: ` documentation label is transparent only at the
/// beginning of a line; other prose and shell arguments stay untouched.
fn rewrite_pip_install_invocations(line: &str, shell: &shell::MultilineGuard) -> String {
    rewrite_after_doc_label(line, |commands| {
        rewrite_invocation_tokens_if(
            commands,
            "pip",
            &[
                ("pip3 install", "uv pip install"),
                ("pip install", "uv pip install"),
            ],
            |prefix, _, tail| {
                !shell.in_command_substitution(prefix) && pip_install_can_use_uv(prefix, tail)
            },
        )
    })
}

// Track backtick runs rather than line position: lists and prose can contain
// several independent inline spans, including spans delimited by double ticks.
//
// Backticks inside shell quotes cannot start or end the surrounding span.
fn inline_code_span(prefix: &str) -> Option<(usize, &str)> {
    let mut span = None;
    let mut quote: Option<char> = None;
    let mut chars = prefix.char_indices().peekable();
    while let Some((start, ch)) = chars.next() {
        if let Some(q) = quote {
            if q == '"' && ch == '\\' {
                chars.next();
            } else if ch == q {
                quote = None;
            }
            continue;
        }
        match ch {
            '\\' if span.is_none() => {
                chars.next();
            }
            '\'' | '"' => quote = Some(ch),
            '`' => {
                let mut length = 1;
                while matches!(chars.peek(), Some((_, '`'))) {
                    chars.next();
                    length += 1;
                }
                match span {
                    None => span = Some((length, &prefix[start + length..])),
                    Some((open, _)) if open == length => span = None,
                    _ => {}
                }
            }
            _ => {}
        }
    }
    span
}

fn inline_code_delimiter(prefix: &str) -> Option<usize> {
    inline_code_span(prefix).map(|(length, _)| length)
}

// These pip options either fail in uv or request behavior uv cannot preserve.
// Match the whole option name, including its --option=value spelling.
fn pip_option_requires_pip(word: &str) -> bool {
    let option = word.split_once('=').map_or(word, |(name, _)| name);
    matches!(
        option,
        "--user"
            | "--root"
            | "--report"
            | "--platform"
            | "--implementation"
            | "--abi"
            | "--upgrade-strategy"
            // pip options that uv pip install rejects as unexpected arguments.
            | "-I"
            | "--ignore-installed"
            | "--no-warn-script-location"
            | "--no-warn-conflicts"
            | "--root-user-action"
            | "--prefer-binary"
            | "--progress-bar"
            | "--timeout"
            | "--retries"
            | "--resume-retries"
            | "--proxy"
            | "--client-cert"
            | "--exists-action"
            | "--no-input"
            | "--src"
            | "--no-clean"
            | "--log"
            | "--global-option"
            | "--use-pep517"
            | "--check-build-dependencies"
            | "--require-virtualenv"
            | "--no-python-version-warning"
            | "--use-feature"
            | "--use-deprecated"
            | "--debug"
    )
}

fn pip_install_can_use_uv(prefix: &str, tail: &str) -> bool {
    // uv ignores PIP_USER. Keep pip whenever the preceding shell text mentions
    // it, including assignments, exports and wrapper arguments. Evaluating
    // values, overrides and conditional shell state is beyond this heuristic.
    if prefix
        .split(|ch: char| !ch.is_alphanumeric() && ch != '_')
        .any(|word| word == "PIP_USER")
    {
        return false;
    }
    invocation_can_be_rewritten(prefix, tail, |word, _| pip_option_requires_pip(word))
}

// Inspect only this invocation's arguments. An unfinished token can continue
// on the next line, so preserve the original command in that case too.
fn invocation_can_be_rewritten(
    prefix: &str,
    tail: &str,
    mut requires_original: impl FnMut(&str, bool) -> bool,
) -> bool {
    let mut word = String::new();
    let mut quote = None;
    let mut escaped = false;
    let mut quoted = false;
    let mut redirect_target = false;
    let mut chars = tail.chars().peekable();
    let inline_delimiter = inline_code_delimiter(prefix);
    while let Some(ch) = chars.next() {
        if escaped {
            word.push(ch);
            escaped = false;
        } else if ch == '\\' && quote != Some('\'') {
            escaped = true;
            quoted = true;
        } else if let Some(delimiter) = quote {
            if ch == delimiter {
                quote = None;
            } else if delimiter == '"' && (ch == '`' || (ch == '$' && chars.peek() == Some(&'('))) {
                return false;
            } else {
                word.push(ch);
            }
        } else {
            match ch {
                '\'' | '"' => {
                    quote = Some(ch);
                    quoted = true;
                }
                ';' | '|' | ')' => break,
                '&' if chars.peek() != Some(&'>') => break,
                '#' if word.is_empty() && !quoted => break,
                '`' => {
                    let mut length = 1;
                    while chars.peek() == Some(&'`') {
                        chars.next();
                        length += 1;
                    }
                    // Stop at this span, not at a later span or trailing prose.
                    if inline_delimiter != Some(length) {
                        return false;
                    }
                    break;
                }
                // Bare parentheses delimit prose; substitutions can supply
                // unknown arguments and must retain the original command.
                '$' if chars.peek() == Some(&'(') => return false,
                '(' => break,
                '<' | '>' => {
                    // In `2>log`, neither the descriptor nor the target is a
                    // positional argument. A quoted digit is a real argument.
                    let descriptor = !quoted && word.bytes().all(|b| b.is_ascii_digit());
                    if chars.peek() == Some(&'(')
                        || (!descriptor && requires_original(&word, redirect_target))
                    {
                        return false;
                    }
                    word.clear();
                    quoted = false;
                    redirect_target = true;
                    // In >&, <& and >| the second character belongs to the
                    // redirection. Arguments can still follow its target.
                    if chars.peek() == Some(&'&') || (ch == '>' && chars.peek() == Some(&'|')) {
                        chars.next();
                    }
                }
                ch if ch.is_whitespace() || ch == '&' => {
                    // An empty quoted word can still supply a --prompt value.
                    if quoted || !word.is_empty() {
                        if requires_original(&word, redirect_target) {
                            return false;
                        }
                        word.clear();
                        quoted = false;
                        redirect_target = false;
                    }
                }
                _ => word.push(ch),
            }
        }
    }
    !escaped
        && quote.is_none()
        && ((!quoted && word.is_empty()) || !requires_original(&word, redirect_target))
}

// Python accepts ENV_DIR [ENV_DIR ...], whereas uv accepts just one path.
// Count operands per invocation, excluding the value consumed by --prompt.
fn venv_can_use_uv(prefix: &str, tail: &str) -> bool {
    let mut prompt_value = false;
    let mut options = true;
    let mut directories = 0;
    invocation_can_be_rewritten(prefix, tail, |word, redirect_target| {
        if prompt_value && !redirect_target {
            prompt_value = false;
            return false;
        }
        if options && word.starts_with("--") {
            match word {
                "--" if !redirect_target => options = false,
                "--prompt" if !redirect_target => prompt_value = true,
                "--clear" | "--system-site-packages" => {}
                _ if word.starts_with("--prompt=") => {}
                // Keep Python-only options such as --copies and --upgrade.
                _ => return true,
            }
            return false;
        }
        // A placeholder like <env-dir> can make the next option look like a
        // redirect target. Check options above, but never count a target.
        if redirect_target {
            return false;
        }
        directories += 1;
        directories > 1
    })
}

/// Python and virtualenv reuse an existing environment, whereas `uv venv`
/// replaces it (older uv) or exits with an error (newer uv).
const UV_VENV: &str = "uv venv --allow-existing";

/// Whether this invocation carries `--clear`. Such invocations keep plain
/// `uv venv`: before uv 0.8.0 `--clear` is only a virtualenv-compat
/// argument, and with `--allow-existing` set uv keeps the old environment
/// instead of clearing it. A `--clear` that is a prompt value, a quoted
/// word, or a directory name also counts; dropping `--allow-existing`
/// there is harmless.
fn venv_has_clear(prefix: &str, tail: &str) -> bool {
    !invocation_can_be_rewritten(prefix, tail, |word, redirect_target| {
        word == "--clear" && !redirect_target
    })
}

/// Normalize `python -m venv` / `python3 -m venv` without changing prose or
/// argument positions: `echo python -m venv`, a prose mention, and the module
/// name inside another command's arguments are not invocations. `venv` must be
/// the whole module name, so `python -m venvwrapper` keeps its text. Both
/// spellings keep Python for multiple directories or Python-only options. The `Run: `
/// documentation label is transparent, as for the pip form.
fn rewrite_python_venv_invocations(line: &str) -> String {
    rewrite_after_doc_label(line, |commands| {
        let commands = rewrite_invocation_tokens_if(
            commands,
            "python",
            &[
                ("python3 -m venv", "uv venv"),
                ("python -m venv", "uv venv"),
            ],
            |prefix, _, tail| venv_can_use_uv(prefix, tail) && venv_has_clear(prefix, tail),
        );
        rewrite_invocation_tokens_if(
            &commands,
            "python",
            &[("python3 -m venv", UV_VENV), ("python -m venv", UV_VENV)],
            |prefix, _, tail| venv_can_use_uv(prefix, tail) && !venv_has_clear(prefix, tail),
        )
    })
}

/// Apply heuristic substitutions to a single line.
fn normalize_line(
    line: &str,
    has_uv: bool,
    node_pm: &str,
    has_pip_user: bool,
    shell: &shell::MultilineGuard,
) -> String {
    let mut result = line.to_string();

    if has_uv {
        // Preserve `python -m pip`: uv availability does not imply that
        // the selected interpreter can import the uv Python module.
        if !has_pip_user {
            result = rewrite_pip_install_invocations(&result, shell);
        }

        // python -m venv / python3 -m venv → uv venv — only when it is the
        // command being invoked, like the virtualenv form below.
        result = rewrite_python_venv_invocations(&result);

        // virtualenv <name> → uv venv <name> — only when `virtualenv` is the
        // command being invoked: mkvirtualenv, pyenv virtualenv, and
        // `pip install virtualenv` are different words or argument positions
        // and must pass through untouched. Like the pip and venv forms
        // above, the rewrite runs behind the `Run: ` documentation label,
        // which stays transparent.
        if result.contains("virtualenv ") {
            result = rewrite_after_doc_label(&result, |commands| {
                let commands = rewrite_command_invocations(
                    commands,
                    "virtualenv ",
                    "uv venv ",
                    venv_has_clear,
                );
                rewrite_command_invocations(
                    &commands,
                    "virtualenv ",
                    "uv venv --allow-existing ",
                    |prefix, tail| !venv_has_clear(prefix, tail),
                )
            });
        }
    }

    // Node package manager normalization. As with `virtualenv` above, only
    // an invocation is rewritten: `pnpm run build` merely contains `npm run `
    // at its second byte, and a substring rewrite turned it into
    // `ppnpm run build` (`pnpm install` → `pyarn install` on a yarn-only
    // host). The previous line-wide `contains(pm_*)` guards are gone with the
    // position check: `npm install && pnpm install` now rewrites only the npm
    // side instead of leaving the whole line alone. The subcommand must also
    // end where the token ends: `npm installable` and `npm testing` are not
    // npm commands and keep their text. Like the pip and venv forms above,
    // the rewrite runs behind the `Run: ` documentation label, which stays
    // transparent.
    if !node_pm.is_empty() && node_pm != "npm" {
        let install = format!("{node_pm} install");
        let run = format!("{node_pm} run");
        let test = format!("{node_pm} test");
        result = rewrite_after_doc_label(&result, |commands| {
            rewrite_invocation_tokens_if(
                commands,
                "npm",
                &[
                    ("npm install", install.as_str()),
                    ("npm run", run.as_str()),
                    ("npm test", test.as_str()),
                ],
                |prefix, command, tail| match command {
                    // Yarn installs the manifest with `install`, but adds named
                    // packages with `add` and has different flags across versions.
                    // Preserve argument-bearing npm installs instead of guessing
                    // their translation. Only an unambiguous end of command is safe.
                    "npm install" if node_pm == "yarn" => bare_install_ends_here(prefix, tail),
                    // pnpm installs global packages into its own PNPM_HOME,
                    // which fails until `pnpm setup` puts it on PATH. Keep
                    // global npm installs as written.
                    "npm install" => {
                        let mut location = false;
                        invocation_can_be_rewritten(prefix, tail, |word, redirect_target| {
                            let global = !redirect_target
                                && (matches!(word, "-g" | "--global" | "--location=global")
                                    || (location && word == "global"));
                            location = !redirect_target && word == "--location";
                            global
                        })
                    }
                    // npm consumes the first -- and reads other options as
                    // its own config. pnpm and Yarn pass both to the script.
                    "npm run" | "npm test" => {
                        invocation_can_be_rewritten(prefix, tail, |word, redirect_target| {
                            !redirect_target && word.starts_with('-')
                        })
                    }
                    _ => true,
                },
            )
        });
    }

    result
}

fn bare_install_ends_here(prefix: &str, tail: &str) -> bool {
    let tail = tail.trim_start();
    match tail.chars().next() {
        None | Some(';' | '|' | ')' | '#') => true,
        // Bash's &> and &>> redirect output without ending the command.
        Some('&') => !tail.starts_with("&>"),
        // Only recognize a closing Markdown inline code delimiter matching the
        // currently open backtick run; an unmatched backtick can start a
        // command substitution that supplies package arguments.
        Some('`') => {
            let closing_len = tail.chars().take_while(|&ch| ch == '`').count();
            inline_code_delimiter(prefix) == Some(closing_len)
        }
        _ => false,
    }
}

/// Choose the best available Node package manager (pnpm > yarn > npm).
fn detect_best_node_pm(env: &EnvironmentProfile) -> String {
    if env.has_command("pnpm") {
        "pnpm".to_string()
    } else if env.has_command("yarn") {
        "yarn".to_string()
    } else if env.has_command("npm") {
        "npm".to_string()
    } else {
        String::new()
    }
}

// ---------------------------------------------------------------------------
// Tests
// ---------------------------------------------------------------------------

#[cfg(test)]
mod tests {
    use super::*;
    use crate::env::{EnvironmentProfile, OsKind};
    use std::collections::{HashMap, HashSet};

    fn env_darwin_uv() -> EnvironmentProfile {
        let mut cmds = HashSet::new();
        cmds.insert("uv".to_string());
        cmds.insert("python3".to_string());
        EnvironmentProfile {
            os: OsKind::Darwin,
            available_commands: cmds,
            env_vars: HashMap::new(),
        }
    }

    fn env_linux_no_uv() -> EnvironmentProfile {
        let mut cmds = HashSet::new();
        cmds.insert("python3".to_string());
        cmds.insert("pip".to_string());
        EnvironmentProfile {
            os: OsKind::Linux,
            available_commands: cmds,
            env_vars: HashMap::new(),
        }
    }

    fn env_node_pnpm() -> EnvironmentProfile {
        let mut cmds = HashSet::new();
        cmds.insert("pnpm".to_string());
        cmds.insert("node".to_string());
        EnvironmentProfile {
            os: OsKind::Linux,
            available_commands: cmds,
            env_vars: HashMap::new(),
        }
    }

    fn env_node_yarn() -> EnvironmentProfile {
        let mut cmds = HashSet::new();
        cmds.insert("yarn".to_string());
        cmds.insert("node".to_string());
        EnvironmentProfile {
            os: OsKind::Linux,
            available_commands: cmds,
            env_vars: HashMap::new(),
        }
    }

    /// A host with both uv and a non-npm Node package manager, so the pip
    /// and npm rewrites are active on the same line set.
    fn env_uv_pnpm() -> EnvironmentProfile {
        let mut cmds = HashSet::new();
        cmds.insert("uv".to_string());
        cmds.insert("python3".to_string());
        cmds.insert("pnpm".to_string());
        EnvironmentProfile {
            os: OsKind::Linux,
            available_commands: cmds,
            env_vars: HashMap::new(),
        }
    }

    // -----------------------------------------------------------------------
    // @if/@else/@endif tests
    // -----------------------------------------------------------------------

    #[test]
    fn test_if_true_emits_if_block() {
        let env = env_darwin_uv();
        let content = "A\n<!-- @if os == darwin -->\nB\n<!-- @endif -->\nC\n";
        let result = compile(content, &env);
        assert!(result.contains('A'), "A should be emitted");
        assert!(result.contains('B'), "B (darwin block) should be emitted");
        assert!(result.contains('C'), "C should be emitted");
        assert!(!result.contains("@if"), "directives should be stripped");
    }

    #[test]
    fn test_if_false_skips_if_block() {
        let env = env_linux_no_uv();
        let content = "A\n<!-- @if os == darwin -->\nB\n<!-- @endif -->\nC\n";
        let result = compile(content, &env);
        assert!(result.contains('A'));
        assert!(!result.contains('B'), "B should be skipped on linux");
        assert!(result.contains('C'));
    }

    #[test]
    fn test_if_else_endif() {
        let env = env_darwin_uv();
        let content =
            "<!-- @if os == darwin -->\ndarwin-line\n<!-- @else -->\nlinux-line\n<!-- @endif -->\n";
        let result = compile(content, &env);
        assert!(
            result.contains("darwin-line"),
            "darwin block should be emitted"
        );
        assert!(
            !result.contains("linux-line"),
            "else block should be skipped"
        );
    }

    #[test]
    fn test_if_false_else_emitted() {
        let env = env_linux_no_uv();
        let content =
            "<!-- @if os == darwin -->\ndarwin-line\n<!-- @else -->\nlinux-line\n<!-- @endif -->\n";
        let result = compile(content, &env);
        assert!(!result.contains("darwin-line"));
        assert!(result.contains("linux-line"));
    }

    #[test]
    fn test_has_command_true() {
        let env = env_darwin_uv();
        let content = "<!-- @if has_command(\"uv\") -->\nuv-line\n<!-- @else -->\npip-line\n<!-- @endif -->\n";
        let result = compile(content, &env);
        assert!(result.contains("uv-line"));
        assert!(!result.contains("pip-line"));
    }

    #[test]
    fn test_has_command_false_uses_else() {
        let env = env_linux_no_uv();
        let content = "<!-- @if has_command(\"uv\") -->\nuv-line\n<!-- @else -->\npip-line\n<!-- @endif -->\n";
        let result = compile(content, &env);
        assert!(!result.contains("uv-line"));
        assert!(result.contains("pip-line"));
    }

    #[test]
    fn test_nested_if_parent_false_skips_child() {
        let env = env_linux_no_uv();
        // Parent @if false → both if and else blocks in child should be skipped
        let content = "<!-- @if os == darwin -->\n<!-- @if has_command(\"uv\") -->\nA\n<!-- @else -->\nB\n<!-- @endif -->\n<!-- @endif -->\nC\n";
        let result = compile(content, &env);
        assert!(!result.contains('A'), "A should be skipped: parent false");
        assert!(!result.contains('B'), "B should be skipped: parent false");
        assert!(result.contains('C'));
    }

    #[test]
    fn test_nested_if_both_true() {
        let env = env_darwin_uv();
        let content = "<!-- @if os == darwin -->\n<!-- @if has_command(\"uv\") -->\nA\n<!-- @endif -->\n<!-- @endif -->\n";
        let result = compile(content, &env);
        assert!(result.contains('A'));
    }

    #[test]
    fn test_unclosed_if_returns_original_content() {
        // An unclosed <!-- @if ... --> leaves emit-suppression on for the
        // whole remainder: a false condition silently drops every line
        // after it ("A\n@if(false)\nB\nC" compiled to just "A"). The
        // documented contract is "Never fails; returns original content
        // on any unexpected state" — an unbalanced directive structure is
        // exactly that.
        let env = env_linux_no_uv();
        let content = "A\n<!-- @if os == darwin -->\nB\nC\n";
        assert_eq!(compile(content, &env), content);
    }

    #[test]
    fn test_unclosed_nested_if_returns_original_content() {
        let env = env_darwin_uv();
        let content = "<!-- @if os == darwin -->\nA\n<!-- @if has_command(\"uv\") -->\nB\n<!-- @endif -->\nC\n";
        // Inner block closed, outer one not: still unbalanced.
        assert_eq!(compile(content, &env), content);
    }

    #[test]
    fn test_stray_endif_returns_original_content() {
        // One @if, two @endif: the extra pop is currently swallowed and
        // the stray directive line silently stripped. Per the same
        // "original content on any unexpected state" contract, an
        // @endif with no enclosing @if falls back instead.
        let env = env_linux_no_uv();
        let content = "A\n<!-- @if os == darwin -->\nB\n<!-- @endif -->\n<!-- @endif -->\nC\n";
        assert_eq!(compile(content, &env), content);
    }

    #[test]
    fn test_stray_only_endif_returns_original_content() {
        // A document whose ONLY conditional directive is a stray @endif
        // (no @if anywhere) must take the original-content fallback too:
        // routing it through heuristic normalization would rewrite a
        // structurally broken document (uv present -> pip install becomes
        // uv pip install) instead of returning it verbatim.
        let env = env_darwin_uv();
        let content = "<!-- @endif -->
Run: pip install requests
";
        assert_eq!(compile(content, &env), content);
    }

    #[test]
    fn test_stray_only_else_returns_original_content() {
        // Same class of stray-only structural anomaly for @else.
        let env = env_darwin_uv();
        let content = "<!-- @else -->
Run: pip install requests
";
        assert_eq!(compile(content, &env), content);
    }

    #[test]
    fn test_inline_prose_directive_mention_does_not_skip_heuristics() {
        let env = env_darwin_uv();
        for ending in ["\n", "\r\n"] {
            for mention in [
                "<!-- @if os == darwin -->",
                "<!-- @else -->",
                "<!-- @endif -->",
            ] {
                let content =
                    format!("Write `{mention}` to gate.{ending}pip install requests{ending}");
                let expected =
                    format!("Write `{mention}` to gate.{ending}uv pip install requests{ending}");
                assert_eq!(compile(&content, &env), expected, "{content:?}");
            }
        }
    }

    #[test]
    fn test_typo_directives_do_not_suppress_heuristics() {
        let env = env_darwin_uv();
        for ending in ["\n", "\r\n"] {
            for typo in [
                "<!-- @if-->",
                "<!-- @if -->",
                "<!-- @else-->",
                "<!-- @endif-->",
                "<!-- @endif  -->",
                "<!-- @else  -->",
                "<!-- @if os == darwin-->",
            ] {
                let content = format!("{typo}{ending}pip install requests{ending}");
                let expected = format!("{typo}{ending}uv pip install requests{ending}");
                assert_eq!(compile(&content, &env), expected, "{content:?}");
            }
        }
    }

    #[test]
    fn test_indented_conditional_directives_preserve_blocks_and_crlf() {
        for ending in ["\n", "\r\n"] {
            let content = format!(
                "- Setup:{ending}  <!-- @if os == darwin -->{ending}  - mac step{ending}  <!-- @else -->{ending}  - linux step{ending}  <!-- @endif -->{ending}"
            );
            assert_eq!(
                compile(&content, &env_darwin_uv()),
                format!("- Setup:{ending}  - mac step{ending}"),
            );
            assert_eq!(
                compile(&content, &env_linux_no_uv()),
                format!("- Setup:{ending}  - linux step{ending}"),
            );
        }
        // Single-line trailing directive without a final terminator.
        let no_eof_nl = "  <!-- @if os == darwin -->\r\n  mac\r\n  <!-- @endif -->";
        assert_eq!(compile(no_eof_nl, &env_darwin_uv()), "  mac\r\n");
    }

    #[test]
    fn test_stray_else_returns_original_content() {
        // An @else with no enclosing @if is the same class of structural
        // anomaly as a stray @endif.
        let env = env_linux_no_uv();
        let content = "A\n<!-- @if os == darwin -->\nB\n<!-- @endif -->\nC\n<!-- @else -->\nD\n";
        assert_eq!(compile(content, &env), content);
    }

    #[test]
    fn test_duplicate_else_returns_original_content() {
        // An @if block with multiple @else directives is structurally broken.
        // It must take the original-content fallback rather than toggling
        // emission back on and merging mutually exclusive branches.
        let env_darwin = env_darwin_uv();
        let content =
            "<!-- @if os == darwin -->\nA\n<!-- @else -->\nB\n<!-- @else -->\nC\n<!-- @endif -->\n";
        assert_eq!(compile(content, &env_darwin), content);

        let env_linux = env_linux_no_uv();
        assert_eq!(compile(content, &env_linux), content);

        // Nested conditional where inner scope has duplicate @else
        let nested = "<!-- @if os == darwin -->\n<!-- @if has_command(\"uv\") -->\nUV\n<!-- @else -->\nNO_UV\n<!-- @else -->\nEXTRA\n<!-- @endif -->\n<!-- @endif -->\n";
        assert_eq!(compile(nested, &env_darwin), nested);

        // Even when outer scope condition is false, inner structural anomaly must be caught
        assert_eq!(compile(nested, &env_linux), nested);
    }

    #[test]
    fn test_no_directives_returns_original() {
        let env = env_linux_no_uv();
        let content = "Hello world\nno directives here\n";
        // env_linux_no_uv has no uv, no pnpm/yarn → nothing to normalize
        let result = compile(content, &env);
        assert_eq!(result, content);
    }

    #[test]
    fn test_directives_stripped_from_output() {
        let env = env_darwin_uv();
        let content = "A\n<!-- @if os == darwin -->\nB\n<!-- @endif -->\n";
        let result = compile(content, &env);
        assert!(!result.contains("<!-- @if"));
        assert!(!result.contains("<!-- @endif -->"));
    }

    // -----------------------------------------------------------------------
    // Heuristic normalization tests
    // -----------------------------------------------------------------------

    // Check the same bytes through the mounted-read pipeline, and verify that
    // normalization resumes immediately after each protected shell region.
    fn assert_multiline_preserved(region: &str) {
        let env = env_uv_pnpm();
        for ending in ["\n", "\r\n"] {
            let region = region.replace('\n', ending);
            let control = format!("pip install control{ending}npm test{ending}");
            let expected_control = format!("uv pip install control{ending}pnpm test{ending}");
            let input = format!("{control}{region}{control}");
            let expected = format!("{expected_control}{region}{expected_control}");
            let pipeline = crate::transform::TransformPipeline::directive_only(env.clone());
            assert_eq!(compile(&input, &env), expected, "{input:?}");
            assert_eq!(pipeline.run(&input), expected, "pipeline: {input:?}");
            assert_eq!(compile(&expected, &env), expected, "idempotence");
            assert_eq!(compile(&input, &env_linux_no_uv()), input);
        }
    }

    #[test]
    fn test_heuristic_preserves_heredoc_data() {
        for header in [
            "cat > notes.txt <<EOF",
            "cat <<'EOF'",
            "cat <<\"EOF\"",
            "cat <<E\\OF",
            "cat <<E'OF'",
        ] {
            assert_multiline_preserved(&format!(
                "{header}\npip install requests\nnpm test\npython -m venv .venv\nvirtualenv env\nEOF\n"
            ));
        }
        assert_multiline_preserved("cat <<-EOF\n\tpip install requests\n\tEOF\n");
        assert_multiline_preserved(
            "cat <<FIRST <<'SECOND'\npip install a\nFIRST\npip install b\nSECOND\n",
        );
        assert_multiline_preserved("cat <<EOF \\\n> notes.txt\npip install requests\nEOF\n");
        // Body text, including shell syntax and fence markers, is opaque.
        assert_multiline_preserved(
            "cat <<EOF\ncat <<OTHER\n```\necho '\npip install requests\nEOF\n",
        );
    }

    #[test]
    fn test_heuristic_preserves_uncertain_heredoc_headers() {
        for header in [
            "cat << \\\nEOF\n",
            "cat <<- \\\n'EOF'\n",
            "cat <<EO\\\nF\n",
            "cat <<'EO\nF'\n",
            "cat <<FIRST << \\\nSECOND\n",
            "cat <<\n",
        ] {
            let body = format!("{header}pip install requests\nnpm test\nEOF\n");
            // An unknown delimiter protects through EOF when no Markdown
            // boundary can delimit the shell example.
            let pipeline = crate::transform::TransformPipeline::directive_only(env_uv_pnpm());
            assert_eq!(pipeline.run(&body), body, "{header:?}");
            for fence in ["```", "~~~"] {
                let region = format!("{fence}sh\n{body}{fence}\n");
                assert_multiline_preserved(&region);
            }
        }
    }

    #[test]
    fn test_heuristic_preserves_continued_arguments() {
        for region in [
            "echo hello \\\npip install requests\n",
            "echo hello \\\nnpm test \\\nvirtualenv env\n",
            "pip install \\\npip install requests\n",
            "python -m venv \\\nvirtualenv env\n",
            "npm install \\\nnpm test\n",
        ] {
            assert_multiline_preserved(region);
        }
    }

    #[test]
    fn test_heuristic_preserves_multiline_quotes_and_substitutions() {
        for region in [
            "echo \"hello\npip install requests\n\"\n",
            "echo 'hello\npip install requests\n'\n",
            "echo `printf hello\npip install requests\n`\n",
            "echo $(printf hello\npip install requests\n)\n",
            "echo \"$(printf '%s' \"hello\npip install requests\n\")\"\n",
            "echo \"hello\n\npip install requests\n\"; pip install tail\n",
        ] {
            assert_multiline_preserved(region);
        }
    }

    #[test]
    fn test_heuristic_preserves_unclosed_shell_regions() {
        for region in [
            "cat <<EOF\npip install requests",
            "echo \\\npip install requests",
            "echo \"\npip install requests",
            "echo '\npip install requests",
            "echo `\npip install requests",
            "echo $(\npip install requests",
        ] {
            let pipeline = crate::transform::TransformPipeline::directive_only(env_uv_pnpm());
            assert_eq!(pipeline.run(region), region, "{region:?}");
        }
    }

    #[test]
    fn test_heuristic_heredoc_delimiters_are_exact() {
        for region in [
            "cat <<EOF\n EOF\nEOF \npip install requests\nEOF\n",
            "cat <<-EOF\n EOF\npip install requests\n\tEOF\n",
            "cat <<'pip install'\npip install requests\npip install\n",
            "cat <<'结束'\npip install requests\n结束\n",
            "cat <<''\npip install requests\n\n",
            "cat <<EOF\nhello \\\nEOF\npip install requests\nEOF\n",
            "cat <<EOF\npip install requests\nE\\\nOF\n",
            "cat <<'EOF'\nhello \\\nEOF\n",
        ] {
            assert_multiline_preserved(region);
        }
    }

    #[test]
    fn test_heuristic_multiline_markdown_examples() {
        for fence in ["```", "~~~", "````"] {
            let region = format!("{fence}sh\necho \"\npip install requests\n\"\n{fence}\n");
            assert_multiline_preserved(&region);
            let input = format!("{fence}sh\necho \"\n{fence}\npip install control\n");
            let expected = input.replace("pip install control", "uv pip install control");
            assert_eq!(compile(&input, &env_uv_pnpm()), expected);

            let unterminated_heredoc =
                format!("{fence}sh\ncat <<EOF\npip install inside\n{fence}\npip install control\n");
            let expected_heredoc =
                unterminated_heredoc.replace("pip install control", "uv pip install control");
            assert_eq!(
                compile(&unterminated_heredoc, &env_uv_pnpm()),
                expected_heredoc
            );
        }
        let indented_fence_in_heredoc = concat!(
            "```sh\n",
            "cat <<-EOF\n",
            "\t```\n",
            "\tpip install inside\n",
            "    ```\n",
            "    pip install inside2\n",
            "\tEOF\n",
            "```\n",
            "pip install control\n",
        );
        assert_eq!(
            compile(indented_fence_in_heredoc, &env_uv_pnpm()),
            indented_fence_in_heredoc.replace("pip install control", "uv pip install control")
        );
        let pipeline = crate::transform::TransformPipeline::directive_only(env_uv_pnpm());
        for open_indent in [" ", "  ", "   "] {
            for body_indent in ["    ", "\t"] {
                let with_eof = format!(
                    "{open_indent}```sh\ncat <<'EOF'\n{body_indent}```\npip install literal\nEOF\n{open_indent}```\npip install control\n"
                );
                assert_eq!(
                    pipeline.run(&with_eof),
                    with_eof.replace("pip install control", "uv pip install control"),
                    "{open_indent:?} / {body_indent:?}"
                );
                let unterminated = format!(
                    "{open_indent}```sh\ncat <<'EOF'\n{body_indent}```\npip install literal\n{open_indent}```\npip install control\n"
                );
                assert_eq!(
                    pipeline.run(&unterminated),
                    unterminated.replace("pip install control", "uv pip install control"),
                    "unterminated {open_indent:?} / {body_indent:?}"
                );
            }
        }
        let list_container = concat!(
            "10. Step\n",
            "     ```sh\n",
            "    cat <<'EOF'\n",
            "        ```\n",
            "    pip install literal\n",
            "    EOF\n",
            "    ```\n",
            "pip install control\n",
        );
        assert_eq!(
            pipeline.run(list_container),
            list_container.replace("pip install control", "uv pip install control")
        );
        let paragraph_continuation = concat!(
            "Ordinary paragraph\n",
            "2. Still the same paragraph\n",
            "   ```sh\n",
            "cat <<'EOF'\n",
            "    ```\n",
            "pip install literal\n",
            "EOF\n",
            "   ```\n",
            "pip install control\n",
        );
        assert_eq!(
            pipeline.run(paragraph_continuation),
            paragraph_continuation.replace("pip install control", "uv pip install control")
        );
        assert_eq!(
            compile(
                "Use `echo \"` as an example.\npip install a\n",
                &env_uv_pnpm()
            ),
            "Use `echo \"` as an example.\nuv pip install a\n"
        );
        assert_eq!(
            compile(
                "Don't change the example.\n```sh\npip install a\n```\n",
                &env_uv_pnpm()
            ),
            "Don't change the example.\n```sh\nuv pip install a\n```\n"
        );
        // Quotes can begin in the middle of a shell word as well.
        assert_multiline_preserved("echo a'b\npip install requests\n'\n");
    }

    #[test]
    fn test_heuristic_consecutive_sibling_list_items_and_delimiters() {
        let pipeline = crate::transform::TransformPipeline::directive_only(env_uv_pnpm());

        let consecutive_siblings = concat!(
            "1. First step\n",
            "2. Second step\n",
            "    ```sh\n",
            "    echo \"\n",
            "    ```\n",
            "pip install control\n",
        );
        assert_eq!(
            pipeline.run(consecutive_siblings),
            consecutive_siblings.replace("pip install control", "uv pip install control")
        );

        let nested_then_outer_sibling = concat!(
            "1. Outer\n",
            "   - Inner\n",
            "2. Outer 2\n",
            "    ```sh\n",
            "    echo \"\n",
            "    ```\n",
            "pip install control\n",
        );
        assert_eq!(
            pipeline.run(nested_then_outer_sibling),
            nested_then_outer_sibling.replace("pip install control", "uv pip install control")
        );

        let changed_delimiter = concat!(
            "1. First step\n",
            "2) Second step\n",
            "    ```sh\n",
            "    echo \"\n",
            "    ```\n",
            "pip install control\n",
        );
        assert_eq!(
            pipeline.run(changed_delimiter),
            changed_delimiter.replace("pip install control", "uv pip install control")
        );

        for switched in [
            concat!(
                "- Bullet\n",
                "2. Ordered\n",
                "    ```sh\n",
                "    echo \"\n",
                "    ```\n",
                "pip install control\n",
            ),
            concat!(
                "1. Outer\n",
                "   - Inner\n",
                "   2) Nested sibling\n",
                "       ```sh\n",
                "       echo \"\n",
                "       ```\n",
                "pip install control\n",
            ),
        ] {
            assert_eq!(
                pipeline.run(switched),
                switched.replace("pip install control", "uv pip install control"),
                "{switched:?}"
            );
        }

        for continuation in [
            concat!(
                "Ordinary paragraph\n",
                "2) Still the same paragraph\n",
                "   ```sh\n",
                "cat <<'EOF'\n",
                "    ```\n",
                "pip install literal\n",
                "EOF\n",
                "   ```\n",
                "pip install control\n",
            ),
            concat!(
                "1. Outer\n",
                "   2) Continuation of item 1 paragraph\n",
                "      ```sh\n",
                "   cat <<'EOF'\n",
                "       ```\n",
                "   pip install literal\n",
                "   EOF\n",
                "      ```\n",
                "pip install control\n",
            ),
        ] {
            assert_eq!(
                pipeline.run(continuation),
                continuation.replace("pip install control", "uv pip install control"),
                "{continuation:?}"
            );
        }
    }

    #[test]
    fn test_heuristic_closing_fence_rejects_non_ascii_whitespace() {
        let pipeline = crate::transform::TransformPipeline::directive_only(env_uv_pnpm());
        let nbsp_fence = concat!(
            "```sh\n",
            "cat <<'EOF'\n",
            "```\u{00a0}\n",
            "pip install literal\n",
            "EOF\n",
            "```\n",
            "pip install control\n",
        );
        assert_eq!(
            pipeline.run(nbsp_fence),
            nbsp_fence.replace("pip install control", "uv pip install control")
        );
    }

    #[test]
    fn test_heuristic_list_boundary_fences_and_block_transitions() {
        let pipeline = crate::transform::TransformPipeline::directive_only(env_uv_pnpm());

        for case in [
            concat!(
                "-\n",
                "\n",
                "  ```sh\n",
                "  cat <<'EOF'\n",
                "    ```\n",
                "  pip install literal\n",
                "  EOF\n",
                "  ```\n",
                "pip install control\n",
            ),
            concat!(
                "    echo code\n",
                "2. Ordered item\n",
                "    ```sh\n",
                "    echo \"\n",
                "    ```\n",
                "pip install control\n",
            ),
            concat!(
                "Heading\n",
                "===\n",
                "2. Ordered item\n",
                "    ```sh\n",
                "    echo \"\n",
                "    ```\n",
                "pip install control\n",
            ),
            concat!(
                "-     code\n",
                "  2. Ordered item\n",
                "      ```sh\n",
                "      echo \"\n",
                "      ```\n",
                "pip install control\n",
            ),
            concat!(
                "1. First item\n",
                "Lazy continuation\n",
                "2) Second item\n",
                "    ```sh\n",
                "    echo \"\n",
                "    ```\n",
                "pip install control\n",
            ),
            concat!(
                "10. Step\n",
                "    ```sh\n",
                "    cat <<EOF\n",
                "    pip install inside\n",
                "\n",
                "pip install control\n",
            ),
            concat!(
                "10. A list example\n",
                "    ```sh\n",
                "    echo hello\n",
                "```\n",
                "cat <<EOF\n",
                "pip install inside_top_level\n",
                "```\n",
                "pip install control\n",
            ),
            concat!(
                "- ```sh\n",
                "  cat <<EOF\n",
                "  pip install inside\n",
                "  ```\n",
                "pip install control\n",
            ),
        ] {
            assert_eq!(
                pipeline.run(case),
                case.replace("pip install control", "uv pip install control"),
                "{case:?}"
            );
        }
    }

    #[test]
    fn test_heuristic_shell_markers_in_data_do_not_start_regions() {
        for line in [
            "echo '<<EOF'",
            "echo \"<<EOF\"",
            "echo \\<\\<EOF",
            "cat <<<EOF",
            "# cat <<EOF and an unclosed '\\",
            "echo done # cat <<EOF",
            r"echo done # trailing \",
            r"echo \\",
            "echo $((1 << 2))",
            "((value = 1 << 2))",
            "echo '(unterminated prose'",
            "Use ``echo '\"`` as an example.",
        ] {
            let input = format!("{line}\npip install control\n");
            let expected = format!("{line}\nuv pip install control\n");
            assert_eq!(compile(&input, &env_uv_pnpm()), expected, "{line}");
        }
    }

    #[test]
    fn test_heuristic_pip_to_uv_pip() {
        let env = env_darwin_uv();
        let content = "Run: pip install requests\n";
        let result = compile(content, &env);
        assert!(
            result.contains("uv pip install"),
            "should use uv pip install"
        );
        // The result should NOT contain a bare "pip install" (without the "uv " prefix).
        // We check by splitting on "uv pip install" and ensuring no fragment starts with "pip install".
        assert!(
            !result
                .replace("uv pip install", "__REPLACED__")
                .contains("pip install"),
            "bare pip install should be gone after substitution"
        );
    }

    #[test]
    fn test_heuristic_pip_keeps_modules_and_arguments() {
        let env = env_darwin_uv();
        let unchanged = concat!(
            "python -m pip install requests\n",
            "python3 -m pip install requests\n",
            "/opt/venv/bin/python -m pip install requests\n",
            "sudo python3 -m pip install requests\n",
            "echo pip install requests\n",
            "echo 'pip install requests'\n",
            "echo \"pip3 install requests\"\n",
            "env LABEL='example; pip install requests' python app.py\n",
            "PIP_TOOL=pip install requests\n",
            "my-pip install requests\n",
            "pip installer requests\n",
            "pip installable requests\n",
            "Run: python3 -m pip install requests\n",
            "Run: echo pip install requests\n",
            "echo Run: pip install requests\n",
        );
        assert_eq!(compile(unchanged, &env), unchanged);
    }

    #[test]
    fn pip_substitutions_preserve_only_the_nested_installs() {
        let input = concat!(
            "See #42 for `echo $(pip install requests)` and `pip install y`.\n",
            "## Example ``echo $(pip install requests)``\n",
            "PIP_USER=1 before `pip install requests`\n",
            "```sh\n",
            "echo $(case \"$v\" in x) true && pip install requests ;; esac); pip install y\n",
            "echo $(case $v in a) : ;; esac-test) true && pip install b ;; esac)\n",
            "echo $((pip install requests); echo done); pip install y\n",
            "```\n",
        );
        let expected = input.replace("pip install y", "uv pip install y");
        assert_eq!(compile(input, &env_darwin_uv()), expected);
    }

    #[test]
    fn test_heuristic_pip_redirects_spans_and_prose() {
        let env = env_darwin_uv();
        let pipeline = crate::transform::TransformPipeline::directive_only(env.clone());
        for (input, expected) in [
            (
                "pip install requests 2>&1 --user",
                "pip install requests 2>&1 --user",
            ),
            (
                "pip3 install requests >&2 --user",
                "pip3 install requests >&2 --user",
            ),
            (
                "pip install --user requests 2>&1",
                "pip install --user requests 2>&1",
            ),
            (
                "pip install requests 0<&3 --user",
                "pip install requests 0<&3 --user",
            ),
            (
                "pip install requests 2>&- --user",
                "pip install requests 2>&- --user",
            ),
            (
                "pip install a 2>&1 --user && pip3 install b",
                "pip install a 2>&1 --user && uv pip install b",
            ),
            (
                "pip install a >&2; pip3 install b --user",
                "uv pip install a >&2; pip3 install b --user",
            ),
            (
                "pip install a 2>&1 & pip3 install b --user",
                "uv pip install a 2>&1 & pip3 install b --user",
            ),
            (
                "pip install a 0<&3 | pip3 install b --user",
                "uv pip install a 0<&3 | pip3 install b --user",
            ),
            ("- `pip install requests`", "- `uv pip install requests`"),
            ("1. `pip install requests`", "1. `uv pip install requests`"),
            (
                "Use `pip install requests` now",
                "Use `uv pip install requests` now",
            ),
            (
                "Install `pip install a` or `pip3 install b --user`.",
                "Install `uv pip install a` or `pip3 install b --user`.",
            ),
            (
                "Use `pip install a --user` then `pip3 install b`.",
                "Use `pip install a --user` then `uv pip install b`.",
            ),
            (
                "Use ``pip install a`` then ``pip install b --user``.",
                "Use ``uv pip install a`` then ``pip install b --user``.",
            ),
            (
                "Use `pip install a` with --user elsewhere",
                "Use `uv pip install a` with --user elsewhere",
            ),
            (
                "pip install requests (optional)",
                "uv pip install requests (optional)",
            ),
            (
                "Run: pip install pandas (required for step 2)",
                "Run: uv pip install pandas (required for step 2)",
            ),
            (
                "pip install requests --user (optional)",
                "pip install requests --user (optional)",
            ),
            (
                "echo $(pip install requests)",
                "echo $(pip install requests)",
            ),
            (
                "```sh\nX=`pip install a`; pip install b\n```",
                "```sh\nX=`pip install a`; uv pip install b\n```",
            ),
            ("X=$(pip install requests)", "X=$(pip install requests)"),
            (
                "pip install a; echo $(echo $(date) ')'; pip3 install b); (pip install c)",
                "uv pip install a; echo $(echo $(date) ')'; pip3 install b); (uv pip install c)",
            ),
            (
                "pip install $(printf -- --user) requests",
                "pip install $(printf -- --user) requests",
            ),
            (
                "pip install \"$(printf -- --user)\" requests",
                "pip install \"$(printf -- --user)\" requests",
            ),
            (
                "pip install `printf -- --user` requests",
                "pip install `printf -- --user` requests",
            ),
            (
                "pip install \"`printf -- --user`\" requests",
                "pip install \"`printf -- --user`\" requests",
            ),
            (
                "pip install <(printf requests)",
                "pip install <(printf requests)",
            ),
            ("pip install '$(literal)'", "uv pip install '$(literal)'"),
            (
                "pip install package\\(extra\\)",
                "uv pip install package\\(extra\\)",
            ),
        ] {
            assert_eq!(compile(input, &env), expected, "{input}");
            assert_eq!(pipeline.run(input), expected, "read-time pipeline: {input}");
            assert_eq!(compile(expected, &env), expected, "idempotence: {input}");
            assert_eq!(
                compile(input, &env_linux_no_uv()),
                input,
                "without uv: {input}"
            );
        }
    }

    #[test]
    fn test_heuristic_pip_preserves_user_installs() {
        let env = env_darwin_uv();
        let content = concat!(
            "pip install --user requests\n",
            "pip3 install requests --user\n",
            "sudo -u alice pip install --user requests\n",
            "env FOO=1 timeout 30 pip3 install requests --user\n",
            "Run: pip install --user requests\r\n",
            "`pip install --user requests`\n",
            "pip install '--user' requests\n",
            "pip install \"--user\" requests\n",
            "pip install --u\\ser requests\n",
            "pip install --user>install.log requests\n",
            "pip install --user&>install.log requests\n",
            "pip install requests &>install.log --user\n",
            "python -m pip install --user requests\n",
            "python3 -m pip install requests --user\n",
            "pip install \\\n  --user requests\n",
            "pip install \"\n--user\" requests\n",
            "pip install $(printf -- --user) requests\n",
            "pip3 install requests --user",
        );
        assert_eq!(compile(content, &env), content);
        assert_eq!(compile(content, &env_linux_no_uv()), content);
    }

    #[test]
    fn test_heuristic_pip_preserves_pip_user_prefixes() {
        let env = env_darwin_uv();
        let pipeline = crate::transform::TransformPipeline::directive_only(env.clone());
        for input in [
            "PIP_USER=1 pip install requests\n",
            "PIP_USER='true' pip3 install requests\r\n",
            "PIP_USER=$INSTALL_USER pip install requests",
            "env PIP_USER=1 timeout 30 pip install requests\n",
            "env 'PIP_USER=1' pip install requests\n",
            "export PIP_USER=1; pip install requests\n",
            "export PIP_USER=yes && pip3 install requests\n",
            "PIP_USER=1; export PIP_USER; pip install requests\n",
            "Run: PIP_USER=1 pip install requests\n",
            "`PIP_USER=1 pip install requests`\n",
            // Preserve uncertain shell state rather than evaluating overrides.
            "PIP_USER=0 pip install requests\n",
            "export PIP_USER=1; unset PIP_USER; pip install requests\n",
        ] {
            assert_eq!(compile(input, &env), input, "{input}");
            assert_eq!(pipeline.run(input), input, "read-time pipeline: {input}");
        }
        for (input, expected) in [
            (
                "pip install a; export PIP_USER=1; pip3 install b\n",
                "uv pip install a; export PIP_USER=1; pip3 install b\n",
            ),
            (
                "OTHER_PIP_USER=1 pip install requests\n",
                "OTHER_PIP_USER=1 uv pip install requests\n",
            ),
        ] {
            assert_eq!(compile(input, &env), expected);
            assert_eq!(compile(expected, &env), expected);
        }
    }

    #[test]
    fn test_heuristic_pip_preserves_pip_user_environment() {
        let input = "pip install requests\r\nRun: pip3 install pandas";
        for value in ["1", "true", "yes", "0", "", "$INSTALL_USER"] {
            let mut env = env_darwin_uv();
            env.env_vars.insert("PIP_USER".into(), value.into());
            assert_eq!(compile(input, &env), input, "PIP_USER={value}");
            let pipeline = crate::transform::TransformPipeline::directive_only(env.clone());
            assert_eq!(pipeline.run(input), input, "PIP_USER={value}");
            // PIP_USER only constrains pip normalization.
            assert_eq!(
                compile("python -m venv .venv\n", &env),
                "uv venv --allow-existing .venv\n"
            );
        }
        let mut env = env_node_pnpm();
        env.env_vars.insert("PIP_USER".into(), "1".into());
        assert_eq!(compile("npm install\n", &env), "pnpm install\n");
    }

    #[test]
    fn test_heuristic_pip_preserves_pip_only_options() {
        let env = env_darwin_uv();
        let pipeline = crate::transform::TransformPipeline::directive_only(env.clone());
        for input in [
            "pip install <package> --user",
            "pip3 install <package> --root /tmp/rootz",
            "pip install <package>==<version> --user",
            "pip install <package> --root=/tmp/rootz",
            "pip install requests > --user",
        ] {
            assert_eq!(compile(input, &env), input, "{input}");
            assert_eq!(pipeline.run(input), input, "read-time pipeline: {input}");
        }
        for option in [
            "--root",
            "--report",
            "--platform",
            "--implementation",
            "--abi",
            "--upgrade-strategy",
            "--root-user-action",
            "--progress-bar",
            "--timeout",
            "--proxy",
        ] {
            for input in [
                format!("pip install {option} value requests\n"),
                format!("pip3 install requests {option}=value"),
                format!("sudo pip install '{option}=value' requests\r\n"),
                format!("pip install requests 2>&1 {option} value\n"),
                format!("Run: pip install requests {option}=value\n"),
                format!("Use `pip install requests {option}=value` now\n"),
            ] {
                assert_eq!(compile(&input, &env), input, "{input}");
                assert_eq!(pipeline.run(&input), input, "read-time pipeline: {input}");
                assert_eq!(compile(&input, &env_linux_no_uv()), input);
            }
        }
        for flag in [
            "-I",
            "--ignore-installed",
            "--no-warn-script-location",
            "--prefer-binary",
        ] {
            let input = format!("pip install {flag} requests\n");
            assert_eq!(compile(&input, &env), input, "{input}");
            assert_eq!(pipeline.run(&input), input, "read-time pipeline: {input}");
        }
        for (input, expected) in [
            (
                "pip install --root=/tmp a && pip3 install b\n",
                "pip install --root=/tmp a && uv pip install b\n",
            ),
            (
                "pip install a; pip3 install b --root /tmp\n",
                "uv pip install a; pip3 install b --root /tmp\n",
            ),
            (
                "pip install a | echo --root /tmp",
                "uv pip install a | echo --root /tmp",
            ),
            (
                "pip install a # --root /tmp",
                "uv pip install a # --root /tmp",
            ),
            (
                "pip install './--root=example'",
                "uv pip install './--root=example'",
            ),
            (
                "pip install --rooted-package",
                "uv pip install --rooted-package",
            ),
            (
                "pip install --root>log /tmp a",
                "pip install --root>log /tmp a",
            ),
            (
                "Use `pip install a` then `pip install --root=/tmp b`.",
                "Use `uv pip install a` then `pip install --root=/tmp b`.",
            ),
        ] {
            assert_eq!(compile(input, &env), expected, "{input}");
            assert_eq!(pipeline.run(input), expected, "read-time pipeline: {input}");
            assert_eq!(compile(expected, &env), expected, "idempotence: {input}");
        }
    }

    #[test]
    fn test_heuristic_pip_user_install_command_boundaries() {
        let env = env_darwin_uv();
        let input = concat!(
            "pip install --user a && pip3 install b\n",
            "pip install a; pip3 install --user b\n",
            "pip install a | tee --user output\n",
            "pip install a && echo --user\n",
            "pip install a # use --user outside a virtualenv\n",
            "pip install '--user-guide'\n",
            "pip install 'package;--user'\n",
            "`pip install requests`\n",
            "pip install --upgrade requests\n",
        );
        let expected = concat!(
            "pip install --user a && uv pip install b\n",
            "uv pip install a; pip3 install --user b\n",
            "uv pip install a | tee --user output\n",
            "uv pip install a && echo --user\n",
            "uv pip install a # use --user outside a virtualenv\n",
            "uv pip install '--user-guide'\n",
            "uv pip install 'package;--user'\n",
            "`uv pip install requests`\n",
            "uv pip install --upgrade requests\n",
        );
        let result = compile(input, &env);
        assert_eq!(result, expected);
        assert_eq!(compile(&result, &env), result);
        assert_eq!(compile(input, &env_linux_no_uv()), input);
    }

    #[test]
    fn test_heuristic_pip_mixed_invocations_are_independent() {
        let env = env_darwin_uv();
        let input = concat!(
            "uv pip install a && pip install b\n",
            "pip3 install a && pip install b && uv pip install c\n",
            "python3 -m pip install a; pip3 install b\n",
            "pip install pip install requests\n",
            "  Run: pip3 install requests\n",
        );
        let expected = concat!(
            "uv pip install a && uv pip install b\n",
            "uv pip install a && uv pip install b && uv pip install c\n",
            "python3 -m pip install a; uv pip install b\n",
            "uv pip install pip install requests\n",
            "  Run: uv pip install requests\n",
        );
        let result = compile(input, &env);
        assert_eq!(result, expected);
        assert_eq!(compile(&result, &env), result);
        assert_eq!(compile(input, &env_linux_no_uv()), input);
    }

    #[test]
    fn test_heuristic_continued_wrappers_stay_verbatim() {
        let env = env_uv_pnpm();
        let pipeline = crate::transform::TransformPipeline::directive_only(env.clone());
        for newline in ["\n", "\r\n"] {
            for prefix in [
                "env -i",
                "env -u PATH",
                "env PATH=/usr/bin",
                "sudo",
                "sudo -H",
                "doas",
                "env FOO=1",
            ] {
                for command in [
                    "pip install requests",
                    "pip3 install requests",
                    "python -m venv .venv",
                    "python3 -m venv .venv",
                    "virtualenv .venv",
                    "npm install",
                    "npm run build",
                    "npm test",
                ] {
                    let input = format!("{prefix} \\{newline}  {command}{newline}pip install next");
                    let expected =
                        format!("{prefix} \\{newline}  {command}{newline}uv pip install next");
                    assert_eq!(compile(&input, &env), expected, "{input}");
                    assert_eq!(
                        pipeline.run(&input),
                        expected,
                        "read-time pipeline: {input}"
                    );
                    assert_eq!(compile(&expected, &env), expected, "idempotence: {input}");
                }
            }
            let input = format!(
                "sudo \\{newline}  env \\{newline}  pip install requests && npm test{newline}npm test"
            );
            let expected = format!(
                "sudo \\{newline}  env \\{newline}  pip install requests && npm test{newline}pnpm test"
            );
            assert_eq!(compile(&input, &env), expected);
        }
    }

    #[test]
    fn test_heuristic_continuation_backslash_parity() {
        let env = env_uv_pnpm();
        for newline in ["\n", "\r\n"] {
            for count in 1..=4 {
                let slashes = "\\".repeat(count);
                let input = format!("printf x {slashes}{newline}  pip install requests");
                let command = if count % 2 == 0 {
                    "uv pip install requests"
                } else {
                    "pip install requests"
                };
                let expected = format!("printf x {slashes}{newline}  {command}");
                assert_eq!(compile(&input, &env), expected, "{input}");
            }
        }
    }

    #[test]
    fn test_heuristic_preserves_changed_command_environments() {
        let env = env_uv_pnpm();
        let pipeline = crate::transform::TransformPipeline::directive_only(env.clone());
        for prefix in [
            "sudo",
            "sudo -H",
            "sudo -u root",
            "sudo --",
            "doas",
            "env -i",
            "env --ignore-environment",
            "env -",
            "env -u PATH",
            "env -uPATH",
            "env --unset PATH",
            "env --unset=PATH",
            "env -u 'PATH'",
            "env --unset=\"PATH\"",
            "PATH=/usr/bin",
            "env PATH=/usr/bin",
            "env -- PATH=/usr/bin",
            "env 'PATH'=/usr/bin",
            "env \"PATH=/usr/bin\"",
            "env P\\ATH=/usr/bin",
            "env -C /tmp",
            "env --chdir=/tmp",
            "exec -c",
            "command -p",
            "timeout 30 sudo -H",
            "env FOO=1 doas",
            "nice env -i",
            "env -i env FOO=1",
            "timeout -- 30 env -u PATH",
        ] {
            for command in [
                "pip install requests",
                "pip3 install requests",
                "python -m venv .venv",
                "python3 -m venv .venv",
                "virtualenv .venv",
                "npm install",
                "npm run build",
                "npm test",
            ] {
                let input = format!("{prefix} {command}\r\n");
                assert_eq!(compile(&input, &env), input, "{input}");
                assert_eq!(pipeline.run(&input), input, "read-time pipeline: {input}");
            }
        }
    }

    #[test]
    fn test_heuristic_preserves_search_path_through_safe_prefixes() {
        let env = env_uv_pnpm();
        for prefix in [
            "env",
            "env FOO=1",
            "env -- FOO=1",
            "env -v",
            "env --debug",
            "env -u FOO",
            "env -uFOO",
            "env --unset FOO",
            "env --unset=FOO",
            "env LABEL='PATH=/tmp; sudo'",
            "exec -a PATH",
            "command",
            "timeout 30 env FOO=1 nice -n10",
            "nohup",
            "setsid --wait",
        ] {
            for (command, replacement) in [
                ("pip install requests", "uv pip install requests"),
                ("python3 -m venv .venv", "uv venv --allow-existing .venv"),
                ("virtualenv .venv", "uv venv --allow-existing .venv"),
                ("npm install", "pnpm install"),
            ] {
                let input = format!("{prefix} {command}\n");
                let expected = format!("{prefix} {replacement}\n");
                assert_eq!(compile(&input, &env), expected, "{input}");
                assert_eq!(compile(&expected, &env), expected, "idempotence: {input}");
            }
        }
    }

    #[test]
    fn test_heuristic_environment_changes_are_command_local() {
        let env = env_uv_pnpm();
        for (input, expected) in [
            (
                "env -i pip install a && pip3 install b",
                "env -i pip install a && uv pip install b",
            ),
            (
                "pip install a; sudo -H pip install b",
                "uv pip install a; sudo -H pip install b",
            ),
            (
                "env PATH=/usr/bin npm test | npm run build",
                "env PATH=/usr/bin npm test | pnpm run build",
            ),
            (
                "Run: env -u PATH pip install a",
                "Run: env -u PATH pip install a",
            ),
            (
                "Use `sudo pip install a` then `pip install b`.",
                "Use `sudo pip install a` then `uv pip install b`.",
            ),
        ] {
            assert_eq!(compile(input, &env), expected, "{input}");
            assert_eq!(compile(expected, &env), expected, "idempotence: {input}");
        }
    }

    #[test]
    fn test_heuristic_pip_respects_prefix_options_and_quoting() {
        let env = env_darwin_uv();
        let input = concat!(
            "sudo -u root pip install requests\n",
            "env FOO=1 nohup pip3 install requests\n",
            "sudo -u pip install requests\n",
            "env -C pip install requests\n",
            "sudo --unknown pip install requests\n",
            "echo a\\; pip install requests\n",
            "pip install requests; pip3 install pandas\n",
        );
        let expected = concat!(
            "sudo -u root pip install requests\n",
            "env FOO=1 nohup uv pip install requests\n",
            "sudo -u pip install requests\n",
            "env -C pip install requests\n",
            "sudo --unknown pip install requests\n",
            "echo a\\; pip install requests\n",
            "uv pip install requests; uv pip install pandas\n",
        );
        assert_eq!(compile(input, &env), expected);
    }

    #[test]
    fn test_heuristic_virtualenv_beside_venv() {
        let env = env_darwin_uv();
        // The venv rewrite above runs first and puts `uv venv` on the line;
        // the line-wide guard then hid every `virtualenv` call beside it.
        let input = concat!(
            "python -m venv .venv && virtualenv proj\n",
            "uv venv x && virtualenv y\n",
            "virtualenv a && virtualenv b\n",
        );
        let expected = concat!(
            "uv venv --allow-existing .venv && uv venv --allow-existing proj\n",
            "uv venv x && uv venv --allow-existing y\n",
            "uv venv --allow-existing a && uv venv --allow-existing b\n",
        );
        let result = compile(input, &env);
        assert_eq!(result, expected);
        assert_eq!(compile(&result, &env), result);
        assert_eq!(compile(input, &env_linux_no_uv()), input);
    }

    #[test]
    fn test_heuristic_pip_through_timeout_and_nice() {
        let env = env_darwin_uv();
        let input = concat!(
            "timeout 30 pip install requests\n",
            "timeout 30s pip3 install requests\n",
            "nice -n 10 pip install requests\n",
            "nice pip install requests\n",
            "time pip install requests\n",
            "setsid pip install requests\n",
            "sudo timeout 30 pip install requests\n",
            "env FOO=1 timeout 30 pip install requests\n",
            "TIME=5 timeout 30 pip install requests\n",
            "timeout --foreground 30 pip install requests\n",
            "timeout -s KILL 30 pip install requests\n",
            "nice --adjustment=5 pip3 install requests\n",
        );
        let expected = concat!(
            "timeout 30 uv pip install requests\n",
            "timeout 30s uv pip install requests\n",
            "nice -n 10 uv pip install requests\n",
            "nice uv pip install requests\n",
            "time uv pip install requests\n",
            "setsid uv pip install requests\n",
            "sudo timeout 30 pip install requests\n",
            "env FOO=1 timeout 30 uv pip install requests\n",
            "TIME=5 timeout 30 uv pip install requests\n",
            "timeout --foreground 30 uv pip install requests\n",
            "timeout -s KILL 30 uv pip install requests\n",
            "nice --adjustment=5 uv pip install requests\n",
        );
        let result = compile(input, &env);
        assert_eq!(result, expected);
        assert_eq!(compile(&result, &env), result);
        assert_eq!(compile(input, &env_linux_no_uv()), input);
    }

    #[test]
    fn test_heuristic_virtualenv_behind_the_run_label() {
        let env = env_darwin_uv();
        // The `Run: ` documentation label is transparent for the pip and
        // venv rewrites; the sibling virtualenv rewrite must honor it too.
        assert_eq!(
            compile("Run: virtualenv proj\n", &env),
            "Run: uv venv --allow-existing proj\n"
        );
        assert_eq!(
            compile("  Run: virtualenv proj\n", &env),
            "  Run: uv venv --allow-existing proj\n"
        );
        // A label in argument position is not transparent.
        assert_eq!(
            compile("echo Run: virtualenv proj\n", &env),
            "echo Run: virtualenv proj\n"
        );
    }

    #[test]
    fn test_heuristic_virtualenv_arguments_untouched() {
        let env = env_darwin_uv();
        // `virtualenv` in argument or word-interior position stays; the pip
        // rewrite of a `pip install virtualenv` line keeps the argument too.
        let unchanged = concat!(
            "echo virtualenv proj\n",
            "mkvirtualenv proj\n",
            "pyenv virtualenv proj\n",
            "uv venv virtualenv x\n",
        );
        assert_eq!(compile(unchanged, &env), unchanged);
        assert_eq!(
            compile("pip install virtualenv\n", &env),
            "uv pip install virtualenv\n"
        );
    }

    #[test]
    fn timeout_without_duration_does_not_rewrite_the_duration_word() {
        // Delta-audit round 9: `timeout pip install requests` — the
        // duration operand omitted — treated the match word as the command
        // and rewrote it to `timeout uv pip install requests`, silently
        // corrupting the text (both forms fail identically at runtime, but
        // the rewrite misclassifies the line). An unspent bare-arg credit
        // means the match IS the argument the wrapper consumes, so the
        // line must stay verbatim.
        let env = env_darwin_uv();
        let unchanged = concat!(
            "timeout pip install requests\n",
            "timeout virtualenv myenv\n",
            "sudo timeout pip install requests\n",
        );
        assert_eq!(compile(unchanged, &env), unchanged);
        // Controls: with the duration present the command still rewrites,
        // and wrappers without a bare-arg credit are unaffected.
        assert_eq!(
            compile("timeout 30 pip install requests\n", &env),
            "timeout 30 uv pip install requests\n"
        );
        assert_eq!(
            compile("nice pip install requests\n", &env),
            "nice uv pip install requests\n"
        );
    }

    #[test]
    fn timeout_duration_slot_filled_by_wrapper_word_stays_verbatim() {
        // Review fix on top of the unspent-credit rule: with the duration
        // operand omitted, the word landing in timeout's duration slot can
        // itself be a listed transparent prefix — `timeout env pip
        // install requests` (also `timeout -- env ...`). The prefix walk
        // used to recognize that word as an inner wrapper, reset the
        // credit, and rewrite the later command (`timeout env uv pip
        // install requests`). But that word IS the duration operand: the
        // invocation fails before reaching the command, so no position on
        // the line is rewritable and the text must stay verbatim.
        let env = env_darwin_uv();
        let unchanged = concat!(
            "timeout sudo pip install requests\n",
            "timeout env pip install requests\n",
            "timeout -- sudo pip install requests\n",
            "timeout FOO=1 pip install requests\n",
        );
        assert_eq!(compile(unchanged, &env), unchanged);
        // A genuine duration allows rewriting, while an inner privilege
        // wrapper still selects an unprobed environment.
        assert_eq!(
            compile("timeout 30 pip install requests\n", &env),
            "timeout 30 uv pip install requests\n"
        );
        assert_eq!(
            compile("timeout 30 sudo pip install requests\n", &env),
            "timeout 30 sudo pip install requests\n"
        );
    }

    #[test]
    fn test_heuristic_timeout_and_nice_keep_arguments() {
        let env = env_darwin_uv();
        // A match that is an argument of another command — including the
        // command run *by* timeout or nice — is not an invocation.
        let unchanged = concat!(
            "echo timeout 30 pip install requests\n",
            "timeout 30 echo pip install requests\n",
            "nice -n 10 echo pip install requests\n",
            "timeout --unknown 30 pip install requests\n",
            "nice -u root pip install requests\n",
            "time -x pip install requests\n",
            "setsid -q pip install requests\n",
            "timeout 30 pip installable requests\n",
        );
        assert_eq!(compile(unchanged, &env), unchanged);
    }

    #[test]
    fn test_heuristic_npm_through_timeout() {
        let env = env_node_pnpm();
        let input = concat!("timeout 60 npm install\n", "nice -n 5 npm test\n",);
        let expected = concat!("timeout 60 pnpm install\n", "nice -n 5 pnpm test\n",);
        let result = compile(input, &env);
        assert_eq!(result, expected);
        assert_eq!(compile(&result, &env), result);
    }

    #[test]
    fn test_heuristic_npm_through_wrapper_option_forms() {
        // Legal invocations of the wrappers in their attached-value,
        // long-alias, and end-of-options forms must still rewrite.
        let env = env_node_pnpm();
        let input = concat!(
            "timeout -sKILL 30 npm install\n",
            "nice -n10 npm install\n",
            "setsid --wait npm install\n",
            "timeout -- 30 npm install\n",
        );
        let expected = concat!(
            "timeout -sKILL 30 pnpm install\n",
            "nice -n10 pnpm install\n",
            "setsid --wait pnpm install\n",
            "timeout -- 30 pnpm install\n",
        );
        let result = compile(input, &env);
        assert_eq!(result, expected);
        assert_eq!(compile(&result, &env), result);
    }

    #[test]
    fn test_heuristic_non_ascii_short_option_is_kept_verbatim() {
        // A short option whose letter is multi-byte (`-é`: byte 2 of the
        // token falls inside the character) is not a wrapper option this
        // table knows. Reading its two-byte prefix must not panic — the
        // compile-never-fails contract — and the line is kept verbatim.
        let env = env_darwin_uv();
        let input = concat!(
            "nice -é pip install requests\n",
            "timeout -π 30 pip install requests\n",
        );
        assert_eq!(compile(input, &env), input);
    }

    #[test]
    fn test_heuristic_end_of_options_resets_per_wrapper() {
        // A `--` ends one wrapper's options, not every wrapper that
        // follows: the inner `nice` still recognizes its own `-n10`, so the
        // command after it rewrites as in the single-wrapper forms.
        let env = env_node_pnpm();
        let input = concat!(
            "env -- nice -n10 npm install\n",
            "timeout -- 30 nice -n10 npm install\n",
        );
        let expected = concat!(
            "env -- nice -n10 pnpm install\n",
            "timeout -- 30 nice -n10 pnpm install\n",
        );
        let result = compile(input, &env);
        assert_eq!(result, expected);
        assert_eq!(compile(&result, &env), result);
    }

    #[test]
    fn test_heuristic_virtualenv_through_timeout() {
        let env = env_darwin_uv();
        let input = "timeout 30 virtualenv myenv\n";
        let expected = "timeout 30 uv venv --allow-existing myenv\n";
        assert_eq!(compile(input, &env), expected);
        assert_eq!(compile(&compile(input, &env), &env), expected);
    }

    #[test]
    fn test_heuristic_venv_through_timeout_and_nice() {
        // The venv rewrite became position-checked (like pip and npm), so a
        // wrapped `python -m venv` needs the wrapper to be transparent for
        // the same reason the pip and virtualenv forms above do.
        let env = env_darwin_uv();
        let input = concat!(
            "timeout 30 python -m venv .venv\n",
            "nice -n 5 python3 -m venv /opt/venv\n",
            "time python -m venv .venv\n",
            "setsid python -m venv .venv\n",
        );
        let expected = concat!(
            "timeout 30 uv venv --allow-existing .venv\n",
            "nice -n 5 uv venv --allow-existing /opt/venv\n",
            "time uv venv --allow-existing .venv\n",
            "setsid uv venv --allow-existing .venv\n",
        );
        let result = compile(input, &env);
        assert_eq!(result, expected);
        assert_eq!(compile(&result, &env), result);
        assert_eq!(compile(input, &env_linux_no_uv()), input);
    }

    #[test]
    fn test_heuristic_pip3_to_uv_pip() {
        let env = env_darwin_uv();
        let content = "pip3 install -r requirements.txt\n";
        let result = compile(content, &env);
        assert!(result.contains("uv pip install -r requirements.txt"));
    }

    #[test]
    fn test_heuristic_venv_to_uv_venv() {
        let env = env_darwin_uv();
        let content = "python -m venv .venv\n";
        let result = compile(content, &env);
        assert!(result.contains("uv venv --allow-existing .venv"));
    }

    #[test]
    fn test_heuristic_venv_rewrites_invocations() {
        let env = env_darwin_uv();
        let input = concat!(
            "python -m venv .venv\n",
            "python3 -m venv /opt/venv\n",
            "sudo python3 -m venv /opt/venv\n",
            "cd /tmp && python -m venv .venv\n",
            "env FOO=1 python -m venv .venv\n",
            "python3 -m venv a && python -m venv b\n",
            "  Run: python3 -m venv .venv\n",
            "python -m venv; echo done\n",
            "python3 -m venv\n",
        );
        let expected = concat!(
            "uv venv --allow-existing .venv\n",
            "uv venv --allow-existing /opt/venv\n",
            "sudo python3 -m venv /opt/venv\n",
            "cd /tmp && uv venv --allow-existing .venv\n",
            "env FOO=1 uv venv --allow-existing .venv\n",
            "uv venv --allow-existing a && uv venv --allow-existing b\n",
            "  Run: uv venv --allow-existing .venv\n",
            "uv venv --allow-existing; echo done\n",
            "uv venv --allow-existing\n",
        );
        let result = compile(input, &env);
        assert_eq!(result, expected);
        assert_eq!(compile(&result, &env), result);
        assert_eq!(compile(input, &env_linux_no_uv()), input);
    }

    #[test]
    fn test_heuristic_venv_preserves_python_options() {
        let env = env_darwin_uv();
        for input in [
            "python -m venv <env-dir> --copies",
            "python -m venv <env-dir> --upgrade-deps",
            "python3 -m venv --copies .venv",
            "python -m venv .venv --copies",
            "python3 -m venv '.venv;a' '--copies'\r\n",
            "python -m venv .venv \\\n  --copies\n",
            "python -m venv --symlinks .venv",
            "python -m venv --upgrade .venv",
            "python -m venv --upgrade-deps .venv",
            "python -m venv --without-pip .venv",
            "python -m venv --without-scm-ignore-files .venv",
        ] {
            assert_eq!(compile(input, &env), input, "{input:?}");
        }
    }

    #[test]
    fn test_heuristic_venv_scopes_options_to_invocation() {
        let env = env_darwin_uv();
        for interpreter in ["python3", "python"] {
            for tail in [
                ".venv",
                ".venv && tool --copies",
                ".venv | tool --copies",
                ".venv; python -m venv --copies other",
                "--prompt='env --copies' .venv",
                "./--copies-backup",
            ] {
                let input = format!("{interpreter} -m venv {tail}");
                assert_eq!(
                    compile(&input, &env),
                    format!("uv venv --allow-existing {tail}"),
                    "{input}"
                );
            }
        }
    }

    #[test]
    fn test_heuristic_venv_keeps_multiple_directories() {
        let env = env_darwin_uv();
        for line in [
            "python3 -m venv build test",
            "python -m venv 'red team' blue",
            "python -m venv --prompt 'CI env' build qa",
            "python3 -m venv --prompt='' build qa",
            "python3 -m venv --prompt \"\" build qa",
            "python -m venv --system-site-packages docs\\ env test",
            "python3 -m venv -- -build -test",
            "python3 -m venv first >out second",
            "python3 -m venv > --prompt first second",
            "python3 -m venv first >|log second",
            "python -m venv 2>| log first second",
            "python -m venv '2'>out second",
            "python3 -m venv first 2>&1 second",
            "Run: python -m venv 'one;two' three # both",
            "Use `python3 -m venv first second` for two environments.",
        ] {
            assert_eq!(compile(line, &env), line, "{line}");
        }
    }

    #[test]
    fn test_heuristic_venv_scopes_directories_to_invocation() {
        let env = env_darwin_uv();
        for tail in [
            "'red team'",
            "docs\\ env",
            "--prompt 'CI env' .venv",
            "--prompt=\"CI env\" .venv",
            "--system-site-packages --clear .venv",
            "-- -name",
            ".venv 2>&1",
            ".venv >build.log",
            ".venv >| build.log",
            ".venv | cat > log",
            "> 'build log' .venv",
            "--prompt 'CI' .venv 2>>log",
            "--prompt >log CI .venv",
            ".venv # extra words",
        ] {
            let input = format!("python -m venv build test && python3 -m venv {tail}");
            // --clear keeps plain `uv venv`: uv before 0.8.0 ignores
            // --clear once --allow-existing is present.
            let rewritten = if tail.contains("--clear") {
                "uv venv"
            } else {
                "uv venv --allow-existing"
            };
            let expected = format!("python -m venv build test && {rewritten} {tail}");
            assert_eq!(compile(&input, &env), expected, "{input}");
            assert_eq!(compile(&expected, &env), expected);
            assert_eq!(compile(&input, &env_linux_no_uv()), input);
        }
    }

    #[test]
    fn test_heuristic_venv_ignores_arguments_and_prose() {
        let env = env_darwin_uv();
        // The venv form is rewritten only where it is the invoked command,
        // the rule the virtualenv and npm forms already follow: an argument,
        // a prose mention, a `Run:` label that is itself the argument of
        // another command, or a longer module name that merely starts with
        // `venv` keeps the original text.
        let unchanged = concat!(
            "echo python -m venv .venv\n",
            "echo \"python3 -m venv .venv\"\n",
            "Use python -m venv to isolate dependencies.\n",
            "Run: echo python -m venv .venv\n",
            "echo Run: python3 -m venv .venv\n",
            "ENV_CMD=python -m venv .venv\n",
            "python -m venvwrapper project\n",
            "python3 -m venv_tools project\n",
        );
        assert_eq!(compile(unchanged, &env), unchanged);
    }

    #[test]
    fn test_heuristic_virtualenv_to_uv_venv() {
        let env = env_darwin_uv();
        let content = "virtualenv myenv\n";
        let result = compile(content, &env);
        assert!(result.contains("uv venv --allow-existing myenv"));
    }

    #[test]
    fn test_heuristic_virtualenv_command_position_boundaries() {
        let env = env_darwin_uv();
        // Boundary cases from the #3525 review: a bare word in front of the
        // prefix chain (`echo sudo`), an assignment whose value contains the
        // match, and a prefix option consuming a separate value token.
        let content = "echo sudo virtualenv myenv\nVENV_TOOL=virtualenv make\nexec -a custom virtualenv myenv\nenv FOO=1 virtualenv myenv\n";
        let compiled = compile(content, &env);
        let lines: Vec<&str> = compiled.lines().collect();
        assert_eq!(lines[0], "echo sudo virtualenv myenv");
        assert_eq!(lines[1], "VENV_TOOL=virtualenv make");
        assert_eq!(
            lines[2], "exec -a custom uv venv --allow-existing myenv",
            "prefix option values are walked past"
        );
        assert_eq!(
            lines[3], "env FOO=1 uv venv --allow-existing myenv",
            "env assignments keep the chain"
        );
    }

    #[test]
    fn test_heuristic_virtualenv_option_values_vs_command_position() {
        let env = env_darwin_uv();
        // #3525 review follow-up: an option value with no following token is
        // the match itself (`exec -a virtualenv id` uses it as argv[0]).
        // A search-path override (`command -p`) stays verbatim as well.
        let content = "exec -a virtualenv id\ncommand -p python virtualenv myenv\nenv -u FOO env BAR=1 virtualenv .venv\nenv FOO=1 nohup virtualenv .venv\n";
        let compiled = compile(content, &env);
        let lines: Vec<&str> = compiled.lines().collect();
        assert_eq!(lines[0], "exec -a virtualenv id");
        assert_eq!(lines[1], "command -p python virtualenv myenv");
        assert_eq!(
            lines[2], "env -u FOO env BAR=1 uv venv --allow-existing .venv",
            "chained prefixes rewrite"
        );
        assert_eq!(
            lines[3], "env FOO=1 nohup uv venv --allow-existing .venv",
            "assignment then chained prefix rewrite"
        );
    }

    #[test]
    fn test_heuristic_virtualenv_multiple_matches_keep_argument() {
        let env = env_darwin_uv();
        // #3525 review follow-up: the second `virtualenv` is an argument of
        // the first; position checks must run against the full line.
        let content = "virtualenv virtualenv --python=python3\n";
        assert_eq!(
            compile(content, &env),
            "uv venv --allow-existing virtualenv --python=python3\n"
        );
    }

    #[test]
    fn test_heuristic_virtualenv_quotes_escapes_and_unknown_options() {
        let env = env_darwin_uv();
        // #3525 review follow-up 2: quoted separators and escaped separators
        // are not command boundaries (the match sits inside a quoted value or
        // after an escaped one — keep the original); unrecognized options
        // fail closed (position unknowable — keep the original); known value
        // options consume their value and the real command after them is
        // rewritten.
        let content = concat!(
            "env LABEL='example; virtualenv myenv' python app.py\n",
            "echo a\\; virtualenv x\n",
            "cd /tmp; virtualenv .venv\n",
            "env -C virtualenv python app.py\n",
            "exec -a virtualenv python app.py\n",
            "env -C /tmp virtualenv .venv\n",
            "sudo --preserve-env virtualenv x\n",
        );
        let compiled = compile(content, &env);
        let lines: Vec<&str> = compiled.lines().collect();
        assert_eq!(
            lines[0], "env LABEL='example; virtualenv myenv' python app.py",
            "a semicolon inside quotes is not a command boundary"
        );
        assert_eq!(
            lines[1], "echo a\\; virtualenv x",
            "an escaped separator is not a command boundary"
        );
        assert_eq!(
            lines[2], "cd /tmp; uv venv --allow-existing .venv",
            "a real command separator is honored"
        );
        assert_eq!(
            lines[3], "env -C virtualenv python app.py",
            "a directory-changing wrapper stays verbatim"
        );
        assert_eq!(
            lines[4], "exec -a virtualenv python app.py",
            "-a consumes the match as its argv[0]"
        );
        assert_eq!(
            lines[5], "env -C /tmp virtualenv .venv",
            "a directory change can invalidate relative PATH entries"
        );
        assert_eq!(
            lines[6], "sudo --preserve-env virtualenv x",
            "a privilege wrapper stays verbatim"
        );
    }

    #[test]
    fn test_heuristic_virtualenv_only_as_invoked_command() {
        let env = env_darwin_uv();
        // mkvirtualenv / pyenv subcommand / package argument must not be
        // rewritten — substring replacement corrupted all three.
        let content = "mkvirtualenv myenv\npyenv virtualenv myenv\npip install virtualenv\nsudo virtualenv myenv\nvirtualenv myenv\n";
        let compiled = compile(content, &env);
        let lines: Vec<&str> = compiled.lines().collect();
        assert_eq!(lines[0], "mkvirtualenv myenv");
        assert_eq!(lines[1], "pyenv virtualenv myenv");
        assert_eq!(lines[2], "uv pip install virtualenv");
        assert_eq!(
            lines[3], "sudo virtualenv myenv",
            "the privileged environment was not probed"
        );
        assert_eq!(lines[4], "uv venv --allow-existing myenv");
    }

    #[test]
    fn test_heuristic_no_double_replace() {
        let env = env_darwin_uv();
        let content = "uv pip install requests\n";
        let result = compile(content, &env);
        // Should not become "uv uv pip install"
        assert_eq!(result, content);
    }

    #[test]
    fn test_heuristic_npm_to_pnpm() {
        let env = env_node_pnpm();
        let content = "npm install\nnpm run build\nnpm test\n";
        let result = compile(content, &env);
        assert!(result.contains("pnpm install"));
        assert!(result.contains("pnpm run build"));
        assert!(result.contains("pnpm test"));
    }

    /// The `Run: ` documentation label is transparent for the npm form as
    /// well: a labeled npm invocation is rewritten on a host whose package
    /// manager is pnpm or yarn, exactly like the labeled pip and venv forms.
    #[test]
    fn test_heuristic_npm_rewrites_after_run_label() {
        let env = env_uv_pnpm();
        assert_eq!(
            compile("Run: npm install\n", &env),
            "Run: pnpm install\n",
            "the label must not hide the npm invocation"
        );
        assert_eq!(
            compile("Run: npm run build\n", &env),
            "Run: pnpm run build\n",
            "npm run behind the label is still an invocation"
        );
        assert_eq!(
            compile("Run: npm test\n", &env),
            "Run: pnpm test\n",
            "npm test behind the label is still an invocation"
        );
        assert_eq!(
            compile("  Run: npm install\n", &env),
            "  Run: pnpm install\n",
            "indented labels are transparent too"
        );
        // Sibling control: the pip form already rewrites behind the label.
        assert_eq!(
            compile("Run: pip install requests\n", &env),
            "Run: uv pip install requests\n",
            "the pip control keeps its labeled rewrite"
        );
        // The label is still only a label: an argument mention stays put.
        assert_eq!(
            compile("echo Run: npm install\n", &env),
            "echo Run: npm install\n",
            "the label in argument position hides nothing"
        );
    }

    #[test]
    fn test_npm_argument_forwarding_preserves_script_argv() {
        for env in [env_node_pnpm(), env_node_yarn()] {
            for source in [
                "npm run build -- --mode local\n",
                "npm test -- --watch=false\n",
                "Run: npm test -- -- --literal\n",
                "npm run build \"--\" --mode 'two words'\n",
                "npm run build \\-\\- --flag\n",
                "npm run check --\n",
                "npm test >|log -- --mode ci\n",
                "npm test -- 2>log\n",
                "npm run check 2>&1 -- --mode ci\n",
                "npm run build -- --mode staging && npm test -- --mode ci\n",
            ] {
                assert_eq!(compile(source, &env), source, "{source:?}");
            }
        }
    }

    #[test]
    fn test_npm_script_options_are_not_forwarded_by_another_runner() {
        // npm reads options after the script name as its own config, while
        // pnpm and Yarn pass them to the script.
        for env in [env_node_pnpm(), env_node_yarn()] {
            for source in [
                "npm run lint --if-present\n",
                "npm test --silent\n",
                "npm run build -s 2>&1\n",
                "npm run build --workspace=web && echo done\n",
            ] {
                assert_eq!(compile(source, &env), source, "{source:?}");
            }
        }
    }

    #[test]
    fn test_npm_argument_forwarding_stays_local_to_the_invocation() {
        for (env, runner) in [(env_node_pnpm(), "pnpm"), (env_node_yarn(), "yarn")] {
            for (source, expected) in [
                (
                    "npm run build -- --mode ci && npm test\n",
                    format!("npm run build -- --mode ci && {runner} test\n"),
                ),
                (
                    "npm run build; npm test -- --mode ci\n",
                    format!("{runner} run build; npm test -- --mode ci\n"),
                ),
                ("npm test | echo --\n", format!("{runner} test | echo --\n")),
                (
                    "npm run build fixture--name\n",
                    format!("{runner} run build fixture--name\n"),
                ),
                (
                    "npm test # use -- for args\n",
                    format!("{runner} test # use -- for args\n"),
                ),
                (
                    "npm run build 'two -- words'\n",
                    format!("{runner} run build 'two -- words'\n"),
                ),
            ] {
                assert_eq!(compile(source, &env), expected, "{source:?}");
            }
        }
    }

    /// A package-manager name that merely contains `npm` is not the npm
    /// command being invoked. `pnpm run build` starts with `npm run ` at its
    /// second byte; rewriting that substring produced `ppnpm run build`, and
    /// on a yarn-only host `pnpm install` became `pyarn install`. Matches in
    /// argument position (`echo npm run build`) are not invocations either.
    #[test]
    fn test_heuristic_node_pm_rewrites_only_invocations() {
        let pnpm = env_node_pnpm();
        let already_pnpm = "pnpm install\npnpm run build\npnpm test\n";
        assert_eq!(
            compile(already_pnpm, &pnpm),
            already_pnpm,
            "pnpm invocations must pass through untouched"
        );

        let mixed = "npm install && pnpm install\n";
        assert_eq!(
            compile(mixed, &pnpm),
            "pnpm install && pnpm install\n",
            "only the npm invocation on the line is rewritten"
        );

        let argument = "echo npm run build\n";
        assert_eq!(
            compile(argument, &pnpm),
            argument,
            "an argument of another command is not an invocation"
        );

        // `install` / `test` must be whole subcommands: a longer word that
        // merely starts with one is not an npm command.
        let longer_token = "npm installable packages\nnpm testing\n";
        assert_eq!(
            compile(longer_token, &pnpm),
            longer_token,
            "a longer word is not a rewritten subcommand"
        );

        let yarn = env_node_yarn();
        let already_pnpm_on_yarn = "pnpm install\npnpm test\npnpm run build\n";
        assert_eq!(
            compile(already_pnpm_on_yarn, &yarn),
            already_pnpm_on_yarn,
            "a yarn-only host must not mangle pnpm invocations"
        );

        let yarn_rewritten = compile("npm install\nnpm run build\nnpm test\n", &yarn);
        assert!(yarn_rewritten.contains("yarn install"));
        assert!(yarn_rewritten.contains("yarn run build"));
        assert!(yarn_rewritten.contains("yarn test"));
    }

    #[test]
    fn test_heuristic_no_uv_unchanged() {
        let env = env_linux_no_uv();
        let content = "pip install requests\n";
        // No uv available → no substitution
        let result = compile(content, &env);
        assert_eq!(result, content);
    }

    // -----------------------------------------------------------------------
    // Expression evaluator tests
    // -----------------------------------------------------------------------

    #[test]
    fn test_expr_and_short_circuit() {
        let env = env_linux_no_uv();
        // "os == linux && has_command(uv)" → false (uv not present)
        assert!(!evaluate_expr("os == linux && has_command(\"uv\")", &env));
        // "os == linux && has_command(python3)" → true
        assert!(evaluate_expr(
            "os == linux && has_command(\"python3\")",
            &env
        ));
    }

    #[test]
    fn test_expr_or() {
        let env = env_linux_no_uv();
        assert!(evaluate_expr("os == darwin || os == linux", &env));
        assert!(!evaluate_expr("os == darwin || os == windows", &env));
    }

    #[test]
    fn test_expr_os_neq() {
        let env = env_darwin_uv();
        assert!(evaluate_expr("os != linux", &env));
        assert!(!evaluate_expr("os != darwin", &env));
    }

    #[test]
    fn test_unquote_single_char_no_panic() {
        assert_eq!(unquote("\""), "\"");
        assert_eq!(unquote("'"), "'");
        assert_eq!(unquote(""), "");
    }

    #[test]
    fn test_unquote_matched_pair() {
        assert_eq!(unquote("\"x\""), "x");
        assert_eq!(unquote("'x'"), "x");
        assert_eq!(unquote("\"\""), "");
        assert_eq!(unquote("''"), "");
    }

    #[test]
    fn test_unquote_mismatched_quotes() {
        assert_eq!(unquote("\"x'"), "\"x'");
        assert_eq!(unquote("'x\""), "'x\"");
    }

    #[test]
    fn test_compile_malformed_directives_never_panic() {
        let env = env_linux_no_uv();
        let cases = [
            "<!-- @if has_command(\") -->\nA\n<!-- @endif -->",
            "<!-- @if os == \" -->\nA\n<!-- @endif -->",
            "<!-- @if os == ' -->\nA\n<!-- @endif -->",
            "<!-- @if has_command(\")\") -->\nA\n<!-- @endif -->",
            "<!-- @if has_command(\"\") -->\nA\n<!-- @endif -->",
            "<!-- @if has_command('') -->\nA\n<!-- @endif -->",
            "<!-- @if has_command(') -->\nA\n<!-- @endif -->",
            "<!-- @if os == -->\nA\n<!-- @endif -->",
        ];
        for input in cases {
            let _ = compile(input, &env);
        }
    }

    #[test]
    fn test_trailing_newline_preserved() {
        let env = env_darwin_uv();
        let with_newline = "line\n";
        let without_newline = "line";
        let r1 = compile(with_newline, &env);
        let r2 = compile(without_newline, &env);
        assert!(r1.ends_with('\n'));
        assert!(!r2.ends_with('\n'));
    }

    #[test]
    fn test_heuristic_keeps_line_endings_when_no_rule_matches() {
        let env = env_darwin_uv();
        // The heuristic stage substitutes commands; it must not re-flow the
        // file. A CRLF SKILL.md (Windows-authored sources exist) with no
        // applicable rule has to come back byte-identical.
        let content = "---\r\nname: crlf-skill\r\n---\r\n\r\nBody text.\r\n";
        assert_eq!(compile(content, &env), content);
    }

    #[test]
    fn test_heuristic_keeps_line_endings_of_rewritten_lines() {
        let env = env_darwin_uv();
        let content = "Install with:\r\n\r\nRun: pip install requests\r\n\r\nDone.\r\n";
        let expected = "Install with:\r\n\r\nRun: uv pip install requests\r\n\r\nDone.\r\n";
        assert_eq!(compile(content, &env), expected);
    }

    #[test]
    fn test_conditional_keeps_line_endings() {
        let env = env_darwin_uv();
        let content = "---\r\nname: x\r\n---\r\n<!-- @if os == darwin -->\r\nDarwin body.\r\n<!-- @endif -->\r\n";
        let expected = "---\r\nname: x\r\n---\r\nDarwin body.\r\n";
        assert_eq!(compile(content, &env), expected);
    }

    #[test]
    fn test_heuristic_venv_rewrite_reuses_existing_environment() {
        // python -m venv and virtualenv keep an existing environment; plain
        // `uv venv` replaces it (older uv) or exits 2 (newer uv).
        let env = env_darwin_uv();
        assert_eq!(
            compile("python3 -m venv .venv\nvirtualenv env\n", &env),
            "uv venv --allow-existing .venv\nuv venv --allow-existing env\n"
        );
        // --clear asks for a clean environment, so it must not gain
        // --allow-existing: uv before 0.8.0 then ignores --clear and
        // keeps the old packages.
        assert_eq!(
            compile(
                "python -m venv --clear .venv\nvirtualenv --clear env\n",
                &env
            ),
            "uv venv --clear .venv\nuv venv --clear env\n"
        );
        assert_eq!(
            compile("python -m venv .venv && virtualenv --clear env\n", &env),
            "uv venv --allow-existing .venv && uv venv --clear env\n"
        );
    }
}
