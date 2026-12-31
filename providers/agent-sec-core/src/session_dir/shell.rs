//! Read literal shell words without expanding or executing them.

#[cfg(test)]
mod tests;

use super::outside;
use std::iter::Peekable;
use std::path::Path;

const INVALID: &str = "invalid_shell_command";

#[derive(Clone, Copy)]
enum Quote {
    Single,
    Double,
    AnsiSingle,
}

#[derive(Default)]
struct Lexer {
    words: Vec<String>,
    redirects: Vec<String>,
    word: String,
    in_word: bool,
    quoted: bool,
    redir: bool,
}

impl Lexer {
    fn flush(&mut self) {
        if self.in_word {
            let words = if self.redir {
                &mut self.redirects
            } else {
                &mut self.words
            };
            words.push(std::mem::take(&mut self.word));
            self.redir = false;
            self.in_word = false;
            self.quoted = false;
        }
    }
}

pub(super) fn escapes(
    command: &str,
    root: &Path,
    cwd: &Path,
    depth: u8,
) -> Result<bool, &'static str> {
    if depth > 8 {
        return Err(INVALID);
    }
    let finish = |lex: &mut Lexer| {
        lex.flush();
        lex.redir = false;
        let result = argv_escapes(lex.words.iter().map(String::as_str), root, cwd, depth);
        lex.words.clear();
        result
    };
    let mut escaped = false;
    let mut lex = Lexer::default();
    let mut chars = command.chars().peekable();
    let mut quote = None;
    while let Some(c) = chars.next() {
        match (quote, c) {
            (Some(Quote::Single | Quote::AnsiSingle), '\'') | (Some(Quote::Double), '"') => {
                quote = None;
            }
            (Some(Quote::AnsiSingle), '\\') => lex.word.push(chars.next().ok_or(INVALID)?),
            (Some(Quote::Single), _) => lex.word.push(c),
            (None, '\'' | '"') => {
                (lex.in_word, lex.quoted) = (true, true);
                quote = Some(if c == '\'' {
                    Quote::Single
                } else {
                    Quote::Double
                });
            }
            (None, '$') if matches!(chars.peek(), Some('\'' | '"')) => {
                (lex.in_word, lex.quoted) = (true, true);
                quote = Some(if chars.next() == Some('\'') {
                    Quote::AnsiSingle
                } else {
                    Quote::Double
                });
            }
            (None | Some(Quote::Double), '\\') => {
                let next = chars.next().ok_or(INVALID)?;
                if next != '\n' {
                    (lex.in_word, lex.quoted) = (true, true);
                    if quote.is_some() && !matches!(next, '$' | '\x60' | '"' | '\\') {
                        lex.word.push('\\');
                    }
                    lex.word.push(next);
                }
            }
            (None, '#') if !lex.in_word => {
                if chars.by_ref().any(|ch| ch == '\n') {
                    escaped |= finish(&mut lex)?;
                }
            }
            (None, ' ' | '\t') => lex.flush(),
            (None, '&') if chars.peek() == Some(&'>') => {
                lex.flush();
                chars.next();
                if chars.peek() == Some(&'>') {
                    chars.next();
                }
                lex.redir = true;
            }
            (None, '<' | '>') => {
                if lex.in_word
                    && !lex.quoted
                    && !lex.redir
                    && lex.word.bytes().all(|b| b.is_ascii_digit())
                {
                    lex.word.clear();
                    lex.in_word = false;
                } else {
                    lex.flush();
                }
                if c == '<' && chars.peek() == Some(&'<') {
                    chars.next();
                    if matches!(chars.peek(), Some('<' | '-')) {
                        chars.next();
                    }
                } else if (c == '<' && matches!(chars.peek(), Some('&' | '>')))
                    || (c == '>' && matches!(chars.peek(), Some('>' | '&' | '|')))
                {
                    chars.next();
                }
                lex.redir = true;
            }
            (None, '\n' | '|' | '&' | ';' | '(' | ')') => {
                escaped |= finish(&mut lex)?;
            }
            _ => {
                lex.in_word = true;
                lex.word.push(c);
            }
        }
    }
    if quote.is_some() {
        return Err(INVALID);
    }
    escaped |= finish(&mut lex)?;
    for target in lex.redirects {
        escaped |= check_path(&target, root, cwd)?;
    }
    Ok(escaped)
}

