//! Command-grammar guards for built-in read-only shell auto-allows.
//!
//! Declarative argument matching cannot express every positional, abbreviated,
//! or clustered option contract. These guards keep forms with side effects on
//! the preset's approval/default path without changing explicitly configured
//! user policies.

use cosh_types::audit::Action;

pub(super) fn has_write_capability(action: &Action) -> bool {
    if !action.subsystem.as_str().eq_ignore_ascii_case("shell") {
        return false;
    }
    let args = collect_args(action);
    match action.operation.as_str() {
        "date" => date_sets_clock(&args),
        "git" => git_writes(&args),
        "ip" => !ip_is_read_only(&args),
        "journalctl" => journalctl_has_side_effects(&args),
        "rg" => rg_runs_external_program(&args),
        "uniq" => !uniq_is_read_only(&args),
        _ => false,
    }
}

/// Reconstruct the effective shell argument list from either parsed argv
/// actions (where `target` is intentionally duplicated into `args[0]`) or
/// structured CLI actions (where `target` and `(key, value)` pairs may be
/// populated independently).
fn collect_args(action: &Action) -> Vec<&str> {
    let mut tokens = Vec::with_capacity(action.args.len() + 1);
    if let Some(target) = action.target.as_deref() {
        let duplicated = action
            .args
            .first()
            .is_some_and(|(key, value)| key == target && value.is_empty());
        if !duplicated {
            tokens.push(target);
        }
    }
    for (key, value) in &action.args {
        tokens.push(key.as_str());
        if !value.is_empty() {
            tokens.push(value.as_str());
        }
    }
    tokens
}

fn is_long_option_prefix(token: &str, full: &str, min_len: usize) -> bool {
    let name = token.split_once('=').map_or(token, |(name, _)| name);
    name.len() >= min_len && full.starts_with(name)
}

fn date_sets_clock(args: &[&str]) -> bool {
    let mut operands_only = false;
    let mut idx = 0;
    while idx < args.len() {
        let token = args[idx];
        if operands_only {
            if !token.starts_with('+') {
                return true;
            }
        } else if token == "--" {
            operands_only = true;
        } else if is_long_option_prefix(token, "--set", 3) {
            // GNU getopt_long resolves unambiguous prefixes (--s, --se, --set).
            return true;
        } else if matches!(token, "--date" | "--file" | "--reference" | "--rfc-3339") {
            // These display-date options consume one following value.
            idx += 1;
        } else if token.starts_with('-') && !token.starts_with("--") && token.len() > 1 {
            let bytes = &token.as_bytes()[1..];
            let mut option_idx = 0;
            while option_idx < bytes.len() {
                match bytes[option_idx] {
                    // GNU/BusyBox -s sets the clock; BSD -t sets kernel timezone.
                    b's' | b't' => return true,
                    b'd' | b'f' | b'r' => {
                        // The rest of the cluster is the option value, or the
                        // next token is. In either case it is not a date operand.
                        if option_idx + 1 == bytes.len() {
                            idx += 1;
                        }
                        break;
                    }
                    // GNU date's -I takes its precision as an attached value.
                    b'I' => break,
                    _ => option_idx += 1,
                }
            }
        } else if token == "-" || (!token.starts_with('-') && !token.starts_with('+')) {
            // POSIX `date MMDDhhmm[[CC]YY][.ss]` sets the clock without -s.
            return true;
        }
        idx += 1;
    }
    false
}

/// The read-only git allowlist covers `branch`, `stash`, `diff`, `show` and
/// `log`, but some of their forms write: `git branch NAME` and
/// `git stash branch NAME` create a branch, a clustered `-Df` deletes one, and
/// `--output` writes the diff to a file.
fn git_writes(args: &[&str]) -> bool {
    match args {
        ["branch", rest @ ..] => git_branch_writes(rest),
        ["stash", "branch", ..] => true,
        ["diff" | "show" | "log", rest @ ..] => rest
            .iter()
            .take_while(|token| **token != "--")
            .any(|token| *token == "--output" || token.starts_with("--output=")),
        _ => false,
    }
}

/// Git only reads positional operands as listing patterns in list mode.
fn git_branch_writes(args: &[&str]) -> bool {
    let mut has_operand = false;
    let mut list_mode = false;
    let mut idx = 0;
    while idx < args.len() {
        let token = args[idx];
        if token == "--" {
            has_operand |= idx + 1 < args.len();
            break;
        }
        if !token.starts_with('-') {
            has_operand = true;
        } else if !token.starts_with("--") {
            // `-Df` is `-D -f`: a delete, move or copy flag inside a cluster.
            if token.contains(['d', 'D', 'm', 'M', 'c', 'C']) {
                return true;
            }
            list_mode |= token.contains(['l', 'v']);
        } else {
            match token.split_once('=').map_or(token, |(name, _)| name) {
                "--list" | "--verbose" | "--contains" | "--no-contains" | "--merged"
                | "--no-merged" | "--points-at" => list_mode = true,
                "--sort" | "--format" if !token.contains('=') => idx += 1,
                _ => {}
            }
        }
        idx += 1;
    }
    has_operand && !list_mode
}

