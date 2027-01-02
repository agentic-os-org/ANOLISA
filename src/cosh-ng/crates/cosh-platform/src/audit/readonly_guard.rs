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
        "ag" => ag_runs_pager(&args),
        "date" => date_sets_clock(&args),
        "file" => file_compiles_magic(&args),
        "git" => git_writes(&args),
        "go" => go_writes_or_runs_program(&args),
        "hostname" => !hostname_is_read_only(&args),
        "ifconfig" => !ifconfig_is_read_only(&args),
        "ip" => !ip_is_read_only(&args),
        "journalctl" => journalctl_has_side_effects(&args),
        "kubectl" => kubectl_config_writes(&args),
        "rg" => rg_runs_external_program(&args),
        "rpm" => rpm_writes_or_runs_program(&args),
        "sort" => sort_writes_or_runs_program(&args),
        "ss" => ss_writes_or_kills(&args),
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
            // `-z`/`--search-zip` spawns gzip, xz, zstd and other decompressors.
            matches!(
                option,
                "--pre" | "--pre-glob" | "--hostname-bin" | "--search-zip"
            ) || short_cluster_has(token, 'z', "ABCdEefgjMmrTt")
        })
}

/// Whether a short-option cluster such as `-rz` holds `flag`. Letters in
/// `takes_value` consume the rest of the cluster as their value.
fn short_cluster_has(token: &str, flag: char, takes_value: &str) -> bool {
    let Some(cluster) = token
        .strip_prefix('-')
        .filter(|rest| !rest.starts_with('-'))
    else {
        return false;
    };
    for letter in cluster.chars() {
        if letter == flag {
            return true;
        }
        if takes_value.contains(letter) {
            return false;
        }
    }
    false
}

/// `sort -o FILE` writes FILE and `--compress-program=PROG` runs PROG.
fn sort_writes_or_runs_program(args: &[&str]) -> bool {
    args.iter()
        .take_while(|token| **token != "--")
        .any(|token| {
            is_long_option_prefix(token, "--output", 3)
                || is_long_option_prefix(token, "--compress-program", 4)
                || short_cluster_has(token, 'o', "kStT")
        })
}

/// `file -C` compiles the magic database into a `.mgc` file.
fn file_compiles_magic(args: &[&str]) -> bool {
    args.iter()
        .take_while(|token| **token != "--")
        .any(|token| {
            is_long_option_prefix(token, "--compile", 4) || short_cluster_has(token, 'C', "eFfmP")
        })
}

/// `ifconfig`, `ifconfig -a` and `ifconfig IFACE` only display; any further
/// operand (`down`, an address, `mtu 1400`, ...) reconfigures the interface.
fn ifconfig_is_read_only(args: &[&str]) -> bool {
    let mut operands = 0;
    for token in args {
        if let Some(flags) = token.strip_prefix('-') {
            if flags.is_empty() || !flags.chars().all(|flag| matches!(flag, 'a' | 's' | 'v')) {
                return false;
            }
        } else {
            operands += 1;
        }
    }
    operands <= 1
}

/// `hostname NAME`, `-F FILE` and `-b` set the host (or NIS domain) name;
/// only the display flags and no operand are read-only.
fn hostname_is_read_only(args: &[&str]) -> bool {
    args.iter().all(|token| match token.strip_prefix("--") {
        Some(long) => matches!(
            long,
            "alias"
                | "all-fqdns"
                | "domain"
                | "fqdn"
                | "long"
                | "ip-address"
                | "all-ip-addresses"
                | "short"
                | "yp"
                | "nis"
                | "version"
                | "help"
        ),
        None => token.strip_prefix('-').is_some_and(|flags| {
            !flags.is_empty() && flags.chars().all(|flag| "aAdfiIsyVh".contains(flag))
        }),
    })
}