pub(super) fn argv_escapes<'a>(
    words: impl IntoIterator<Item = &'a str>,
    root: &Path,
    cwd: &Path,
    depth: u8,
) -> Result<bool, &'static str> {
    let mut args = words.into_iter().peekable();
    let mut check = Check {
        root,
        cwd,
        depth,
        escaped: false,
    };

    // Only the executable can give -c its script meaning. Stop at the first
    // ordinary program, even if its arguments name a shell.
    while let Some(word) = args.next() {
        check.path(word)?;
        if is_env_assignment(word)
            || matches!(
                word,
                "!" | "{" | "}" | "if" | "then" | "elif" | "else" | "while" | "until" | "do"
            )
        {
            continue;
        }
        let name = word.rsplit('/').next().unwrap_or(word);
        match name {
            "sh" | "bash" | "dash" | "ash" | "ksh" | "ksh93" | "pdksh" | "oksh" | "mksh"
            | "lksh" | "yash" | "zsh" | "csh" | "tcsh" | "fish" => {
                check.shell(name, &mut args)?;
                break;
            }
            "env" | "command" | "exec" | "nice" | "stdbuf" | "timeout" | "nohup" | "builtin"
            | "time" | "busybox" => {
                if !check.wrapper(name, &mut args)? {
                    break;
                }
            }
            "function" => check.next_path(&mut args)?,
            _ => break,
        }
    }
    for word in args {
        check.path(word)?;
    }
    Ok(check.escaped)
}

// Keep checking after an escape so malformed scripts still report an error.
struct Check<'a> {
    root: &'a Path,
    cwd: &'a Path,
    depth: u8,
    escaped: bool,
}

