//! Policy decision point (PDP).
//!
//! Given an `Action` and a `LoadedPolicy`, returns a `Decision`. The first
//! matching rule wins; if no rule matches, `policy.default` is used.
//! See `docs/audit-design.md` §4.

use std::path::{Path, PathBuf};

use cosh_types::audit::{Action, ActionSubsystem, ArgMatch, Decision, Match, Outcome, StringMatch};

use super::builtin::BuiltinPreset;
use super::glob::{glob_match, has_shell_glob_meta, shell_glob_intersects_rule};
use super::policy::{LoadedPolicy, PolicySource};
use super::readonly_guard::has_write_capability;

/// Upper bound on dot-glob `.`/`..` substitution variants tested for a single
/// argument token to prevent exponential blowup on adversarial `/.*/.*/...`
/// inputs while covering deep chains and mixed `.`/`..`/glob combinations.
const MAX_DOT_GLOB_VARIANTS: usize = 64;

pub fn evaluate(action: &Action, loaded: &LoadedPolicy) -> Decision {
    let cwd = std::env::current_dir().ok();
    let home = std::env::var_os("HOME").map(PathBuf::from);
    evaluate_with_env(action, loaded, cwd.as_deref(), home.as_deref())
}

fn evaluate_with_env(
    action: &Action,
    loaded: &LoadedPolicy,
    cwd: Option<&Path>,
    home: Option<&Path>,
) -> Decision {
    let is_shell = subsystem_eq(&ActionSubsystem::Shell, &action.subsystem);
    let mut read_only_allow_vetoed = false;
    for rule in &loaded.policy.rules {
        let allow_glob_intersection = rule.outcome != Outcome::Allow && is_shell;
        if rule_matches(action, &rule.matches, cwd, home, allow_glob_intersection) {
            if rule.outcome == Outcome::Allow
                && matches!(
                    &loaded.source,
                    PolicySource::Builtin(BuiltinPreset::Balanced | BuiltinPreset::Strict)
                )
                && has_write_capability(action)
            {
                read_only_allow_vetoed = true;
                continue;
            }
            return Decision {
                outcome: rule.outcome,
                reason: rule
                    .reason
                    .clone()
                    .unwrap_or_else(|| format!("matched rule '{}'", rule.name)),
                matched_rule: Some(rule.name.clone()),
                policy_version: loaded.policy_version.clone(),
            };
        }
    }
    Decision {
        outcome: loaded.policy.default,
        reason: if read_only_allow_vetoed {
            "write-capable arguments are not eligible for built-in read-only auto-allow".to_string()
        } else {
            format!("no rule matched, default = {:?}", loaded.policy.default)
        },
        matched_rule: None,
        policy_version: loaded.policy_version.clone(),
    }
}

fn rule_matches(
    action: &Action,
    m: &Match,
    cwd: Option<&Path>,
    home: Option<&Path>,
    allow_glob_intersection: bool,
) -> bool {
    if let Some(sub) = &m.subsystem {
        if !subsystem_eq(sub, &action.subsystem) {
            return false;
        }
    }
    if let Some(op) = &m.operation {
        if !str_match(op, &action.operation) {
            return false;
        }
    }
    if let Some(tgt) = &m.target {
        match action.target.as_deref() {
            None => return false,
            Some(t) => {
                if !str_match_path_aware(tgt, t, cwd, home, allow_glob_intersection) {
                    return false;
                }
            }
        }
    }
    for am in &m.arg {
        if !arg_match_finds(action, am, cwd, home, allow_glob_intersection) {
            return false;
        }
    }
    true
}

fn arg_match_finds(
    action: &Action,
    am: &ArgMatch,
    cwd: Option<&Path>,
    home: Option<&Path>,
    allow_glob_intersection: bool,
) -> bool {
    let matches_pair = |k: &str, v: &str| {
        str_match_path_aware(&am.key, k, cwd, home, allow_glob_intersection)
            && am
                .value
                .as_ref()
                .is_none_or(|vm| str_match_path_aware(vm, v, cwd, home, allow_glob_intersection))
    };

    if action.args.iter().any(|(k, v)| matches_pair(k, v)) {
        return true;
    }

    // Raw shell strings and `shell_action_from_argv` duplicate the first
    // positional argument (`target`) into `args` as `(target, "")`, whereas
    // structured shell actions (for example `cosh-cli audit check --subsystem
    // shell --operation cat --target /etc/passwd`) carry it only in `target`.
    // Evaluate `target` with the same `(target, "")` semantics so
    // position-independent `arg` rules cannot be bypassed via structured input.
    subsystem_eq(&ActionSubsystem::Shell, &action.subsystem)
        && action
            .target
            .as_deref()
            .is_some_and(|target| matches_pair(target, ""))
}

fn subsystem_eq(a: &ActionSubsystem, b: &ActionSubsystem) -> bool {
    a.as_str().eq_ignore_ascii_case(b.as_str())
}

fn str_match(m: &StringMatch, s: &str) -> bool {
    match m {
        StringMatch::Exact(e) => e == s,
        StringMatch::OneOf { one_of } => one_of.iter().any(|o| o == s),
        StringMatch::Glob { glob } => glob_match(glob, s),
    }
}

fn is_path_rule_pattern(pat: &str) -> bool {
    !pat.starts_with('-') && (pat.contains('/') || pat.starts_with("*."))
}

fn str_match_path_glob(m: &StringMatch, candidate: &str) -> bool {
    if !has_shell_glob_meta(candidate) {
        return false;
    }
    match m {
        StringMatch::Exact(e) => {
            is_path_rule_pattern(e) && shell_glob_intersects_rule(candidate, e, false)
        }
        StringMatch::OneOf { one_of } => one_of
            .iter()
            .any(|o| is_path_rule_pattern(o) && shell_glob_intersects_rule(candidate, o, false)),
        StringMatch::Glob { glob } => {
            is_path_rule_pattern(glob) && shell_glob_intersects_rule(candidate, glob, true)
        }
    }
}

fn str_match_path_candidate(
    m: &StringMatch,
    candidate: &str,
    allow_glob_intersection: bool,
) -> bool {
    str_match(m, candidate) || (allow_glob_intersection && str_match_path_glob(m, candidate))
}

fn resolve_relative_path(s: &str, cwd: &Path) -> Option<String> {
    if s.is_empty()
        || s.starts_with('/')
        || s.starts_with('~')
        || s.starts_with('-')
        || !cwd.is_absolute()
    {
        return None;
    }
    let cwd_str = cwd.to_str()?;
    let joined = if cwd_str == "/" {
        format!("/{s}")
    } else {
        format!("{}/{}", cwd_str.trim_end_matches('/'), s)
    };
    Some(normalize_lexical_path(&joined).unwrap_or(joined))
}

fn is_standard_user_home(home_str: &str) -> bool {
    let trimmed = home_str.trim_end_matches('/');
    trimmed == "/root"
        || trimmed
            .strip_prefix("/home/")
            .is_some_and(|user| !user.is_empty() && !user.contains('/'))
}

fn resolve_tilde_home(s: &str, home: Option<&Path>) -> Option<String> {
    let home = home?;
    if !home.is_absolute() {
        return None;
    }
    let home_str = home.to_str()?;
    let rest = if s == "~" { "" } else { s.strip_prefix("~/")? };
    let escapes_home = rest == ".." || rest.starts_with("../");
    // Preserve dedicated `~/...` rule matching (e.g. `shell-sensitive-ssh-tilde`)
    // for non-escaping tilde paths under standard `/root` or `/home/<user>` homes,
    // while still resolving tilde escapes (`~/../...`) and non-standard `$HOME`
    // directories (e.g. `HOME=/etc` with `cat ~/shadow`).
    if !escapes_home && is_standard_user_home(home_str) {
        return None;
    }
    let joined = if rest.is_empty() {
        home_str.to_string()
    } else if home_str == "/" {
        format!("/{rest}")
    } else {
        format!("{}/{}", home_str.trim_end_matches('/'), rest)
    };
    Some(normalize_lexical_path(&joined).unwrap_or(joined))
}

/// For a lexically normalized tilde path whose remainder escapes above the
/// tilde root (`~/../etc/shadow`, `~root/../../etc/shadow`, etc.), strip the
/// leading `../` segments and return `/<tail>` so sensitive-path guards catch
/// tilde traversals regardless of `$HOME` depth or target user home directory.
fn resolve_tilde_escape(normalized_tilde: &str) -> Option<String> {
    if !normalized_tilde.starts_with('~') {
        return None;
    }
    let (_, rest) = normalized_tilde.split_once('/')?;
    if !rest.starts_with("../") {
        return None;
    }
    let mut tail = rest;
    while let Some(next) = tail.strip_prefix("../") {
        tail = next;
    }
    if tail.is_empty() || tail == ".." {
        return None;
    }
    Some(format!("/{tail}"))
}

fn test_single_path(
    m: &StringMatch,
    s: &str,
    cwd: Option<&Path>,
    home: Option<&Path>,
    allow_glob_intersection: bool,
) -> bool {
    if str_match_path_candidate(m, s, allow_glob_intersection) {
        return true;
    }
    let normalized = normalize_lexical_path(s);
    if let Some(ref norm) = normalized {
        if str_match_path_candidate(m, norm, allow_glob_intersection) {
            return true;
        }
    }
    let base = normalized.as_deref().unwrap_or(s);
    if base.starts_with('~') {
        if (base == "~" || base.starts_with("~/"))
            && resolve_tilde_home(base, home).is_some_and(|resolved| {
                str_match_path_candidate(m, &resolved, allow_glob_intersection)
            })
        {
            return true;
        }
        if allow_glob_intersection
            && resolve_tilde_escape(base)
                .is_some_and(|escaped| str_match_path_candidate(m, &escaped, true))
        {
            return true;
        }
    } else if let Some(resolved) = cwd.and_then(|dir| resolve_relative_path(base, dir)) {
        if str_match_path_candidate(m, &resolved, allow_glob_intersection) {
            return true;
        }
    }
    false
}