fn ip_is_read_only(args: &[&str]) -> bool {
    let mut idx = 0;
    while idx < args.len() && args[idx].starts_with('-') {
        let token = args[idx];
        match token {
            // Batch mode executes commands from a file, including mutations.
            "-b" | "--batch" => return false,
            "-f" | "-family" | "--family" | "-n" | "-netns" | "--netns" => {
                idx += 1;
                if idx == args.len() {
                    return false;
                }
            }
            "-4" | "-6" | "-B" | "-0" | "-s" | "-stats" | "-statistics" | "--statistics" | "-d"
            | "-details" | "--details" | "-r" | "-resolve" | "--resolve" | "-h" | "-human"
            | "-human-readable" | "--human-readable" | "-iec" | "--iec" | "-j" | "-json"
            | "--json" | "-p" | "-pretty" | "--pretty" | "-br" | "-brief" | "--brief" | "-o"
            | "-oneline" | "--oneline" | "-t" | "-timestamp" | "--timestamp" | "-ts"
            | "-tshort" | "--tshort" | "-N" | "-Numeric" | "--numeric" | "-a" | "-all"
            | "--all" | "-c" | "-color" | "--color" | "-V" | "-Version" | "--version"
            | "--help" => {}
            _ if token.starts_with("-b") && !matches!(token, "-br" | "-brief") => return false,
            _ if token.starts_with("--family=")
                || token.starts_with("-family=")
                || token.starts_with("--netns=")
                || token.starts_with("-netns=")
                || token.starts_with("-c=")
                || token.starts_with("-color=")
                || token.starts_with("--color=") => {}
            _ => return false,
        }
        idx += 1;
    }

    let Some(object) = args.get(idx) else {
        // A validated options-only invocation can only print help/version.
        return true;
    };
    if !matches!(
        *object,
        "addr"
            | "address"
            | "link"
            | "route"
            | "rule"
            | "neigh"
            | "neighbor"
            | "neighbour"
            | "ntable"
            | "maddress"
            | "maddr"
            | "mroute"
            | "tunnel"
            | "netns"
    ) {
        return false;
    }
    matches!(
        args.get(idx + 1).copied(),
        None | Some("show" | "list" | "help")
    )
}

fn journalctl_has_side_effects(args: &[&str]) -> bool {
    args.iter()
        .take_while(|token| **token != "--")
        .any(|token| {
            token.starts_with("--vac")
                || is_long_option_prefix(token, "--rotate", 5)
                || is_long_option_prefix(token, "--flush", 4)
                || is_long_option_prefix(token, "--sync", 5)
                || is_long_option_prefix(token, "--relinquish-var", 5)
                || is_long_option_prefix(token, "--smart-relinquish-var", 4)
                || is_long_option_prefix(token, "--update-catalog", 4)
                || is_long_option_prefix(token, "--setup-keys", 4)
                || is_long_option_prefix(token, "--cursor-file", 9)
        })
}

fn rg_runs_external_program(args: &[&str]) -> bool {
    args.iter()
        .take_while(|token| **token != "--")
        .any(|token| {
            let option = token.split_once('=').map_or(*token, |(name, _)| name);
            matches!(option, "--pre" | "--pre-glob" | "--hostname-bin")
        })
}

fn uniq_is_read_only(args: &[&str]) -> bool {
    let mut operands = 0;
    let mut operands_only = false;
    let mut idx = 0;
    while idx < args.len() {
        let token = args[idx];
        if operands_only || token == "-" || !token.starts_with('-') {
            operands += 1;
            if operands > 1 {
                return false;
            }
        } else if token == "--" {
            operands_only = true;
        } else if matches!(token, "--skip-fields" | "--check-chars" | "--skip-chars") {
            idx += 1;
            if !is_non_empty_ascii_digits(args.get(idx).copied()) {
                return false;
            }
        } else if !token.starts_with("--") {
            let bytes = &token.as_bytes()[1..];
            let mut option_idx = 0;
            while option_idx < bytes.len() {
                if matches!(bytes[option_idx], b'f' | b's' | b'w') {
                    if option_idx + 1 == bytes.len() {
                        idx += 1;
                        if !is_non_empty_ascii_digits(args.get(idx).copied()) {
                            return false;
                        }
                    }
                    break;
                }
                option_idx += 1;
            }
        }
        idx += 1;
    }
    true
}

fn is_non_empty_ascii_digits(value: Option<&str>) -> bool {
    value.is_some_and(|text| !text.is_empty() && text.bytes().all(|byte| byte.is_ascii_digit()))
}