/// `ss -K` force-closes sockets and `ss -D FILE` writes a raw dump to FILE.
fn ss_writes_or_kills(args: &[&str]) -> bool {
    args.iter().any(|token| {
        is_long_option_prefix(token, "--kill", 3)
            || is_long_option_prefix(token, "--diag", 4)
            || short_cluster_has(token, 'K', "fAFN")
            || short_cluster_has(token, 'D', "fAFN")
    })
}

/// `ag --pager=PROG` pipes the matches into PROG.
///
/// This and the next two guards also look behind `--`: it may be the value of
/// the option before it, as in `rpm -q --qf -- --pipe=PROG`.
fn ag_runs_pager(args: &[&str]) -> bool {
    args.iter()
        .any(|token| is_long_option_prefix(token, "--pager", 5))
}

/// `go env -w`/`-u` edit the user's Go configuration, `go list -toolexec=PROG`
/// can run PROG and `go list -mod=mod` may update `go.mod`. The go command
/// accepts one or two dashes.
fn go_writes_or_runs_program(args: &[&str]) -> bool {
    let Some((subcommand, rest)) = args.split_first() else {
        return false;
    };
    rest.iter().enumerate().any(|(idx, token)| {
        let Some(flag) = token.strip_prefix("--").or_else(|| token.strip_prefix('-')) else {
            return false;
        };
        let (name, value) = match flag.split_once('=') {
            Some((name, value)) => (name, Some(value)),
            None => (flag, rest.get(idx + 1).copied()),
        };
        match *subcommand {
            "env" => matches!(name, "w" | "u"),
            "list" => name == "toolexec" || (name == "mod" && value == Some("mod")),
            _ => false,
        }
    })
}

/// Query mode still accepts options that run a program (`--pipe`), expand
/// `%(...)` shell macros from the command line or a file, or reset the modes,
/// owners and capabilities of installed files.
fn rpm_writes_or_runs_program(args: &[&str]) -> bool {
    args.iter().any(|token| {
        let name = token.split_once('=').map_or(*token, |(name, _)| name);
        matches!(
            name,
            "--pipe"
                | "--define"
                | "--eval"
                | "--load"
                | "--macros"
                | "--restore"
                | "--setcaps"
                | "--setperms"
                | "--setugids"
        ) || short_cluster_has(token, 'D', "E")
            || short_cluster_has(token, 'E', "D")
    })
}

/// The read-only kubectl allowlist covers `config`, but most `kubectl config`
/// subcommands rewrite the kubeconfig (`use-context`, `set-credentials`,
/// `delete-context`, `set`, ...). Only the listing forms are read-only.
/// Global options may sit between `config` and the subcommand
/// (`kubectl config --kubeconfig=x use-context dev`): skip known value-taking
/// options and fail closed on any other option before the subcommand.
fn kubectl_config_writes(args: &[&str]) -> bool {
    const VALUE_OPTIONS: &[&str] = &[
        "--as",
        "--as-group",
        "--as-uid",
        "--cache-dir",
        "--certificate-authority",
        "--client-certificate",
        "--client-key",
        "--cluster",
        "--context",
        "--kubeconfig",
        "-n",
        "--namespace",
        "--request-timeout",
        "-s",
        "--server",
        "--tls-server-name",
        "--token",
        "--user",
        "-v",
        "--v",
    ];
    let Some((&"config", rest)) = args.split_first() else {
        return false;
    };
    let mut tokens = rest.iter();
    while let Some(&token) = tokens.next() {
        if !token.starts_with('-') {
            return !matches!(
                token,
                "view" | "current-context" | "get-contexts" | "get-clusters" | "get-users"
            );
        }
        let attached = if token.starts_with("--") {
            token.contains('=')
        } else {
            token.len() > 2 && ["-n", "-s", "-v"].iter().any(|o| token.starts_with(o))
        };
        if attached {
            continue;
        }
        if !VALUE_OPTIONS.contains(&token) {
            return true;
        }
        tokens.next();
    }
    false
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