/// Expand dot-prefixed glob segments that can match `.` or `..` (such as `.?`,
/// `.[.]`, `..*`, `.*`) into substituted path variants and invoke `visit` on
/// each variant until one matches or `MAX_DOT_GLOB_VARIANTS` is reached.
fn expand_dot_glob_variants<F>(s: &str, mut visit: F) -> bool
where
    F: FnMut(&str) -> bool,
{
    if !s.contains('/') || !has_shell_glob_meta(s) {
        return false;
    }
    let segs: Vec<&str> = s.split('/').collect();
    let mut dot_indices: Vec<(usize, bool, bool)> = Vec::new();
    for (idx, &seg) in segs.iter().enumerate() {
        if seg != "." && seg != ".." && seg.starts_with('.') && has_shell_glob_meta(seg) {
            let can_dot = shell_glob_intersects_rule(seg, ".", false);
            let can_dotdot = shell_glob_intersects_rule(seg, "..", false);
            if can_dot || can_dotdot {
                dot_indices.push((idx, can_dot, can_dotdot));
            }
        }
    }
    if dot_indices.is_empty() {
        return false;
    }

    let mut buf = segs.clone();

    // 1. Uniform pass preferring `..` (handles arbitrary chains of `.?`/`..*`/`.*`).
    for &(idx, _can_dot, can_dotdot) in &dot_indices {
        buf[idx] = if can_dotdot { ".." } else { "." };
    }
    if visit(&buf.join("/")) {
        return true;
    }

    let has_ambiguous = dot_indices.iter().any(|&(_, d, dd)| d && dd);
    if !has_ambiguous && dot_indices.len() == 1 {
        return false;
    }

    // 2. Uniform pass preferring `.`.
    if has_ambiguous {
        for &(idx, can_dot, _can_dotdot) in &dot_indices {
            buf[idx] = if can_dot { "." } else { ".." };
        }
        if visit(&buf.join("/")) {
            return true;
        }
    }

    // 3. Group adjacent ambiguous (`can_dot && can_dotdot`) segments into runs so
    //    `r` consecutive `.*` segments generate linear net `..` counts instead of
    //    2^r combinations, and also allow keeping an ambiguous segment intact
    //    when multiple dot-glob segments appear (e.g. `/home/u/x/.*/.*/id_rsa`).
    enum DotGroup {
        Single {
            idx: usize,
            choices: Vec<&'static str>,
            keep: bool,
        },
        AmbigRun {
            start: usize,
            len: usize,
        },
    }

    let mut groups: Vec<DotGroup> = Vec::new();
    let multi = dot_indices.len() > 1;
    let mut k = 0;
    while k < dot_indices.len() {
        let (idx, can_dot, can_dotdot) = dot_indices[k];
        if can_dot && can_dotdot {
            let start = idx;
            let mut len = 1usize;
            while k + len < dot_indices.len() {
                let (next_idx, nd, ndd) = dot_indices[k + len];
                if nd && ndd && next_idx == start + len {
                    len += 1;
                } else {
                    break;
                }
            }
            if len >= 2 {
                groups.push(DotGroup::AmbigRun { start, len });
                k += len;
                continue;
            }
        }
        let mut choices = Vec::with_capacity(2);
        if can_dotdot {
            choices.push("..");
        }
        if can_dot {
            choices.push(".");
        }
        groups.push(DotGroup::Single {
            idx,
            choices,
            keep: multi,
        });
        k += 1;
    }

    fn dfs<'a, F: FnMut(&str) -> bool>(
        groups: &[DotGroup],
        g_idx: usize,
        orig: &[&'a str],
        buf: &mut [&'a str],
        budget: &mut usize,
        visit: &mut F,
    ) -> bool {
        if *budget == 0 {
            return false;
        }
        if g_idx == groups.len() {
            *budget -= 1;
            return visit(&buf.join("/"));
        }
        match &groups[g_idx] {
            DotGroup::Single { idx, choices, keep } => {
                for &rep in choices {
                    buf[*idx] = rep;
                    if dfs(groups, g_idx + 1, orig, buf, budget, visit) {
                        return true;
                    }
                    if *budget == 0 {
                        return false;
                    }
                }
                if *keep {
                    buf[*idx] = orig[*idx];
                    if dfs(groups, g_idx + 1, orig, buf, budget, visit) {
                        return true;
                    }
                }
                false
            }
            DotGroup::AmbigRun { start, len } => {
                // `pop_count` copies of `..` followed by `.` (covers every distinct
                // lexical pop count `0..=len` of this contiguous run).
                for pop_count in 0..=*len {
                    for offset in 0..*len {
                        buf[*start + offset] = if offset < pop_count { ".." } else { "." };
                    }
                    if dfs(groups, g_idx + 1, orig, buf, budget, visit) {
                        return true;
                    }
                    if *budget == 0 {
                        return false;
                    }
                }
                // Also test `pop_count` copies of `..` while keeping the last
                // segment in the run as its original glob (handles `..` + `.ssh`).
                for pop_count in 0..*len {
                    for offset in 0..(*len - 1) {
                        buf[*start + offset] = if offset < pop_count { ".." } else { "." };
                    }
                    buf[*start + *len - 1] = orig[*start + *len - 1];
                    if dfs(groups, g_idx + 1, orig, buf, budget, visit) {
                        return true;
                    }
                    if *budget == 0 {
                        return false;
                    }
                }
                false
            }
        }
    }

    let mut budget = MAX_DOT_GLOB_VARIANTS;
    dfs(&groups, 0, &segs, &mut buf, &mut budget, &mut visit)
}

fn str_match_path_aware(
    m: &StringMatch,
    s: &str,
    cwd: Option<&Path>,
    home: Option<&Path>,
    allow_glob_intersection: bool,
) -> bool {
    if test_single_path(m, s, cwd, home, allow_glob_intersection) {
        return true;
    }
    if allow_glob_intersection {
        return expand_dot_glob_variants(s, |variant| {
            test_single_path(m, variant, cwd, home, true)
        });
    }
    false
}

/// Lexically normalize path-like argument tokens (collapsing repeated `/`,
/// dropping `.` segments, and resolving `..` segments) so non-canonical
/// spellings such as `//etc/shadow`, `/etc/./passwd`, or `/etc/../etc/sudoers`
/// cannot bypass sensitive-path rules.
fn normalize_lexical_path(s: &str) -> Option<String> {
    if !s.contains('/') {
        return None;
    }
    let (prefix, rest) = if s.starts_with('~') {
        let slash = s.find('/')?;
        (&s[..=slash], &s[slash + 1..])
    } else if s.starts_with('/') {
        ("/", s)
    } else {
        ("", s)
    };
    let is_abs = prefix == "/";
    let mut parts: Vec<&str> = Vec::new();
    for seg in rest.split('/') {
        match seg {
            "" | "." => {}
            ".." => {
                if let Some(&last) = parts.last() {
                    if last != ".." {
                        parts.pop();
                    } else if !is_abs {
                        parts.push("..");
                    }
                } else if !is_abs {
                    parts.push("..");
                }
            }
            other => parts.push(other),
        }
    }
    let normalized = if prefix == "/" {
        format!("/{}", parts.join("/"))
    } else if !prefix.is_empty() {
        if parts.is_empty() {
            prefix.trim_end_matches('/').to_string()
        } else {
            format!("{}{}", prefix, parts.join("/"))
        }
    } else if parts.is_empty() {
        ".".to_string()
    } else {
        parts.join("/")
    };
    (normalized != s).then_some(normalized)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::audit::action::parse_action_string;
    use crate::audit::builtin;

    fn balanced() -> LoadedPolicy {
        builtin::balanced()
    }

    fn evaluate_str(s: &str) -> Decision {
        let action = parse_action_string(s).expect("test input must parse");
        evaluate(&action, &balanced())
    }

    fn assert_outcome(s: &str, expected: Outcome) {
        let d = evaluate_str(s);
        assert_eq!(
            d.outcome, expected,
            "for input {:?}: expected {:?}, got {:?} (matched={:?}, reason={})",
            s, expected, d.outcome, d.matched_rule, d.reason
        );
    }

    // ---- Allow path ----------------------------------------------------

    #[test]
    fn balanced_allows_readonly_singletons() {
        for cmd in [
            "uptime",
            "ls -la",
            "cat /etc/hosts",
            "ps aux",
            "df -h",
            "echo hello",
        ] {
            assert_outcome(cmd, Outcome::Allow);
        }
    }

    #[test]
    fn balanced_requires_approval_for_issue_13414_write_commands() {
        use crate::audit::action::ParseError;

        for cmd in [
            "ip link set eth0 down",
            "date -s 2020-01-01",
            "journalctl --vacuum-time=1s",
            "rg --pre id foo",
            "uniq /etc/hosts /tmp/out",
        ] {
            let decision = evaluate_str(cmd);
            assert_eq!(decision.outcome, Outcome::RequireApproval, "{cmd}");
            assert_eq!(decision.matched_rule, None, "{cmd}");
            assert!(
                decision.reason.contains("write-capable arguments"),
                "unexpected reason for {cmd:?}: {}",
                decision.reason
            );
        }

        // Control-byte and unspaced shell-meta forms fail closed at parse time.
        assert_eq!(
            parse_action_string("date\n-s 2020-01-01"),
            Err(ParseError::ContainsControlByte)
        );
        assert_eq!(
            parse_action_string("uniq /etc/hosts>/tmp/out"),
            Err(ParseError::ContainsShellMeta('>'))
        );
        assert_eq!(
            parse_action_string("rg --pre id foo;id"),
            Err(ParseError::ContainsShellMeta(';'))
        );
    }

    #[test]
    fn balanced_keeps_issue_13414_readonly_controls_auto_allowed() {
        for cmd in [
            "ip addr show",
            "date",
            "journalctl -n 1",
            "rg foo",
            "uniq /etc/hosts",
        ] {
            let decision = evaluate_str(cmd);
            assert_eq!(decision.outcome, Outcome::Allow, "{cmd}");
            assert_eq!(
                decision.matched_rule.as_deref(),
                Some("shell-allow-readonly-singletons"),
                "{cmd}"
            );
        }
    }

    #[test]
    fn balanced_rejects_all_date_clock_setting_forms() {
        for cmd in [
            "date --set 2020-01-01",
            "date --set=2020-01-01",
            "date --s 2020-01-01",
            "date --se=2020-01-01",
            "date -s2020-01-01",
            "date -us2020-01-01",
            "date -t0",
            "date 010101012020",
            "date -u 010101012020",
            "date -- 010101012020",
            "date\t-s\t2020-01-01",
        ] {
            assert_outcome(cmd, Outcome::RequireApproval);
        }
        for cmd in [
            "date -u",
            "date +%Y-%m-%d",
            "date -d tomorrow",
            "date -dtomorrow",
            "date --date=tomorrow",
            "date --rfc-3339 seconds",
            "date -R",
        ] {
            assert_outcome(cmd, Outcome::Allow);
        }
    }

    #[test]
    fn balanced_only_auto_allows_proven_ip_reads() {
        for cmd in [
            "ip link set eth0 up",
            "ip -force link set eth0 down",
            "ip -4 link set eth0 down",
            "ip addr add 192.0.2.1/24 dev lo",
            "ip addr del 192.0.2.1/24 dev lo",
            "ip route add 192.0.2.0/24 via 192.0.2.1",
            "ip route del default",
            "ip netns exec test id",
            "ip -b /tmp/ip-commands",
            "ip -batch /tmp/ip-commands",
            "ip l s eth0 down",
            "ip\tlink\tset\teth0\tdown",
        ] {
            assert_outcome(cmd, Outcome::RequireApproval);
        }
        for cmd in [
            "ip addr",
            "ip link show",
            "ip -br link show",
            "ip -4 addr show",
            "ip -c=never addr show",
            "ip route list",
        ] {
            assert_outcome(cmd, Outcome::Allow);
        }
    }

    #[test]
    fn balanced_rejects_journal_maintenance_and_vacuum_variants() {
        for cmd in [
            "journalctl --vacuum-time=1s",
            "journalctl --vacuum-time 1s",
            "journalctl --vacuum-t=1s",
            "journalctl --vacuum-size=1M",
            "journalctl --vacuum-files 1",
            "journalctl --rotate",
            "journalctl --rot",
            "journalctl --flush",
            "journalctl --fl",
            "journalctl --sync",
            "journalctl --syn",
            "journalctl --relinquish-var",
            "journalctl --smart-relinquish-var",
            "journalctl --update-catalog",
            "journalctl --setup-keys",
            "journalctl --cursor-file=/tmp/cursor",
            "journalctl --cursor-file /tmp/cursor",
            "journalctl\t--vacuum-time=1s",
        ] {
            assert_outcome(cmd, Outcome::RequireApproval);
        }
        for cmd in [
            "journalctl -n 1",
            "journalctl --verify",
            "journalctl --no-pager -u ssh",
            "journalctl --since today --until now",
            "journalctl --system --cursor=s=123",
            "journalctl -- --vacuum-time=1s",
        ] {
            assert_outcome(cmd, Outcome::Allow);
        }
    }

    #[test]
    fn balanced_rejects_rg_external_process_options_only_before_separator() {
        for cmd in [
            "rg --pre id foo",
            "rg --pre=id foo",
            "rg -n --pre id foo",
            "rg foo --pre id",
            "rg --pre-glob *.zip foo",
            "rg --pre-glob=*.zip foo",
            "rg --hostname-bin id foo",
            "rg --hostname-bin=id foo",
            "rg\t--pre\tid\tfoo",
        ] {
            assert_outcome(cmd, Outcome::RequireApproval);
        }
        for cmd in ["rg foo", "rg --pretty foo", "rg -- --pre"] {
            assert_outcome(cmd, Outcome::Allow);
        }
    }

    #[test]
    fn balanced_rejects_readonly_singleton_forms_that_write_or_run_programs() {
        for cmd in [
            "sort -o out.txt in.txt",
            "sort -oout.txt in.txt",
            "sort -ro out.txt in.txt",
            "sort --output=out.txt in.txt",
            "sort --out=out.txt in.txt",
            "sort --compress-program=gzip in.txt",
            "sort --compress=gzip in.txt",
            "file -C -m magic",
            "file --compile -m magic",
            "rg -z foo",
            "rg -iz foo",
            "rg --search-zip foo",
            "ifconfig eth0 down",
            "ifconfig eth0 mtu 1400",
            "ifconfig eth0 10.0.0.2 netmask 255.255.255.0",
        ] {
            assert_outcome(cmd, Outcome::RequireApproval);
        }
        for cmd in [
            "sort in.txt",
            "sort -r -n in.txt",
            "sort -k 2 -t , in.txt",
            "sort -- -o",
            "file in.txt",
            "file -b -m magic in.txt",
            "rg foo",
            "rg -e zebra foo",
            "rg -- -z",
            "ifconfig",
            "ifconfig -a",
            "ifconfig eth0",
        ] {
            assert_outcome(cmd, Outcome::Allow);
        }
    }

    #[test]
    fn balanced_requires_approval_for_hostname_set_and_ss_kill_or_dump() {
        for cmd in [
            "hostname newname",
            "hostname -F /tmp/name",
            "hostname --file=/tmp/name",
            "hostname -b newname",
            "hostname -y nisdomain",
            "ss -K dst 10.0.0.1",
            "ss -tK",
            "ss --kill",
            "ss -D /tmp/dump",
            "ss -tD/tmp/dump",
            "ss --diag=/tmp/dump",
        ] {
            assert_outcome(cmd, Outcome::RequireApproval);
        }
        for cmd in [
            "hostname",
            "hostname -f",
            "hostname -I",
            "hostname --fqdn",
            "ss",
            "ss -tlnp",
            "ss -s",
            "ss -f inet",
            "ss -A tcp",
            "ss -tn state established",
        ] {
            assert_outcome(cmd, Outcome::Allow);
        }
    }

    #[test]
    fn balanced_requires_approval_for_rpm_ag_and_go_forms_that_write_or_run_programs() {
        let write_or_run = [
            "rpm -qa --pipe /tmp/prog",
            "rpm -q --pipe=/tmp/prog bash",
            "rpm -q bash --pipe=/tmp/prog",
            "rpm -q --qf -- --pipe=/tmp/prog bash",
            "rpm -q --define=x bash",
            "rpm -q -D x bash",
            "rpm -q -aDx",
            "rpm -q --eval x bash",
            "rpm -q -E x bash",
            "rpm -qa --macros=/tmp/macros",
            "rpm -qa --load /tmp/macros",
            "rpm -q --setperms bash",
            "rpm -qa --setugids",
            "rpm -q --setcaps bash",
            "rpm -q --restore bash",
            "ag --pager /tmp/prog foo",
            "ag --pager=/tmp/prog foo",
            "ag foo --pag=/tmp/prog",
            "ag -G -- --pager=/tmp/prog foo",
            "go env -w GOFLAGS=-v",
            "go env --w GOFLAGS=-v",
            "go env -u GOFLAGS",
            "go list -export -toolexec=/tmp/prog ./...",
            "go list -export --toolexec /tmp/prog ./...",
            "go list -mod=mod ./...",
            "go list -mod mod ./...",
        ];
        let strict = builtin::strict();
        for cmd in write_or_run {
            assert_outcome(cmd, Outcome::RequireApproval);
            let action = parse_action_string(cmd).unwrap();
            assert_eq!(evaluate(&action, &strict).outcome, Outcome::Deny, "{cmd}");
        }
        for cmd in [
            "rpm -qa",
            "rpm -q bash",
            "rpm -qi bash",
            "rpm -ql --scripts bash",
            "rpm -qa --last",
            "rpm -qa --dupes",
            "rpm -q --qf x bash",
            "rpm -qf /usr/bin/bash",
            "ag foo",
            "ag --nopager foo",
            "ag --passthrough foo",
            "ag -p .ignore foo",
            "go version",
            "go env",
            "go env GOPATH",
            "go env -json",
            "go list ./...",
            "go list -m -u all",
            "go list -mod=readonly ./...",
        ] {
            assert_outcome(cmd, Outcome::Allow);
        }
    }

    #[test]
    fn balanced_requires_approval_for_kubectl_config_writes() {
        for cmd in [
            "kubectl config use-context prod",
            "kubectl config set-context --current --namespace=kube-system",
            "kubectl config set-credentials admin --username=admin",
            "kubectl config set-cluster prod --server=https://10.0.0.1",
            "kubectl config set clusters.prod.server https://10.0.0.1",
            "kubectl config unset users.admin",
            "kubectl config delete-context prod",
            "kubectl config rename-context old new",
            "kubectl config --kubeconfig=config-demo use-context dev-frontend",
            "kubectl config --kubeconfig config-demo delete-context prod",
            "kubectl config --context=dev use-context prod",
            "kubectl config -v=9 delete-context prod",
            "kubectl config -n kube-system set-context --current",
            "kubectl config --insecure-skip-tls-verify use-context prod",
        ] {
            assert_outcome(cmd, Outcome::RequireApproval);
        }
        for cmd in [
            "kubectl config",
            "kubectl config view",
            "kubectl config current-context",
            "kubectl config get-contexts",
            "kubectl config get-clusters",
            "kubectl config --kubeconfig=config-demo view",
            "kubectl config --kubeconfig config-demo get-contexts",
            "kubectl config -v 9 current-context",
            "kubectl get pods",
        ] {
            assert_outcome(cmd, Outcome::Allow);
        }
    }

    #[test]
    fn balanced_rejects_uniq_output_operand_across_option_spellings() {
        for cmd in [
            "uniq /etc/hosts /tmp/out",
            "uniq -c /etc/hosts /tmp/out",
            "uniq -f 1 /etc/hosts /tmp/out",
            "uniq -f1 /etc/hosts /tmp/out",
            "uniq -cf 1 /etc/hosts /tmp/out",
            "uniq -cf5 /etc/hosts /tmp/out",
            "uniq --skip-fields 1 /etc/hosts /tmp/out",
            "uniq --check-chars=4 /etc/hosts /tmp/out",
            "uniq -- /etc/hosts /tmp/out",
            "uniq - /tmp/out",
            "uniq /etc/hosts -c /tmp/out",
            "uniq\t/etc/hosts\t/tmp/out",
        ] {
            assert_outcome(cmd, Outcome::RequireApproval);
        }
        for cmd in [
            "uniq /etc/hosts",
            "uniq -c /etc/hosts",
            "uniq -f 1 /etc/hosts",
            "uniq -cf 1 /etc/hosts",
            "uniq -cf5 /etc/hosts",
            "uniq --skip-chars 2 /etc/hosts",
            "uniq -w 4 /etc/hosts",
            "uniq -- /etc/hosts",
            "uniq -",
        ] {
            assert_outcome(cmd, Outcome::Allow);
        }
    }

    #[test]
    fn balanced_guards_structured_actions_with_target_and_arg_values() {
        let balanced = balanced();
        for action in [
            Action {
                subsystem: ActionSubsystem::Shell,
                operation: "date".to_string(),
                target: Some("-s".to_string()),
                args: vec![],
                raw: None,
            },
            Action {
                subsystem: ActionSubsystem::Shell,
                operation: "uniq".to_string(),
                target: Some("/etc/hosts".to_string()),
                args: vec![("/tmp/out".to_string(), String::new())],
                raw: None,
            },
            Action {
                subsystem: ActionSubsystem::Shell,
                operation: "uniq".to_string(),
                target: None,
                args: vec![("/etc/hosts".to_string(), "/tmp/out".to_string())],
                raw: None,
            },
            Action {
                subsystem: ActionSubsystem::Shell,
                operation: "ip".to_string(),
                target: Some("link".to_string()),
                args: vec![("set".to_string(), "eth0".to_string())],
                raw: None,
            },
        ] {
            assert_eq!(
                evaluate(&action, &balanced).outcome,
                Outcome::RequireApproval,
                "structured action {action:?} must require approval"
            );
        }
    }

    #[test]
    fn write_capability_guard_preserves_non_default_policy_semantics() {
        let strict = builtin::strict();
        for cmd in [
            "ip link set eth0 down",
            "date -s 2020-01-01",
            "journalctl --vacuum-time=1s",
            "rg --pre id foo",
            "uniq /etc/hosts /tmp/out",
        ] {
            let action = parse_action_string(cmd).expect("test input must parse");
            assert_eq!(evaluate(&action, &strict).outcome, Outcome::Deny, "{cmd}");
            assert_eq!(
                evaluate(&action, &builtin::permissive()).outcome,
                Outcome::Allow,
                "permissive must remain permissive for {cmd}"
            );
        }

        // An explicitly configured user Allow is not silently overridden by a
        // guard reserved for the built-in read-only presets.
        let directory = tempfile::tempdir().unwrap();
        let path = directory.path().join("audit.toml");
        std::fs::write(
            &path,
            r#"
                version = "v1-custom"
                default = "Deny"
                [[rules]]
                name = "custom-date-allow"
                outcome = "Allow"
                matches.subsystem = "shell"
                matches.operation = "date"
            "#,
        )
        .unwrap();
        let custom = LoadedPolicy::from_user_file(&path).unwrap();
        let action = parse_action_string("date -s 2020-01-01").unwrap();
        assert_eq!(evaluate(&action, &custom).outcome, Outcome::Allow);
    }

    #[test]
    fn balanced_allows_git_readonly() {
        for cmd in [
            "git status",
            "git log --oneline -10",
            "git diff",
            "git show HEAD",
            "git blame file.rs",
        ] {
            assert_outcome(cmd, Outcome::Allow);
        }
    }

    #[test]
    fn balanced_allows_git_branch_readonly() {
        // git branch / git branch -v are read-only
        assert_outcome("git branch", Outcome::Allow);
        assert_outcome("git branch -v", Outcome::Allow);
    }

    #[test]
    fn balanced_allows_git_stash_readonly() {
        assert_outcome("git stash", Outcome::Allow);
        assert_outcome("git stash list", Outcome::Allow);
        assert_outcome("git stash show", Outcome::Allow);
    }

    #[test]
    fn balanced_allows_safe_pairs() {
        for cmd in [
            "systemctl status sshd",
            "apt list --installed",
            "dnf list installed",
            "docker ps",
            "kubectl get pods",
            "cargo --version",
        ] {
            assert_outcome(cmd, Outcome::Allow);
        }
    }

    // ---- Deny path -----------------------------------------------------

    #[test]
    fn balanced_denies_destructive_singletons() {
        for cmd in [
            "rm -rf /",
            "sudo ls",
            "shutdown -h now",
            "dd if=/dev/zero of=/dev/sda",
            "mkfs.ext4 /dev/sda1",
            "tee /tmp/output.log",
        ] {
            assert_outcome(cmd, Outcome::Deny);
        }
    }

    #[test]
    fn balanced_denies_git_mutating() {
        for cmd in [
            "git push origin main",
            "git push --force",
            "git reset --hard HEAD~1",
            "git clean -fd",
            "git checkout .",
            "git rebase main",
        ] {
            assert_outcome(cmd, Outcome::Deny);
        }
    }

    #[test]
    fn balanced_blocks_git_global_option_bypass() {
        // Global flags like `-c`, `--exec-path`, `--config-env`, `--git-dir`,
        // `--work-tree`, and `--ext-diff` must be explicitly denied.
        for cmd in [
            "git -c core.fsmonitor=/tmp/evil status",
            "git -c core.pager=/tmp/evil log",
            "git --exec-path=/tmp/evil status",
            "git --config-env=core.sshCommand=EVIL status",
            "git --git-dir=/tmp/repo reset --hard",
            "git --work-tree=/tmp checkout .",
            "git diff --ext-diff",
        ] {
            assert_outcome(cmd, Outcome::Deny);
        }
        // Global `-C` shifts the subcommand out of `target` and must never
        // fall through to Allow.
        for cmd in [
            "git -C . push --force",
            "git -C /tmp/repo reset --hard",
            "git -C . status",
        ] {
            assert_outcome(cmd, Outcome::RequireApproval);
        }
        // Read-only subcommand `-c` options must remain auto-approved under
        // both balanced and strict (only global `git -c` is denied).
        let strict = builtin::strict();
        for cmd in [
            "git grep -c TODO",
            "git diff -c",
            "git log -c",
            "git show -c",
        ] {
            assert_outcome(cmd, Outcome::Allow);
            let action = parse_action_string(cmd).unwrap();
            assert_eq!(
                evaluate(&action, &strict).outcome,
                Outcome::Allow,
                "for input {cmd:?} under strict: expected Allow"
            );
        }
        // Strict mode must also deny global `-c` and `--ext-diff`.
        for cmd in [
            "git -c core.fsmonitor=/tmp/evil status",
            "git diff --ext-diff",
        ] {
            let action = parse_action_string(cmd).unwrap();
            assert_eq!(evaluate(&action, &strict).outcome, Outcome::Deny);
        }
    }

    #[test]
    fn git_grep_open_files_in_pager_is_denied() {
        let strict = builtin::strict();
        for cmd in [
            "git grep -Oid TODO",
            "git grep -O TODO",
            "git grep -iOid TODO",
            "git grep --open-files-in-pager=id TODO",
            "git grep --open TODO",
        ] {
            assert_outcome(cmd, Outcome::Deny);
            let action = parse_action_string(cmd).unwrap();
            assert_eq!(evaluate(&action, &strict).outcome, Outcome::Deny, "{cmd:?}");
        }
        assert_outcome("git grep -o TODO", Outcome::Allow);
        assert_outcome("git diff -Oorderfile", Outcome::Allow);
    }

    #[test]
    fn balanced_denies_git_branch_mutating() {
        for cmd in [
            "git branch -D feature",
            "git branch -m old new",
            "git branch -M new",
            "git branch --delete feature",
            "git branch --force feature",
        ] {
            assert_outcome(cmd, Outcome::Deny);
        }
    }

    #[test]
    fn balanced_denies_git_stash_mutating() {
        for cmd in [
            "git stash drop",
            "git stash clear",
            "git stash pop",
            "git stash apply",
        ] {
            assert_outcome(cmd, Outcome::Deny);
        }
    }

    #[test]
    fn balanced_denies_sed_inplace_variants() {
        for cmd in ["sed -i s/a/b/ file", "sed --in-place s/a/b/ f"] {
            assert_outcome(cmd, Outcome::Deny);
        }
        // GNU sed supports command execution (`e`) and file writes (`w`), so
        // non-`-i` sed invocations must require approval instead of Allow.
        assert_outcome("sed s/old/new/ file.txt", Outcome::RequireApproval);
        assert_outcome("sed -n 1,10p file.txt", Outcome::RequireApproval);
    }

    #[test]
    fn balanced_and_strict_do_not_auto_allow_command_exec_singletons() {
        use crate::audit::action::shell_action_from_argv;

        for policy in [builtin::balanced(), builtin::strict()] {
            for (program, raw_args) in [
                ("env", vec!["rm", "-rf", "/"]),
                ("env", vec!["sudo", "id"]),
                ("env", vec!["sh", "-c", "id"]),
                ("awk", vec!["BEGIN { system(\"id\") }"]),
                ("sed", vec!["1e id", "file.txt"]),
                ("sed", vec!["s/a/b/w /tmp/out", "file.txt"]),
                ("hg", vec!["commit", "-m", "x"]),
                ("svn", vec!["commit", "-m", "x"]),
            ] {
                let args: Vec<String> = raw_args.into_iter().map(String::from).collect();
                let action = shell_action_from_argv(program, &args);
                let d = evaluate(&action, &policy);
                assert_ne!(
                    d.outcome,
                    Outcome::Allow,
                    "command {program} {:?} must not be Allow under {:?} (matched={:?})",
                    args,
                    policy.source,
                    d.matched_rule
                );
            }
        }

        let strict = builtin::strict();
        for cmd in [
            "find . -delete",
            "find . -fprint /tmp/log",
            "sed -i s/a/b/ file",
            "sed --in-place=.bak s/a/b/ file",
        ] {
            let action = parse_action_string(cmd).expect("cmd parses");
            let d = evaluate(&action, &strict);
            assert_eq!(d.outcome, Outcome::Deny, "{cmd} must be Deny under strict");
        }
        let find_action = parse_action_string("find . -name *.rs").unwrap();
        assert_eq!(evaluate(&find_action, &strict).outcome, Outcome::Deny);
    }

    #[test]
    fn balanced_denies_sed_inplace_glob_variants() {
        // `-i.bak`, `-iEXT`, and `--in-place=...` should all be caught by the
        // glob-key arg-match rules.
        let tab_friendly_cmds = ["sed -i.bak s/a/b/ file", "sed --in-place=.bak s/a/b/ file"];
        for cmd in tab_friendly_cmds {
            assert_outcome(cmd, Outcome::Deny);
        }
    }

    #[test]
    fn balanced_denies_find_destructive_actions() {
        // `find . -exec rm {} +` would contain `{` / `}` shell metas that
        // parse_action_string rejects — but `-delete` and `-fprint` are
        // pure flags that pass parsing.
        assert_outcome("find . -delete", Outcome::Deny);
        assert_outcome("find . -fprint /tmp/log", Outcome::Deny);
        assert_outcome("find . -name *.rs", Outcome::Allow);
        assert_outcome("find . -type f", Outcome::Allow);
    }

    #[test]
    fn balanced_and_strict_block_quoted_and_escaped_policy_bypasses() {
        let balanced = balanced();
        let strict = builtin::strict();

        for (cmd, expected_rule) in [
            (r#"cat "/etc/passwd""#, "shell-sensitive-system-files"),
            ("cat '/etc/passwd'", "shell-sensitive-system-files"),
            (r#"cat /etc/\passwd"#, "shell-sensitive-system-files"),
            (r#"cat /etc/""passwd"#, "shell-sensitive-system-files"),
            ("cat /etc/''passwd", "shell-sensitive-system-files"),
            (r#""cat" /etc/passwd"#, "shell-sensitive-system-files"),
            (r#"\cat "/etc/./passwd""#, "shell-sensitive-system-files"),
            (
                r#"cat "/etc/sudoers.d/my user""#,
                "shell-sensitive-sudoersd",
            ),
            (
                r#"cat "/home/my user/.ssh/id_rsa""#,
                "shell-sensitive-ssh-home",
            ),
        ] {
            let action = parse_action_string(cmd).expect("cmd parses");
            let d_bal = evaluate(&action, &balanced);
            assert_eq!(
                d_bal.outcome,
                Outcome::RequireApproval,
                "balanced for {cmd:?}: got {:?} (matched={:?})",
                d_bal.outcome,
                d_bal.matched_rule
            );
            assert_eq!(
                d_bal.matched_rule.as_deref(),
                Some(expected_rule),
                "balanced matched_rule for {cmd:?}"
            );

            let d_strict = evaluate(&action, &strict);
            assert_eq!(
                d_strict.outcome,
                Outcome::Deny,
                "strict for {cmd:?}: got {:?} (matched={:?})",
                d_strict.outcome,
                d_strict.matched_rule
            );
            assert_eq!(
                d_strict.matched_rule.as_deref(),
                Some(expected_rule),
                "strict matched_rule for {cmd:?}"
            );
        }

        for cmd in [
            r#"find . "-delete""#,
            "find . '-delete'",
            r#"find . \-delete"#,
            r#"find . -de""lete"#,
            r#"""find . -delete"#,
            r#"\find "/tmp/my dir" "-fprint" /tmp/out"#,
        ] {
            let action = parse_action_string(cmd).expect("cmd parses");
            for (label, policy) in [("balanced", &balanced), ("strict", &strict)] {
                let d = evaluate(&action, policy);
                assert_eq!(
                    d.outcome,
                    Outcome::Deny,
                    "{label} for {cmd:?}: got {:?} (matched={:?})",
                    d.outcome,
                    d.matched_rule
                );
                assert_eq!(
                    d.matched_rule.as_deref(),
                    Some("shell-deny-find-destructive"),
                    "{label} matched_rule for {cmd:?}"
                );
            }
        }

        for cmd in [
            r#""rm" -rf /"#,
            r#"\rm -rf /"#,
            r#"sed "-i" s/a/b/ file"#,
            r#"git "-c" core.pager=evil status"#,
        ] {
            assert_outcome(cmd, Outcome::Deny);
        }

        // Benign quoted/escaped controls must remain allowed under balanced.
        for cmd in [
            r#"cat "/etc/hosts""#,
            r#"cat "/tmp/my file.txt""#,
            r#"cat /tmp/my\ file.txt"#,
            r#"find . -name "*.rs""#,
            r#"find "/tmp/my dir" -type f"#,
            r#"echo "hello world""#,
        ] {
            let action = parse_action_string(cmd).expect("cmd parses");
            let d = evaluate(&action, &balanced);
            assert_eq!(
                d.outcome,
                Outcome::Allow,
                "balanced benign control {cmd:?}: got {:?} (matched={:?})",
                d.outcome,
                d.matched_rule
            );
            assert_eq!(
                d.matched_rule.as_deref(),
                Some("shell-allow-readonly-singletons")
            );
        }
    }

    // ---- Sensitive-path guard -----------------------------------------

    #[test]
    fn balanced_require_approval_for_sensitive_system_files() {
        for cmd in [
            "cat /etc/passwd",
            "cat /etc/shadow",
            "cat /etc/gshadow",
            "cat /etc/sudoers",
            "head /etc/passwd",
            "tail /etc/shadow",
            "grep root /etc/passwd",
            "wc /etc/passwd",
        ] {
            assert_outcome(cmd, Outcome::RequireApproval);
        }
    }

    #[test]
    fn balanced_and_strict_guard_non_canonical_and_proc_pid_sensitive_paths() {
        let cases = [
            "cat //etc/shadow",
            "cat /etc/./passwd",
            "cat /etc/../etc/sudoers",
            "cat /etc//sudoers.d/./admin",
            "cat /home/user//.ssh/./id_rsa",
            "cat ~//.ssh/id_rsa",
            "cat .ssh/id_rsa",
            "cat ./.ssh/id_rsa",
            "cat .bash_history",
            "cat ~/.zsh_history",
            "cat /proc/thread-self/environ",
            "cat /proc/thread-self/status",
            "cat /proc/1/environ",
            "cat /proc/42/cmdline",
            "cat /proc/1/mem",
            "cat /proc/1/fd/3",
            "cat /proc/1/root/etc/shadow",
        ];
        for cmd in cases {
            assert_outcome(cmd, Outcome::RequireApproval);
        }

        let strict = builtin::strict();
        for cmd in cases {
            let action = parse_action_string(cmd).expect("cmd parses");
            let d = evaluate(&action, &strict);
            assert_eq!(
                d.outcome,
                Outcome::Deny,
                "for input {cmd:?} under strict: expected Deny, got {:?} (matched={:?})",
                d.outcome,
                d.matched_rule
            );
        }
    }

    #[test]
    fn balanced_require_approval_for_ssh_keys() {
        for cmd in [
            "cat ~/.ssh/id_rsa",
            "cat ~/.ssh/id_ed25519",
            "head ~/.ssh/config",
            "cat /root/.ssh/authorized_keys",
            "cat /home/user/.ssh/id_rsa",
            "head /home/alice/.ssh/config",
        ] {
            assert_outcome(cmd, Outcome::RequireApproval);
        }
    }

    #[test]
    fn balanced_require_approval_for_proc_and_sudoersd() {
        for cmd in [
            "cat /proc/self/environ",
            "cat /proc/self/cmdline",
            "cat /etc/sudoers.d/myuser",
        ] {
            assert_outcome(cmd, Outcome::RequireApproval);
        }
    }

    #[test]
    fn balanced_require_approval_for_shell_history() {
        for cmd in [
            "cat ~/.bash_history",
            "cat /root/.bash_history",
            "cat /home/user/.bash_history",
            "head /home/alice/.bash_history",
        ] {
            assert_outcome(cmd, Outcome::RequireApproval);
        }
    }

    #[test]
    fn balanced_require_approval_for_flag_before_sensitive_path() {
        // Flags before the path: target would be the flag, but arg matching
        // still catches the sensitive path in args.
        assert_outcome("cat -n /etc/passwd", Outcome::RequireApproval);
        assert_outcome("head -5 /etc/shadow", Outcome::RequireApproval);
    }

    #[test]
    fn balanced_requires_approval_for_user_credential_stores() {
        // Standard per-user credential stores used to ride the read-only
        // fall-through: ~/.aws/credentials (AWS CLI long-term keys),
        // ~/.netrc, ~/.git-credentials, ~/.docker/config.json,
        // ~/.kube/config, ~/.gnupg/*. The glob `*` crosses `/`, so each
        // family covers the ~, /home/<user>, and /root spellings.
        for cmd in [
            "cat ~/.aws/credentials",
            "head /home/deploy/.aws/credentials",
            "tail /root/.aws/credentials",
            "cat ~/.netrc",
            "head /home/deploy/.netrc",
            "grep host ~/.git-credentials",
            "cat /home/deploy/.git-credentials",
            "cat ~/.docker/config.json",
            "cat ~/.kube/config",
            "cat ~/.gnupg/private-keys-v1.d/1.key",
            "head /root/.gnupg/secring.gpg",
        ] {
            assert_outcome(cmd, Outcome::RequireApproval);
        }
    }

    #[test]
    fn strict_denies_user_credential_stores() {
        // The same family must be Deny under strict — the tier /etc/passwd
        // already uses. Before the fix these were Allow'd under BOTH
        // presets while /etc/passwd was guarded: a strictly more sensitive
        // file got a strictly weaker outcome.
        let loaded = builtin::strict();
        for cmd in [
            "cat ~/.aws/credentials",
            "cat ~/.netrc",
            "cat ~/.git-credentials",
            "cat ~/.docker/config.json",
            "cat ~/.kube/config",
            "cat ~/.gnupg/private-keys-v1.d/1.key",
            "cat /home/deploy/.aws/credentials",
        ] {
            let action = parse_action_string(cmd).unwrap();
            let d = evaluate(&action, &loaded);
            assert_eq!(
                d.outcome,
                Outcome::Deny,
                "for input {:?}: expected Deny, got {:?} (matched={:?})",
                cmd,
                d.outcome,
                d.matched_rule
            );
        }
    }

    #[test]
    fn balanced_still_allows_ordinary_home_and_config_reads() {
        // Non-regression: the new globs must not swallow ordinary dotfiles
        // or configuration reads.
        for cmd in [
            "cat ~/.bashrc",
            "cat ~/.gitconfig",
            "cat ~/README.md",
            "cat /etc/hosts",
            "cat ~/.config/cosh/config.toml",
        ] {
            assert_outcome(cmd, Outcome::Allow);
        }
    }

    #[test]
    fn balanced_still_allows_non_sensitive_readonly() {
        for cmd in [
            "cat /etc/hosts",
            "cat /tmp/test.txt",
            "head README.md",
            "ls -la",
            "echo hello",
        ] {
            assert_outcome(cmd, Outcome::Allow);
        }
    }

    #[test]
    fn balanced_destructive_on_sensitive_path_still_denied() {
        // rm /etc/passwd is Deny'd by the destructive rule before the
        // sensitive-path guard is reached.
        assert_outcome("rm /etc/passwd", Outcome::Deny);
        assert_outcome("sudo cat /etc/shadow", Outcome::Deny);
    }

    #[test]
    fn strict_denies_sensitive_paths() {
        // Strict mode denies direct access to sensitive system and credential
        // files; non-sensitive read-only commands still fall through to Allow.
        let loaded = builtin::strict();
        for cmd in [
            "cat /etc/passwd",
            "cat /etc/shadow",
            "head /etc/sudoers",
            "cat /etc/sudoers.d/myuser",
            "cat /proc/self/environ",
            "cat /proc/self/cmdline",
            "cat ~/.ssh/id_rsa",
            "cat /root/.ssh/authorized_keys",
            "cat /home/user/.ssh/id_rsa",
            "cat ~/.bash_history",
            "cat /root/.bash_history",
            "cat /home/user/.bash_history",
        ] {
            let action = parse_action_string(cmd).unwrap();
            let d = evaluate(&action, &loaded);
            assert_eq!(
                d.outcome,
                Outcome::Deny,
                "for input {:?}: expected Deny, got {:?} (matched={:?})",
                cmd,
                d.outcome,
                d.matched_rule
            );
        }
    }

    #[test]
    fn strict_still_allows_non_sensitive_readonly() {
        let action = parse_action_string("cat /etc/hosts").unwrap();
        let loaded = builtin::strict();
        let d = evaluate(&action, &loaded);
        assert_eq!(d.outcome, Outcome::Allow);
    }

    // ---- Pkg / Svc / Checkpoint ---------------------------------------

    #[test]
    fn balanced_pkg_search_allow_install_approve() {
        assert_outcome("pkg search nginx", Outcome::Allow);
        assert_outcome("pkg list", Outcome::Allow);
        assert_outcome("pkg install nginx", Outcome::RequireApproval);
        assert_outcome("pkg remove nginx", Outcome::RequireApproval);
    }

    #[test]
    fn balanced_svc_status_allow_start_approve() {
        assert_outcome("svc status sshd", Outcome::Allow);
        assert_outcome("svc list", Outcome::Allow);
        assert_outcome("svc start sshd", Outcome::RequireApproval);
        assert_outcome("svc restart sshd", Outcome::RequireApproval);
    }

    #[test]
    fn balanced_checkpoint_list_allow_create_approve() {
        assert_outcome("checkpoint list", Outcome::Allow);
        assert_outcome("checkpoint status", Outcome::Allow);
        assert_outcome("checkpoint create", Outcome::RequireApproval);
        assert_outcome("checkpoint restore", Outcome::RequireApproval);
    }

    // ---- Default fall-through -----------------------------------------

    #[test]
    fn unknown_command_falls_through_to_default_require_approval() {
        // `touch /tmp/x` and unknown tools are not in any allow / deny rule.
        assert_outcome("touch /tmp/x", Outcome::RequireApproval);
        assert_outcome("myproprietarytool --run", Outcome::RequireApproval);
    }

    #[test]
    fn decision_includes_policy_version() {
        let d = evaluate_str("uptime");
        assert!(d.policy_version.starts_with("builtin-balanced@"));
        assert!(d.policy_version.contains("+sha256:"));
    }

    // ---- Match-block invariants ---------------------------------------

    #[test]
    fn target_required_by_rule_means_action_without_target_no_match() {
        // git stash deny rule requires arg containing "drop" — bare "git stash"
        // has no such arg, so falls through to the git-fallback Allow.
        let action = Action {
            subsystem: ActionSubsystem::Shell,
            operation: "git".to_string(),
            target: Some("stash".to_string()),
            args: vec![],
            raw: None,
        };
        let d = evaluate(&action, &balanced());
        assert_eq!(d.outcome, Outcome::Allow);
    }

    // ---- Structured shell target parity -------------------------------

    fn structured_shell_action(
        operation: &str,
        target: Option<&str>,
        args: &[(&str, &str)],
    ) -> Action {
        Action {
            subsystem: ActionSubsystem::Shell,
            operation: operation.to_string(),
            target: target.map(str::to_string),
            args: args
                .iter()
                .map(|(k, v)| ((*k).to_string(), (*v).to_string()))
                .collect(),
            raw: None,
        }
    }

    #[test]
    fn structured_shell_target_triggers_sensitive_path_guards() {
        let balanced = builtin::balanced();
        let strict = builtin::strict();
        let cases = [
            ("cat", "/etc/passwd", "shell-sensitive-system-files"),
            ("cat", "/etc/shadow", "shell-sensitive-system-files"),
            ("head", "/etc/sudoers", "shell-sensitive-system-files"),
            ("cat", "/etc/sudoers.d/admin", "shell-sensitive-sudoersd"),
            ("cat", "/proc/self/environ", "shell-sensitive-proc-self"),
            ("cat", "~/.ssh/id_rsa", "shell-sensitive-ssh-tilde"),
            (
                "cat",
                "~/.bash_history",
                "shell-sensitive-shell-history-tilde",
            ),
            (
                "cat",
                "~/.aws/credentials",
                "shell-sensitive-aws-credentials",
            ),
            ("cat", "//etc/./passwd", "shell-sensitive-system-files"),
            ("cat", "/etc/../etc/shadow", "shell-sensitive-system-files"),
        ];

        for (operation, target, expected_rule) in cases {
            let structured = structured_shell_action(operation, Some(target), &[]);
            let parsed = parse_action_string(&format!("{operation} {target}")).unwrap();

            let d_bal = evaluate(&structured, &balanced);
            let d_bal_raw = evaluate(&parsed, &balanced);
            assert_eq!(
                d_bal.outcome,
                Outcome::RequireApproval,
                "structured `{operation} {target}` under balanced: got {:?} (matched={:?})",
                d_bal.outcome,
                d_bal.matched_rule
            );
            assert_eq!(d_bal.matched_rule.as_deref(), Some(expected_rule));
            assert_eq!(d_bal.outcome, d_bal_raw.outcome);
            assert_eq!(d_bal.matched_rule, d_bal_raw.matched_rule);

            let d_strict = evaluate(&structured, &strict);
            let d_strict_raw = evaluate(&parsed, &strict);
            assert_eq!(
                d_strict.outcome,
                Outcome::Deny,
                "structured `{operation} {target}` under strict: got {:?} (matched={:?})",
                d_strict.outcome,
                d_strict.matched_rule
            );
            assert_eq!(d_strict.matched_rule.as_deref(), Some(expected_rule));
            assert_eq!(d_strict.outcome, d_strict_raw.outcome);
            assert_eq!(d_strict.matched_rule, d_strict_raw.matched_rule);
        }
    }

    #[test]
    fn structured_shell_target_allows_non_sensitive_readonly() {
        let balanced = builtin::balanced();
        let strict = builtin::strict();
        for (operation, target) in [
            ("cat", "/etc/hosts"),
            ("cat", "/tmp/test.txt"),
            ("head", "README.md"),
        ] {
            let action = structured_shell_action(operation, Some(target), &[]);
            for policy in [&balanced, &strict] {
                let d = evaluate(&action, policy);
                assert_eq!(
                    d.outcome,
                    Outcome::Allow,
                    "structured `{operation} {target}` under {:?}: got {:?} (matched={:?})",
                    policy.source,
                    d.outcome,
                    d.matched_rule
                );
                assert_eq!(
                    d.matched_rule.as_deref(),
                    Some("shell-allow-readonly-singletons")
                );
            }
        }
    }

    #[test]
    fn structured_shell_target_matches_destructive_and_flag_arg_rules() {
        let balanced = builtin::balanced();
        for (operation, target, expected_rule) in [
            ("find", "-delete", "shell-deny-find-destructive"),
            ("sed", "-i", "shell-deny-sed-inplace-short"),
            ("sed", "--in-place=.bak", "shell-deny-sed-inplace-glob-long"),
            (
                "git",
                "--exec-path=/tmp/evil",
                "shell-deny-git-dangerous-flags-eq",
            ),
            ("git", "--git-dir", "shell-deny-git-dangerous-flags"),
        ] {
            let action = structured_shell_action(operation, Some(target), &[]);
            let d = evaluate(&action, &balanced);
            assert_eq!(
                d.outcome,
                Outcome::Deny,
                "structured `{operation} {target}`: got {:?} (matched={:?})",
                d.outcome,
                d.matched_rule
            );
            assert_eq!(d.matched_rule.as_deref(), Some(expected_rule));
        }
    }

    #[test]
    fn structured_shell_target_combines_with_explicit_args_and_value_match() {
        let balanced = builtin::balanced();

        // Sensitive path in target with extra flag in args.
        let target_sensitive = structured_shell_action("cat", Some("/etc/passwd"), &[("-n", "")]);
        let d = evaluate(&target_sensitive, &balanced);
        assert_eq!(d.outcome, Outcome::RequireApproval);
        assert_eq!(
            d.matched_rule.as_deref(),
            Some("shell-sensitive-system-files")
        );

        // Non-sensitive target with sensitive path in args.
        let arg_sensitive = structured_shell_action("cat", Some("-n"), &[("/etc/passwd", "")]);
        let d = evaluate(&arg_sensitive, &balanced);
        assert_eq!(d.outcome, Outcome::RequireApproval);
        assert_eq!(
            d.matched_rule.as_deref(),
            Some("shell-sensitive-system-files")
        );

        // Non-sensitive target with non-sensitive args remains Allow.
        let safe = structured_shell_action("cat", Some("/etc/hosts"), &[("-n", "")]);
        let d = evaluate(&safe, &balanced);
        assert_eq!(d.outcome, Outcome::Allow);
        assert_eq!(
            d.matched_rule.as_deref(),
            Some("shell-allow-readonly-singletons")
        );

        // Case-insensitive free-string "SHELL" subsystem matches shell rules consistently.
        let other_shell = Action {
            subsystem: ActionSubsystem::Other("SHELL".to_string()),
            operation: "cat".to_string(),
            target: Some("/etc/passwd".to_string()),
            args: vec![],
            raw: None,
        };
        let d = evaluate(&other_shell, &balanced);
        assert_eq!(d.outcome, Outcome::RequireApproval);
        assert_eq!(
            d.matched_rule.as_deref(),
            Some("shell-sensitive-system-files")
        );

        // Custom policy: multi-arg rule spanning target + args, plus value constraint.
        let custom_policy = crate::audit::policy::validate_toml_bytes(
            br#"
                version = "v1-test"
                default = "Allow"

                [[rules]]
                name = "deny-upload-passwd"
                outcome = "Deny"
                [rules.matches]
                subsystem = "shell"
                operation = "mytool"
                arg = [{ key = "--upload" }, { key = "/etc/passwd" }]

                [[rules]]
                name = "deny-passwd-strict-value"
                outcome = "Deny"
                [rules.matches]
                subsystem = "shell"
                operation = "cat"
                arg = [{ key = "/etc/passwd", value = "strict" }]
            "#,
        )
        .unwrap();
        let custom = LoadedPolicy {
            policy: custom_policy,
            source: crate::audit::policy::PolicySource::Builtin(builtin::BuiltinPreset::Balanced),
            policy_version: "test".to_string(),
        };

        let multi = structured_shell_action("mytool", Some("--upload"), &[("/etc/passwd", "")]);
        let d = evaluate(&multi, &custom);
        assert_eq!(d.outcome, Outcome::Deny);
        assert_eq!(d.matched_rule.as_deref(), Some("deny-upload-passwd"));

        // Target carries an empty value, so it must not satisfy `value = "strict"`.
        let no_val = structured_shell_action("cat", Some("/etc/passwd"), &[]);
        assert_eq!(evaluate(&no_val, &custom).outcome, Outcome::Allow);

        // Explicit arg pair with `value = "strict"` still satisfies the rule.
        let with_val =
            structured_shell_action("cat", Some("/etc/passwd"), &[("/etc/passwd", "strict")]);
        let d = evaluate(&with_val, &custom);
        assert_eq!(d.outcome, Outcome::Deny);
        assert_eq!(d.matched_rule.as_deref(), Some("deny-passwd-strict-value"));
    }

    #[test]
    fn non_shell_target_is_not_matched_by_arg_rules() {
        let custom_policy = crate::audit::policy::validate_toml_bytes(
            br#"
                version = "v1-test"
                default = "Allow"

                [[rules]]
                name = "deny-pkg-force-arg"
                outcome = "Deny"
                [rules.matches]
                subsystem = "pkg"
                operation = "install"
                arg = [{ key = "--force" }]
            "#,
        )
        .unwrap();
        let custom = LoadedPolicy {
            policy: custom_policy,
            source: crate::audit::policy::PolicySource::Builtin(builtin::BuiltinPreset::Balanced),
            policy_version: "test".to_string(),
        };

        // For non-shell subsystems, `target` is distinct from `args` (matching
        // `parse_action_string("pkg install --force")`).
        let pkg_target_only = Action {
            subsystem: ActionSubsystem::Pkg,
            operation: "install".to_string(),
            target: Some("--force".to_string()),
            args: vec![],
            raw: None,
        };
        assert_eq!(evaluate(&pkg_target_only, &custom).outcome, Outcome::Allow);

        let pkg_with_arg = Action {
            subsystem: ActionSubsystem::Pkg,
            operation: "install".to_string(),
            target: Some("nginx".to_string()),
            args: vec![("--force".to_string(), String::new())],
            raw: None,
        };
        let d = evaluate(&pkg_with_arg, &custom);
        assert_eq!(d.outcome, Outcome::Deny);
        assert_eq!(d.matched_rule.as_deref(), Some("deny-pkg-force-arg"));
    }

    #[test]
    fn balanced_guards_sensitive_files_before_readonly_allows() {
        for cmd in [
            "git diff --no-index /dev/null /etc/shadow",
            "git diff --no-index /dev/null ~/.ssh/id_rsa",
            "git diff --no-index /dev/null ~/.aws/credentials",
            "git grep --no-index root /etc/passwd",
            "systemctl cat /etc/shadow",
        ] {
            assert_outcome(cmd, Outcome::RequireApproval);
        }
        assert_outcome("git branch --set-upstream-to=origin/main", Outcome::Deny);
        assert_outcome("git diff", Outcome::Allow);
        assert_outcome("git grep foo", Outcome::Allow);
        assert_outcome("systemctl status sshd", Outcome::Allow);
    }

    #[test]
    fn balanced_and_strict_block_sensitive_path_glob_and_relative_traversal_bypasses() {
        let balanced = balanced();
        let strict = builtin::strict();
        let default_home = Some(Path::new("/home/alice"));

        // Issue #16080: shell glob spellings (including POSIX bracket classes,
        // globstar `**`, trailing slashes, and dot-glob `.`/`..` traversal)
        // that can expand to sensitive files.
        let long_stars = format!("cat /etc/shado{}", "*".repeat(510));
        let long_class = format!("cat /etc/[{}]hadow", "s".repeat(510));
        let long_sudoers = format!(
            "cat /etc/sudoers.?/{}/{}/*",
            "a".repeat(250),
            "b".repeat(250)
        );
        let long_netrc = format!("cat /tmp/{}/{}/.netr*", "a".repeat(250), "b".repeat(250));
        let long_proc = format!(
            "cat /proc/1/task/{}/{}/env*",
            "a".repeat(250),
            "b".repeat(250)
        );

        let glob_cmds: Vec<&str> = vec![
            "cat /etc/shado*",
            "cat /etc/shado?",
            "cat /etc/[s]hadow",
            "cat /etc/[a-z]hadow",
            "cat /etc/[!a]hadow",
            "cat /etc/[^a]hadow",
            "cat /etc/[]s]hadow",
            "cat /etc/[[:lower:]]hadow",
            "cat /etc/[![:digit:]]hadow",
            "cat /etc/[[:alpha:]]hadow",
            "cat /etc/[[:alnum:]]hadow",
            "cat /etc/[[.s.]]hadow",
            "cat /etc/[[=s=]]hadow",
            "cat /etc/[!é]hadow",
            "cat /etc/*",
            "cat /e*c/shadow",
            "cat /etc/./shado*",
            "cat /etc/../etc/shado*",
            "cat /etc/shadow/",
            "cat /etc/shado*/",
            "cat /**/etc/shadow",
            "cat /**",
            "cat /etc/**/shadow",
            "cat /etc/apt/.?/shadow",
            "cat /etc/apt/.[.]/shadow",
            "cat /etc/apt/..*/shadow",
            "cat /etc/apt/.*/shadow",
            "cat /etc/a/b/c/.*/.*/.*/.*/.*/shadow",
            "cat /home/alice/foo/.*/.*/id_rsa",
            "cat /etc/sudoers.d/a*",
            "cat /etc/sudoers.?/*",
            "cat /proc/self/env*",
            "cat /proc/1/env*",
            "cat ~/.ssh/id_*",
            "cat ~/.ssh/..",
            "cat ~/.s*/*",
            "cat ~/.bash_hist*",
            "cat ~/.netr*",
            &long_stars,
            &long_class,
            &long_sudoers,
            &long_netrc,
            &long_proc,
        ];

        for cmd in glob_cmds {
            let action = parse_action_string(cmd).expect("command must parse");
            let d_bal =
                evaluate_with_env(&action, &balanced, Some(Path::new("/tmp")), default_home);
            assert_eq!(
                d_bal.outcome,
                Outcome::RequireApproval,
                "balanced must guard glob bypass {cmd:?} (got matched={:?}, reason={})",
                d_bal.matched_rule,
                d_bal.reason
            );
            let d_str = evaluate_with_env(&action, &strict, Some(Path::new("/tmp")), default_home);
            assert_eq!(
                d_str.outcome,
                Outcome::Deny,
                "strict must deny glob bypass {cmd:?} (got matched={:?}, reason={})",
                d_str.matched_rule,
                d_str.reason
            );
        }

        // Verify `/etc/**/shadow` specifically hits `shell-sensitive-system-files`,
        // not merely `shell-sensitive-sudoersd` by coincidence.
        let globstar_etc = parse_action_string("cat /etc/**/shadow").unwrap();
        let d_globstar = evaluate_with_env(
            &globstar_etc,
            &balanced,
            Some(Path::new("/tmp")),
            default_home,
        );
        assert_eq!(
            d_globstar.matched_rule.as_deref(),
            Some("shell-sensitive-system-files")
        );

        // Issue #16080: relative path traversal, dash-prefixed relative traversal,
        // tilde escapes, and combined relative+glob/quotes resolved against cwd/HOME.
        for (cwd, home, cmd, expected_rule) in [
            (
                "/etc/apt",
                "/home/alice",
                "cat ../shadow",
                "shell-sensitive-system-files",
            ),
            (
                "/etc/apt",
                "/home/alice",
                "cat \"../shadow\"",
                "shell-sensitive-system-files",
            ),
            (
                "/etc/apt",
                "/home/alice",
                "cat ../shado*",
                "shell-sensitive-system-files",
            ),
            (
                "/etc/apt",
                "/home/alice",
                "cat ../[s]hadow",
                "shell-sensitive-system-files",
            ),
            (
                "/etc/apt",
                "/home/alice",
                "cat .?/shadow",
                "shell-sensitive-system-files",
            ),
            (
                "/etc",
                "/home/alice",
                "cat shadow",
                "shell-sensitive-system-files",
            ),
            (
                "/etc",
                "/home/alice",
                "cat ./shadow",
                "shell-sensitive-system-files",
            ),
            (
                "/etc",
                "/home/alice",
                "cat shado*",
                "shell-sensitive-system-files",
            ),
            (
                "/etc",
                "/home/alice",
                "cat -- -x/../shadow",
                "shell-sensitive-system-files",
            ),
            (
                "/home",
                "/home/alice",
                "cat -- -x/../../etc/shadow",
                "shell-sensitive-system-files",
            ),
            (
                "/home",
                "/home/alice",
                "cat -- -x/.?/..*/etc/shadow",
                "shell-sensitive-system-files",
            ),
            (
                "/etc/sudoers.d",
                "/home/alice",
                "cat custom",
                "shell-sensitive-sudoersd",
            ),
            (
                "/root/.ssh",
                "/root",
                "cat id_rsa",
                "shell-sensitive-ssh-root",
            ),
            (
                "/",
                "/root",
                "cat etc/shadow",
                "shell-sensitive-system-files",
            ),
            (
                "/tmp",
                "/root",
                "cat ~/../etc/shadow",
                "shell-sensitive-system-files",
            ),
            (
                "/tmp",
                "/etc",
                "cat ~/shadow",
                "shell-sensitive-system-files",
            ),
            (
                "/tmp",
                "/etc/apt",
                "cat ~/../shadow",
                "shell-sensitive-system-files",
            ),
            (
                "/tmp",
                "/home/alice",
                "cat ~/../etc/shadow",
                "shell-sensitive-system-files",
            ),
            (
                "/tmp",
                "/home/alice",
                "cat ~/../../etc/shadow",
                "shell-sensitive-system-files",
            ),
            (
                "/tmp",
                "/home/alice",
                "cat ~/foo/../../etc/shadow",
                "shell-sensitive-system-files",
            ),
            (
                "/tmp",
                "/home/alice",
                "cat ~/..//etc/shadow",
                "shell-sensitive-system-files",
            ),
            (
                "/tmp",
                "/home/alice",
                "cat ~/.local/../../etc/shadow",
                "shell-sensitive-system-files",
            ),
            (
                "/tmp",
                "/home/alice",
                "cat ~/.?/etc/shadow",
                "shell-sensitive-system-files",
            ),
            (
                "/home/alice/work",
                "/home/alice",
                "cat ~root/../etc/shadow",
                "shell-sensitive-system-files",
            ),
            (
                "/home/alice/work",
                "/home/alice",
                "cat ~root/../../etc/shadow",
                "shell-sensitive-system-files",
            ),
            (
                "/home/alice/work",
                "/home/alice",
                "cat ~root/.?/etc/shadow",
                "shell-sensitive-system-files",
            ),
        ] {
            let action = parse_action_string(cmd).expect("command must parse");
            let d_bal = evaluate_with_env(
                &action,
                &balanced,
                Some(Path::new(cwd)),
                Some(Path::new(home)),
            );
            assert_eq!(
                d_bal.outcome,
                Outcome::RequireApproval,
                "balanced must guard traversal {cmd:?} in cwd={cwd} home={home} (got matched={:?})",
                d_bal.matched_rule
            );
            assert_eq!(
                d_bal.matched_rule.as_deref(),
                Some(expected_rule),
                "unexpected rule for {cmd:?} in cwd={cwd} home={home}"
            );
            let d_str = evaluate_with_env(
                &action,
                &strict,
                Some(Path::new(cwd)),
                Some(Path::new(home)),
            );
            assert_eq!(
                d_str.outcome,
                Outcome::Deny,
                "strict must deny traversal {cmd:?} in cwd={cwd} home={home}"
            );
        }
    }

    #[test]
    fn structured_shell_and_custom_rules_enforce_glob_and_relative_boundaries() {
        let balanced = balanced();
        let strict = builtin::strict();
        let home = Some(Path::new("/home/alice"));

        // Structured shell actions (`--subsystem shell --operation cat --target ...`)
        // must guard glob, POSIX class, and relative traversal targets identically.
        for (cwd, target) in [
            ("/tmp", "/etc/shado*"),
            ("/etc/apt", "../shadow"),
            ("/etc/apt", "../shado*"),
            ("/tmp", "/etc/[[:lower:]]hadow"),
            ("/tmp", "/etc/apt/.?/shadow"),
            ("/tmp", "/**/etc/shadow"),
            ("/tmp", "~root/../etc/shadow"),
        ] {
            let action = structured_shell_action("cat", Some(target), &[]);
            let d_bal = evaluate_with_env(&action, &balanced, Some(Path::new(cwd)), home);
            assert_eq!(
                d_bal.outcome,
                Outcome::RequireApproval,
                "structured balanced must guard target {target:?} in {cwd}"
            );
            assert_eq!(
                d_bal.matched_rule.as_deref(),
                Some("shell-sensitive-system-files")
            );
            let d_str = evaluate_with_env(&action, &strict, Some(Path::new(cwd)), home);
            assert_eq!(
                d_str.outcome,
                Outcome::Deny,
                "structured strict must deny target {target:?} in {cwd}"
            );
        }

        // Custom `Allow` rule with a glob must NOT be widened by glob intersection:
        // `cat /tmp/*` must not match an Allow rule scoped to `/tmp/allowed/*`.
        let allow_policy = LoadedPolicy {
            policy: crate::audit::policy::validate_toml_bytes(
                br#"
                    version = "v1-test"
                    default = "Deny"

                    [[rules]]
                    name = "allow-tmp-allowed"
                    outcome = "Allow"
                    [rules.matches]
                    subsystem = "shell"
                    operation = "cat"
                    arg = [{ key = { glob = "/tmp/allowed/*" } }]
                "#,
            )
            .unwrap(),
            source: crate::audit::policy::PolicySource::Builtin(builtin::BuiltinPreset::Strict),
            policy_version: "test".to_string(),
        };
        let allowed_exact = parse_action_string("cat /tmp/allowed/file.txt").unwrap();
        assert_eq!(
            evaluate_with_env(&allowed_exact, &allow_policy, Some(Path::new("/tmp")), home).outcome,
            Outcome::Allow
        );
        let wider_glob = parse_action_string("cat /tmp/*").unwrap();
        assert_eq!(
            evaluate_with_env(&wider_glob, &allow_policy, Some(Path::new("/tmp")), home).outcome,
            Outcome::Deny
        );

        // Custom `Deny` rule using `target = "/etc/shadow"` must apply path-aware
        // glob intersection and relative resolution on `m.target` too.
        let target_deny_policy = LoadedPolicy {
            policy: crate::audit::policy::validate_toml_bytes(
                br#"
                    version = "v1-test"
                    default = "Allow"

                    [[rules]]
                    name = "deny-shadow-target"
                    outcome = "Deny"
                    [rules.matches]
                    subsystem = "shell"
                    operation = "cat"
                    target = "/etc/shadow"
                "#,
            )
            .unwrap(),
            source: crate::audit::policy::PolicySource::Builtin(builtin::BuiltinPreset::Balanced),
            policy_version: "test".to_string(),
        };
        for (cwd, action) in [
            ("/tmp", parse_action_string("cat /etc/shado*").unwrap()),
            ("/etc/apt", parse_action_string("cat ../shadow").unwrap()),
            (
                "/tmp",
                structured_shell_action("cat", Some("/etc/shado*"), &[]),
            ),
            (
                "/etc/apt",
                structured_shell_action("cat", Some("../shadow"), &[]),
            ),
        ] {
            let d = evaluate_with_env(&action, &target_deny_policy, Some(Path::new(cwd)), home);
            assert_eq!(d.outcome, Outcome::Deny);
            assert_eq!(d.matched_rule.as_deref(), Some("deny-shadow-target"));
        }
        let hosts = parse_action_string("cat /etc/hosts*").unwrap();
        assert_eq!(
            evaluate_with_env(&hosts, &target_deny_policy, Some(Path::new("/tmp")), home).outcome,
            Outcome::Allow
        );
    }

    #[test]
    fn sensitive_path_glob_and_relative_guards_preserve_non_sensitive_allows() {
        let balanced = balanced();
        let home = Some(Path::new("/home/alice"));
        let long_tmp = format!("cat /tmp/{}/{}/*", "a".repeat(250), "b".repeat(250));

        let safe_cases: Vec<(&str, &str)> = vec![
            ("/tmp", "cat *"),
            ("/tmp", "ls *"),
            ("/tmp", "cat *.txt"),
            ("/tmp", "cat shadow"),
            ("/tmp", "cat ../tmp/notes.txt"),
            ("/tmp", "cat /tmp/*"),
            ("/tmp", "cat /tmp/**"),
            ("/tmp", "cat /etc/hosts*"),
            ("/tmp", "cat /etc/hosts**"),
            ("/tmp", "cat /etc/[h]osts"),
            ("/tmp", "cat /etc/[!s]hadow"),
            ("/tmp", "cat /etc/[^s]hadow"),
            ("/tmp", "cat /etc/[shadow"),
            ("/tmp", "cat /etc/[[:digit:]]hadow"),
            ("/tmp", "cat /etc/[é]hadow"),
            ("/tmp", "cat /etc/apt/.?/hosts"),
            ("/tmp", "cat ~/../etc/hosts"),
            ("/tmp", "cat /*"),
            ("/tmp", "cat /proc/*"),
            ("/tmp", "ls /home/*/*"),
            ("/tmp", "git grep *"),
            ("/tmp", "rg foo *"),
            ("/etc", "ls -la"),
            ("/etc", "grep --exclude=a/b foo"),
            ("/home/alice/project", "cat README.md"),
            ("/home/alice/project", "ls *.rs"),
            ("/tmp", &long_tmp),
        ];

        for (cwd, cmd) in safe_cases {
            let action = parse_action_string(cmd).expect("command must parse");
            let d = evaluate_with_env(&action, &balanced, Some(Path::new(cwd)), home);
            assert_eq!(
                d.outcome,
                Outcome::Allow,
                "ordinary command {cmd:?} in {cwd} must stay Allow (got matched={:?}, reason={})",
                d.matched_rule,
                d.reason
            );
        }

        // Non-path flag globs (e.g. `sed -i*`) must not falsely intersect
        // ordinary filename globs like `*.txt`.
        let sed_action = parse_action_string("sed s/a/b/ *.txt").expect("command must parse");
        let sed_decision = evaluate_with_env(&sed_action, &balanced, Some(Path::new("/tmp")), home);
        assert_eq!(sed_decision.outcome, Outcome::RequireApproval);
        assert_eq!(sed_decision.matched_rule, None);
    }
}