impl Check<'_> {
    fn path(&mut self, word: &str) -> Result<(), &'static str> {
        self.escaped |= check_path(word, self.root, self.cwd)?;
        Ok(())
    }

    fn next_path<'a>(
        &mut self,
        args: &mut impl Iterator<Item = &'a str>,
    ) -> Result<(), &'static str> {
        if let Some(word) = args.next() {
            self.path(word)?;
        }
        Ok(())
    }

    fn script(&mut self, script: &str) -> Result<(), &'static str> {
        self.escaped |= escapes(script, self.root, self.cwd, self.depth + 1)?;
        Ok(())
    }

    // Consume wrapper options and their operands, leaving the executable first.
    fn wrapper<'a>(
        &mut self,
        name: &str,
        args: &mut Peekable<impl Iterator<Item = &'a str>>,
    ) -> Result<bool, &'static str> {
        while let Some(opt) = args.next_if(|w| w.starts_with('-')) {
            if opt == "--" {
                break;
            }
            if name == "command" && !opt.starts_with("--") && opt.contains(['v', 'V']) {
                return Ok(false);
            }
            self.option(name, opt, args)?;
        }
        if name == "timeout" {
            self.next_path(args)?; // Duration precedes the command.
        }
        if name == "env" {
            while let Some(assignment) = args.next_if(|word| word.contains('=')) {
                self.path(assignment)?;
            }
        }
        Ok(true)
    }

    // A short option that takes a value consumes the rest of its cluster.
    // Long options accept an attached value after '='.
    fn option<'a>(
        &mut self,
        name: &str,
        opt: &'a str,
        args: &mut impl Iterator<Item = &'a str>,
    ) -> Result<(), &'static str> {
        let (short, long): (&str, &[&str]) = match name {
            "env" => ("uCaS", &["--unset", "--chdir", "--argv0", "--split-string"]),
            "exec" => ("a", &[]),
            "nice" => ("n", &["--adjustment"]),
            "stdbuf" => ("ioe", &["--input", "--output", "--error"]),
            "timeout" => ("ks", &["--kill-after", "--signal"]),
            "fish" => (
                "cCdf",
                &[
                    "--command",
                    "--init-command",
                    "--debug",
                    "--features",
                    "--debug-output",
                ],
            ),
            _ => return self.path(opt),
        };
        let (flag, value) = if opt.starts_with("--") {
            let (flag, value) = opt
                .split_once('=')
                .map_or((opt, None), |(k, v)| (k, Some(v)));
            if !long.contains(&flag) {
                return self.path(opt);
            }
            (flag, value)
        } else if let Some(i) = opt.find(|c| short.contains(c)) {
            let rest = &opt[i + 1..];
            (&opt[i..=i], (!rest.is_empty()).then_some(rest))
        } else {
            return self.path(opt);
        };
        let Some(value) = value.or_else(|| args.next()) else {
            return Ok(());
        };
        match (name, flag) {
            ("env", "S" | "--split-string")
            | ("fish", "c" | "C" | "--command" | "--init-command") => self.script(value),
            _ => self.path(value),
        }
    }

    fn shell<'a>(
        &mut self,
        name: &str,
        args: &mut Peekable<impl Iterator<Item = &'a str>>,
    ) -> Result<(), &'static str> {
        let csh = matches!(name, "csh" | "tcsh");
        let mut command = false;
        while let Some(opt) = args.next_if(|w| {
            w.starts_with('-') || (!csh && name != "fish" && w.starts_with('+') && w.len() > 1)
        }) {
            if matches!(opt, "-" | "--") || (csh && opt == "-b") {
                break;
            }
            if name == "fish" {
                // Fish accepts multiple commands, each with its own operand.
                self.option(name, opt, args)?;
                continue;
            }
            if let Some(script) = opt.strip_prefix("--command=") {
                return self.script(script);
            }
            if opt == "--command" {
                command = true;
                break;
            }
            self.path(opt)?;
            if matches!(opt, "--rcfile" | "--init-file") {
                self.next_path(args)?;
            } else if !opt.starts_with("--") {
                let mut flags = opt[1..].chars();
                while let Some(flag) = flags.next() {
                    match flag {
                        'c' if opt.starts_with('-') => command = true,
                        'o' if name == "zsh" && !flags.as_str().is_empty() => break,
                        'o' if !csh => self.next_path(args)?,
                        'O' if !csh && name != "zsh" => self.next_path(args)?,
                        _ => {}
                    }
                }
            }
        }
        if let Some(script) = args.next_if(|_| command) {
            self.script(script)?;
        }
        Ok(())
    }
}

fn is_env_assignment(word: &str) -> bool {
    let Some((name, _)) = word.split_once('=') else {
        return false;
    };
    let mut bytes = name.strip_suffix('+').unwrap_or(name).bytes();
    bytes
        .next()
        .is_some_and(|b| b.is_ascii_alphabetic() || b == b'_')
        && bytes.all(|b| b.is_ascii_alphanumeric() || b == b'_')
}

fn check_path(word: &str, root: &Path, cwd: &Path) -> Result<bool, &'static str> {
    let path = match word.split_once('=') {
        Some((flag, value)) if !flag.contains('/') => value,
        _ => word,
    };
    if matches!(
        path,
        "/dev/null" | "/dev/stdout" | "/dev/stderr" | "/dev/zero"
    ) || path
        .strip_prefix("/dev/fd/")
        .is_some_and(|fd| !fd.is_empty() && fd.bytes().all(|b| b.is_ascii_digit()))
    {
        return Ok(false);
    }
    if path.contains('/') || path.starts_with("..") || path == "~" || cwd.join(path).is_symlink() {
        return outside(root, cwd, path);
    }
    Ok(false)
}
