use super::command_risk::CommandShape;
use super::command_risk_parser::max_shape;

#[derive(Clone, Copy, PartialEq, Eq)]
pub(super) enum QuoteState {
    Single,
    Double,
    AnsiC,
}

pub(super) fn consume_line_continuations(
    chars: &mut std::iter::Peekable<std::str::Chars<'_>>,
) -> bool {
    let mut skipped = false;
    loop {
        let mut lookahead = chars.clone();
        if lookahead.next() == Some('\\') && lookahead.next() == Some('\n') {
            chars.next();
            chars.next();
            skipped = true;
        } else {
            return skipped;
        }
    }
}

/// Processes one character while inside a quoted state. Returns `false` if a
/// dangling escape or unsafe nested parameter expansion forces fail-closed
/// `CommandShape::Unparseable`.
pub(super) fn consume_quoted_char(
    ch: char,
    quote: &mut Option<QuoteState>,
    chars: &mut std::iter::Peekable<std::str::Chars<'_>>,
    token: &mut String,
    shape: &mut CommandShape,
    requires_shell_expansion: &mut bool,
) -> bool {
    match quote.expect("caller only invokes inside an active quote") {
        QuoteState::Single => {
            if ch == '\'' {
                *quote = None;
            } else {
                token.push(ch);
            }
            true
        }
        QuoteState::Double => {
            if ch == '"' {
                *quote = None;
            } else if ch == '\\' {
                *requires_shell_expansion = true;
                let Some(next) = chars.next() else {
                    return false;
                };
                // POSIX 2.2.3: inside double quotes, backslash escapes only
                // `$`, `` ` ``, `"`, `\`, and `<newline>`.
                match next {
                    '$' | '`' | '"' | '\\' => token.push(next),
                    '\n' => {}
                    _ => {
                        token.push('\\');
                        token.push(next);
                    }
                }
            } else if ch == '`' {
                *requires_shell_expansion = true;
                *shape = max_shape(*shape, CommandShape::CommandSubstitution);
                token.push(ch);
            } else if ch == '$' {
                if consume_line_continuations(chars) {
                    *requires_shell_expansion = true;
                }
                match chars.peek().copied() {
                    Some('$') => {
                        chars.next();
                        *requires_shell_expansion = true;
                        token.push_str("$$");
                    }
                    Some('(') => {
                        chars.next();
                        *requires_shell_expansion = true;
                        *shape = max_shape(*shape, CommandShape::CommandSubstitution);
                        token.push_str("$(");
                    }
                    Some('{') => {
                        chars.next();
                        *requires_shell_expansion = true;
                        token.push_str("${");
                        if !consume_double_quoted_param_expansion(chars, token, shape) {
                            return false;
                        }
                    }
                    _ => token.push('$'),
                }
            } else {
                *requires_shell_expansion |= ch == '!';
                token.push(ch);
            }
            true
        }
        QuoteState::AnsiC => {
            if ch == '\'' {
                *quote = None;
            } else if ch == '\\' {
                let Some(next) = chars.next() else {
                    return false;
                };
                token.push('\\');
                token.push(next);
            } else {
                token.push(ch);
            }
            true
        }
    }
}

/// Scans a double-quoted `${...}` parameter expansion. Benign forms without
/// inner quotes, escapes, or substitutions return `true`; nested quotes,
/// escapes, substitutions, or unclosed braces fail closed (`false`) so inner
/// `"`/`'` cannot desynchronize `QuoteState::Double`.
fn consume_double_quoted_param_expansion(
    chars: &mut std::iter::Peekable<std::str::Chars<'_>>,
    token: &mut String,
    shape: &mut CommandShape,
) -> bool {
    let mut depth = 1usize;
    while let Some(ch) = chars.next() {
        match ch {
            '}' => {
                token.push('}');
                depth -= 1;
                if depth == 0 {
                    return true;
                }
            }
            '{' => {
                token.push('{');
                depth += 1;
            }
            '\'' | '"' | '\\' => return false,
            '`' => {
                *shape = max_shape(*shape, CommandShape::CommandSubstitution);
                return false;
            }
            '$' => {
                consume_line_continuations(chars);
                match chars.peek().copied() {
                    Some('(') => {
                        *shape = max_shape(*shape, CommandShape::CommandSubstitution);
                        return false;
                    }
                    Some('{') => {
                        chars.next();
                        token.push_str("${");
                        depth += 1;
                    }
                    Some('$') => {
                        chars.next();
                        token.push_str("$$");
                    }
                    _ => token.push('$'),
                }
            }
            _ => token.push(ch),
        }
    }
    false
}
