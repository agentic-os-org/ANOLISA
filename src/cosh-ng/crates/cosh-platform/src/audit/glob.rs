//! Tiny glob matcher: `*` (any sequence including empty) and `?`
//! (exactly one byte). No regex, no character classes, no escaping —
//! see `docs/audit-design.md` §3.3 ("not regex, avoid ReDoS").
//!
//! Iterative DP. O(n · m) time, no recursion → safe against adversarial
//! patterns like `********...`.

use std::collections::VecDeque;

/// Match `s` against `pat`. Returns true on a full match.
pub fn glob_match(pat: &str, s: &str) -> bool {
    glob_match_bytes(pat.as_bytes(), s.as_bytes())
}

fn glob_match_bytes(pat: &[u8], s: &[u8]) -> bool {
    let n = pat.len();
    let m = s.len();
    // dp[i][j] = pat[..i] matches s[..j]
    let mut dp = vec![vec![false; m + 1]; n + 1];
    dp[0][0] = true;
    // Pattern of leading `*`s can match an empty string.
    for i in 1..=n {
        if pat[i - 1] == b'*' {
            dp[i][0] = dp[i - 1][0];
        }
    }
    for i in 1..=n {
        for j in 1..=m {
            let pc = pat[i - 1];
            if pc == b'*' {
                // `*` either consumes nothing (dp[i-1][j]) or one more byte (dp[i][j-1]).
                dp[i][j] = dp[i - 1][j] || dp[i][j - 1];
            } else if pc == b'?' || pc == s[j - 1] {
                dp[i][j] = dp[i - 1][j - 1];
            }
        }
    }
    dp[n][m]
}

/// Maximum product-automaton states explored by `shell_glob_intersects_rule`.
/// Bit-packed at 1 bit per state (128 KiB ceiling), comfortably covering valid
/// `PATH_MAX` (4096-byte) paths against policy rules while bounding adversarial
/// memory and CPU. Inputs exceeding this budget fail closed unless a literal
/// prefix contradicts the policy pattern.
const MAX_PRODUCT_STATES: usize = 1_048_576;

/// Return true if `s` contains any POSIX shell pathname expansion metacharacter.
pub(crate) fn has_shell_glob_meta(s: &str) -> bool {
    s.bytes().any(|b| matches!(b, b'*' | b'?' | b'['))
}

#[derive(Debug, Clone, PartialEq, Eq)]
enum ShellAtom {
    Literal(u8),
    /// `*`: zero or more non-`/` bytes (cannot match leading `.` at segment start).
    Star,
    /// Trailing `**` segment: zero or more bytes across `/` (respects `FNM_PERIOD`).
    GlobStar,
    /// `**/` segment: zero or more non-dot directory segments ending in `/`.
    GlobStarSlash,
    /// `?`: one non-`/` byte (cannot match leading `.` at segment start).
    AnyNonSlash,
    /// `[...]`: one non-`/` byte in the bitmap (cannot match leading `.` at segment start).
    Class([u64; 4]),
}

impl ShellAtom {
    fn set_bit(bits: &mut [u64; 4], b: u8) {
        bits[(b / 64) as usize] |= 1u64 << (b % 64);
    }

    fn has_bit(bits: &[u64; 4], b: u8) -> bool {
        (bits[(b / 64) as usize] & (1u64 << (b % 64))) != 0
    }

    fn allows(&self, b: u8, at_seg_start: bool) -> bool {
        match self {
            ShellAtom::Literal(c) => *c == b,
            ShellAtom::Star | ShellAtom::AnyNonSlash => b != b'/' && !(at_seg_start && b == b'.'),
            ShellAtom::GlobStar | ShellAtom::GlobStarSlash => {
                b != 0 && !(at_seg_start && (b == b'/' || b == b'.'))
            }
            ShellAtom::Class(bits) => {
                b != b'/' && !(at_seg_start && b == b'.') && Self::has_bit(bits, b)
            }
        }
    }
}

struct BitSet {
    words: Vec<u64>,
}

impl BitSet {
    fn new(bits: usize) -> Self {
        Self {
            words: vec![0u64; bits.div_ceil(64)],
        }
    }

    /// Mark `idx` as visited; returns `true` if it was newly inserted.
    fn insert(&mut self, idx: usize) -> bool {
        let word = &mut self.words[idx >> 6];
        let mask = 1u64 << (idx & 63);
        let is_new = (*word & mask) == 0;
        *word |= mask;
        is_new
    }
}

fn parse_shell_glob(pat: &[u8]) -> Vec<ShellAtom> {
    let mut atoms = Vec::with_capacity(pat.len().min(4096));
    let mut failed_outer = Vec::new();
    let mut i = 0;
    while i < pat.len() {
        match pat[i] {
            b'*' => {
                let start = i;
                while i < pat.len() && pat[i] == b'*' {
                    i += 1;
                }
                let star_count = i - start;
                let at_seg_start = start == 0 || pat[start - 1] == b'/';
                let at_seg_end = i == pat.len() || pat[i] == b'/';
                if star_count >= 2 && at_seg_start && at_seg_end {
                    if i < pat.len() && pat[i] == b'/' {
                        // Consume the trailing `/` of `**/`.
                        i += 1;
                        if !matches!(atoms.last(), Some(ShellAtom::GlobStarSlash)) {
                            atoms.push(ShellAtom::GlobStarSlash);
                        }
                    } else {
                        // Trailing `**`: subsumes any immediately preceding `**/`.
                        if matches!(atoms.last(), Some(ShellAtom::GlobStarSlash)) {
                            atoms.pop();
                        }
                        if !matches!(atoms.last(), Some(ShellAtom::GlobStar)) {
                            atoms.push(ShellAtom::GlobStar);
                        }
                    }
                } else if !matches!(atoms.last(), Some(ShellAtom::Star)) {
                    atoms.push(ShellAtom::Star);
                }
            }
            b'?' => {
                atoms.push(ShellAtom::AnyNonSlash);
                i += 1;
            }
            b'[' => {
                if let Some((class_bits, next_i)) = parse_char_class(pat, i, &mut failed_outer) {
                    atoms.push(ShellAtom::Class(class_bits));
                    i = next_i;
                } else {
                    // Unclosed `[` is treated literally by POSIX shells.
                    atoms.push(ShellAtom::Literal(b'['));
                    i += 1;
                }
            }
            c => {
                atoms.push(ShellAtom::Literal(c));
                i += 1;
            }
        }
    }
    atoms
}

fn find_nested_close(pat: &[u8], search_from: usize, delim: u8) -> Option<usize> {
    let mut k = search_from;
    while k < pat.len() {
        if pat[k] == delim && k + 1 < pat.len() && pat[k + 1] == b']' {
            return Some(k);
        }
        if pat[k] == b'[' || pat[k] == b']' {
            return None;
        }
        k += 1;
    }
    None
}

fn apply_posix_class(name: &[u8], bits: &mut [u64; 4]) {
    let pred: fn(u8) -> bool = match name {
        b"alnum" => |b| b.is_ascii_alphanumeric(),
        b"alpha" => |b| b.is_ascii_alphabetic(),
        b"ascii" => |b| b.is_ascii(),
        b"blank" => |b| matches!(b, b' ' | b'\t'),
        b"cntrl" => |b| b.is_ascii_control(),
        b"digit" => |b| b.is_ascii_digit(),
        b"graph" => |b| b.is_ascii_graphic(),
        b"lower" => |b| b.is_ascii_lowercase(),
        b"print" => |b| (0x20..=0x7e).contains(&b),
        b"punct" => |b| b.is_ascii_punctuation(),
        b"space" => |b| matches!(b, b' ' | b'\t' | b'\n' | b'\x0b' | b'\x0c' | b'\r'),
        b"upper" => |b| b.is_ascii_uppercase(),
        b"word" => |b| b.is_ascii_alphanumeric() || b == b'_',
        b"xdigit" => |b| b.is_ascii_hexdigit(),
        _ => return,
    };
    for b in 0u8..=127u8 {
        if pred(b) {
            ShellAtom::set_bit(bits, b);
        }
    }
}

fn set_byte_range(bits: &mut [u64; 4], lo: u8, hi: u8) {
    if lo <= hi {
        for ch in lo..=hi {
            ShellAtom::set_bit(bits, ch);
        }
    }
}

fn parse_range_rhs(pat: &[u8], dash_pos: usize) -> Option<(u8, usize)> {
    if dash_pos + 1 >= pat.len() || pat[dash_pos] != b'-' || pat[dash_pos + 1] == b']' {
        return None;
    }
    let rhs = dash_pos + 1;
    if pat[rhs] == b'[' && rhs + 1 < pat.len() && pat[rhs + 1] == b'.' {
        if let Some(end) = find_nested_close(pat, rhs + 3, b'.') {
            return (end == rhs + 3).then_some((pat[rhs + 2], end + 2));
        }
    }
    Some((pat[rhs], rhs + 1))
}

fn parse_char_class(
    pat: &[u8],
    start: usize,
    failed_outer: &mut Vec<bool>,
) -> Option<([u64; 4], usize)> {
    let mut i = start + 1;
    if i >= pat.len() {
        return None;
    }
    let negated = if pat[i] == b'!' || pat[i] == b'^' {
        i += 1;
        true
    } else {
        false
    };
    let mut bits = [0u64; 4];
    let mut first = true;
    let mut visited_outer = Vec::new();
    while i < pat.len() {
        if !first && !failed_outer.is_empty() && failed_outer[i] {
            for p in visited_outer {
                failed_outer[p] = true;
            }
            return None;
        }
        let c = pat[i];
        if c == b']' && !first {
            if negated {
                for word in &mut bits {
                    *word = !*word;
                }
            }
            // POSIX pathname expansion never matches `/` or NUL inside `[...]`.
            bits[0] &= !1u64; // clear NUL (0)
            bits[0] &= !(1u64 << b'/');
            return Some((bits, i + 1));
        }
        if !first {
            visited_outer.push(i);
        }
        first = false;
        // Nested POSIX bracket elements: `[:class:]`, `[.c.]`, `[=c=]`.
        if c == b'[' && i + 1 < pat.len() {
            match pat[i + 1] {
                b':' => {
                    if let Some(end) = find_nested_close(pat, i + 2, b':') {
                        apply_posix_class(&pat[i + 2..end], &mut bits);
                        i = end + 2;
                        continue;
                    }
                }
                b'=' => {
                    if let Some(end) = find_nested_close(pat, i + 3, b'=') {
                        if end == i + 3 {
                            ShellAtom::set_bit(&mut bits, pat[i + 2]);
                        }
                        i = end + 2;
                        continue;
                    }
                }
                b'.' => {
                    if let Some(end) = find_nested_close(pat, i + 3, b'.') {
                        if end == i + 3 {
                            let lo = pat[i + 2];
                            let next = end + 2;
                            if let Some((hi, after_hi)) = parse_range_rhs(pat, next) {
                                set_byte_range(&mut bits, lo, hi);
                                i = after_hi;
                            } else {
                                ShellAtom::set_bit(&mut bits, lo);
                                i = next;
                            }
                        } else {
                            i = end + 2;
                        }
                        continue;
                    }
                }
                _ => {}
            }
        }
        if let Some((hi, after_hi)) = parse_range_rhs(pat, i + 1) {
            set_byte_range(&mut bits, c, hi);
            i = after_hi;
        } else {
            ShellAtom::set_bit(&mut bits, c);
            i += 1;
        }
    }
    if failed_outer.is_empty() {
        failed_outer.resize(pat.len(), false);
    }
    for p in visited_outer {
        failed_outer[p] = true;
    }
    None
}

fn literal_prefix_contradicts(atoms: &[ShellAtom], rule: &[u8], rule_is_glob: bool) -> bool {
    let mut idx = 0usize;
    while idx < atoms.len() && idx < rule.len() {
        let ShellAtom::Literal(a) = atoms[idx] else {
            return false;
        };
        let r = rule[idx];
        if rule_is_glob && (r == b'*' || r == b'?') {
            return false;
        }
        if a != r {
            return true;
        }
        idx += 1;
    }
    !rule_is_glob
        && idx == rule.len()
        && idx < atoms.len()
        && matches!(atoms[idx], ShellAtom::Literal(_))
}

/// Check whether a POSIX shell pathname glob `shell_pat` can expand to any path
/// matched by policy pattern `rule_pat`.
///
/// Enforces POSIX `FNM_PATHNAME | FNM_PERIOD` semantics on `shell_pat`, plus
/// standalone `**` / `**/` globstar segments (zsh / bash `shopt -s globstar`):
/// - `*`, `?`, and `[...]` never match `/`.
/// - `*`, `?`, `[...]`, and `**` never match a leading `.` at the start of a
///   path segment (so `/tmp/*` and `/tmp/**` do not falsely intersect `*.netrc`
///   or `*.ssh/*`).
///
/// When `rule_is_glob` is true and `rule_pat` starts with `*.` (e.g.
/// `*.netrc`, `*.bash_history`, `*.ssh/*`), the leading `*` is treated as an
/// optional directory prefix ending at a segment boundary so ordinary non-dot
/// globs like `/tmp/*` cannot falsely trigger hidden-file suffix rules.
pub(crate) fn shell_glob_intersects_rule(
    shell_pat: &str,
    rule_pat: &str,
    rule_is_glob: bool,
) -> bool {
    let atoms = parse_shell_glob(shell_pat.as_bytes());
    let rule = rule_pat.as_bytes();
    let n = atoms.len();
    let m = rule.len();

    // For exact rules, every non-zero-width atom must consume one byte of
    // `rule`, so patterns with more required atoms than `rule.len()` can never
    // match (and surviving patterns satisfy `n <= 2*m + 1`).
    if !rule_is_glob {
        let min_consumed = atoms
            .iter()
            .filter(|a| {
                !matches!(
                    a,
                    ShellAtom::Star | ShellAtom::GlobStar | ShellAtom::GlobStarSlash
                )
            })
            .count();
        if min_consumed > m {
            return false;
        }
    }

    let stride_j = m + 1;
    let total_states = (n + 1).checked_mul(stride_j).and_then(|v| v.checked_mul(2));
    let Some(total_states) = total_states.filter(|&s| s <= MAX_PRODUCT_STATES) else {
        // Adversarial pattern exceeding state budget: fail closed unless its
        // literal prefix already contradicts the policy pattern.
        return !literal_prefix_contradicts(&atoms, rule, rule_is_glob);
    };

    let leading_dot_rule = rule_is_glob && rule.starts_with(b"*.");

    // Product automaton BFS over (shell_idx, rule_idx, at_seg_start).
    let mut visited = BitSet::new(total_states);
    let mut queue = VecDeque::new();

    let state_id =
        |i: usize, j: usize, seg: bool| -> usize { ((i * stride_j + j) << 1) | usize::from(seg) };

    let start = state_id(0, 0, true);
    visited.insert(start);
    queue.push_back((0usize, 0usize, true));

    while let Some((i, j, seg)) = queue.pop_front() {
        if i == n && j == m {
            return true;
        }

        // Epsilon transition: skip shell `*` / `**` (anytime) or `**/` (only at
        // segment start so a consumed directory name must end with `/`).
        if i < n
            && match atoms[i] {
                ShellAtom::Star | ShellAtom::GlobStar => true,
                ShellAtom::GlobStarSlash => seg,
                _ => false,
            }
        {
            let sid = state_id(i + 1, j, seg);
            if visited.insert(sid) {
                queue.push_back((i + 1, j, seg));
            }
        }

        // Epsilon transition: skip rule `*`.
        // For leading `*.` hidden-file rules, the leading `*` may only finish at
        // a path segment boundary (`seg == true`) so `.netrc` etc. matches a
        // hidden file/dir name rather than an arbitrary suffix like `/tmp/a.netrc`.
        if rule_is_glob && j < m && rule[j] == b'*' && !(leading_dot_rule && j == 0 && !seg) {
            let sid = state_id(i, j + 1, seg);
            if visited.insert(sid) {
                queue.push_back((i, j + 1, seg));
            }
        }

        if i == n || j == m {
            continue;
        }

        let next_i = if matches!(
            atoms[i],
            ShellAtom::Star | ShellAtom::GlobStar | ShellAtom::GlobStarSlash
        ) {
            i
        } else {
            i + 1
        };
        let next_j = if rule_is_glob && rule[j] == b'*' {
            j
        } else {
            j + 1
        };

        // Determine if there is a shared non-`/` byte and/or `/` byte that both
        // `atoms[i]` and `rule[j]` can consume.
        let (can_slash, can_non_slash) = shared_byte_classes(&atoms[i], rule[j], rule_is_glob, seg);

        if can_slash {
            let sid = state_id(next_i, next_j, true);
            if visited.insert(sid) {
                queue.push_back((next_i, next_j, true));
            }
        }
        if can_non_slash {
            let sid = state_id(next_i, next_j, false);
            if visited.insert(sid) {
                queue.push_back((next_i, next_j, false));
            }
        }
    }

    false
}

fn shared_byte_classes(
    atom: &ShellAtom,
    rule_byte: u8,
    rule_is_glob: bool,
    at_seg_start: bool,
) -> (bool, bool) {
    if rule_is_glob && (rule_byte == b'*' || rule_byte == b'?') {
        // Rule wildcard accepts any single byte (including `/`).
        match atom {
            ShellAtom::Literal(b'/') => (true, false),
            ShellAtom::Literal(_) => (false, true),
            ShellAtom::Star | ShellAtom::AnyNonSlash => (false, true),
            ShellAtom::GlobStar | ShellAtom::GlobStarSlash => {
                if at_seg_start {
                    (false, true)
                } else {
                    (true, true)
                }
            }
            ShellAtom::Class(bits) => {
                // Check if any non-`/` (and non-`.` at segment start) byte is set.
                let has_any = (1u8..=127u8).any(|b| {
                    b != b'/' && !(at_seg_start && b == b'.') && ShellAtom::has_bit(bits, b)
                }) || bits[2] != 0
                    || bits[3] != 0;
                (false, has_any)
            }
        }
    } else {
        // Rule expects the exact byte `rule_byte`.
        if !atom.allows(rule_byte, at_seg_start) {
            (false, false)
        } else if rule_byte == b'/' {
            (true, false)
        } else {
            (false, true)
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn exact_match() {
        assert!(glob_match("foo", "foo"));
        assert!(!glob_match("foo", "bar"));
        assert!(!glob_match("foo", "foobar"));
    }

    #[test]
    fn star_wildcard() {
        assert!(glob_match("mkfs*", "mkfs.ext4"));
        assert!(glob_match("mkfs*", "mkfs"));
        assert!(!glob_match("mkfs*", "lsblk"));
        assert!(glob_match("*-delete*", "find / -delete"));
        assert!(glob_match("*", ""));
        assert!(glob_match("*", "anything"));
    }

    #[test]
    fn question_wildcard() {
        assert!(glob_match("a?c", "abc"));
        assert!(!glob_match("a?c", "ac"));
        assert!(!glob_match("a?c", "abbc"));
    }

    #[test]
    fn multiple_stars() {
        assert!(glob_match("a*b*c", "axxxbyyyc"));
        assert!(glob_match("a*b*c", "abc"));
        assert!(!glob_match("a*b*c", "abx"));
    }

    #[test]
    fn does_not_recurse_on_adversarial_pattern() {
        // Many stars must not blow the stack — DP handles it linearly.
        let pat: String = "*".repeat(50) + "abc";
        assert!(glob_match(&pat, "xxxxxxxxxxabc"));
        assert!(!glob_match(&pat, "xxxxxxxxxxabd"));
    }

    #[test]
    fn shell_glob_intersects_exact_sensitive_paths() {
        assert!(shell_glob_intersects_rule(
            "/etc/shado*",
            "/etc/shadow",
            false
        ));
        assert!(shell_glob_intersects_rule(
            "/etc/shado?",
            "/etc/shadow",
            false
        ));
        assert!(shell_glob_intersects_rule(
            "/etc/[s]hadow",
            "/etc/shadow",
            false
        ));
        assert!(shell_glob_intersects_rule(
            "/etc/[a-z]hadow",
            "/etc/shadow",
            false
        ));
        assert!(shell_glob_intersects_rule(
            "/etc/[!a]hadow",
            "/etc/shadow",
            false
        ));
        assert!(shell_glob_intersects_rule(
            "/etc/[^a]hadow",
            "/etc/shadow",
            false
        ));
        assert!(shell_glob_intersects_rule(
            "/etc/[]s]hadow",
            "/etc/shadow",
            false
        ));
        assert!(shell_glob_intersects_rule("/etc/*", "/etc/shadow", false));
        assert!(shell_glob_intersects_rule(
            "/e*c/shadow",
            "/etc/shadow",
            false
        ));

        // Non-matching globs and POSIX FNM_PATHNAME boundary (`*` cannot cross `/`).
        assert!(!shell_glob_intersects_rule("/*", "/etc/shadow", false));
        assert!(!shell_glob_intersects_rule(
            "/etc/hosts*",
            "/etc/shadow",
            false
        ));
        assert!(!shell_glob_intersects_rule(
            "/etc/[!s]hadow",
            "/etc/shadow",
            false
        ));
        assert!(!shell_glob_intersects_rule(
            "/etc/[^s]hadow",
            "/etc/shadow",
            false
        ));
        assert!(!shell_glob_intersects_rule(
            "/etc/[shadow",
            "/etc/shadow",
            false
        ));
        assert!(!shell_glob_intersects_rule("/tmp/*", "/etc/shadow", false));
    }

    #[test]
    fn shell_glob_supports_posix_bracket_expressions_and_utf8_bytes() {
        for pat in [
            "/etc/[[:lower:]]hadow",
            "/etc/[![:digit:]]hadow",
            "/etc/[[:alpha:]]hadow",
            "/etc/[[:alnum:]]hadow",
            "/etc/[[:ascii:]]hadow",
            "/etc/[[:graph:]]hadow",
            "/etc/[[:print:]]hadow",
            "/etc/[[:word:]]hadow",
            "/etc/[[.s.]]hadow",
            "/etc/[[=s=]]hadow",
            "/etc/[[.a.]-[.z.]]hadow",
            "/etc/[[:bogus:]s]hadow",
            "/etc/[!é]hadow",
        ] {
            assert!(
                shell_glob_intersects_rule(pat, "/etc/shadow", false),
                "{pat} must intersect /etc/shadow"
            );
        }

        for pat in [
            "/etc/[[:upper:]]hadow",
            "/etc/[[:digit:]]hadow",
            "/etc/[[:punct:]]hadow",
            "/etc/[[:space:]]hadow",
            "/etc/[[:blank:]]hadow",
            "/etc/[[:cntrl:]]hadow",
            "/etc/[[:xdigit:]]hadow",
            "/etc/[[:alpha:]hadow",
            "/etc/[é]hadow",
        ] {
            assert!(
                !shell_glob_intersects_rule(pat, "/etc/shadow", false),
                "{pat} must not intersect /etc/shadow"
            );
        }

        // High UTF-8 bytes in `[...]` intersect wildcard rules cleanly.
        assert!(shell_glob_intersects_rule(
            "/etc/sudoers.d/[é]*",
            "/etc/sudoers.d/*",
            true
        ));
    }

    #[test]
    fn shell_glob_handles_long_patterns_linearly_and_fails_closed() {
        // Collapsible patterns > 512 raw bytes must still match after collapse.
        let many_stars = format!("/etc/shado{}", "*".repeat(510));
        assert!(shell_glob_intersects_rule(
            &many_stars,
            "/etc/shadow",
            false
        ));

        let padded_class = format!("/etc/[{}]hadow", "s".repeat(510));
        assert!(shell_glob_intersects_rule(
            &padded_class,
            "/etc/shadow",
            false
        ));

        // Valid < PATH_MAX deep paths (> 512 bytes) must be decided accurately.
        let long_sudoers = format!("/etc/sudoers.?/{}/{}/*", "a".repeat(250), "b".repeat(250));
        assert!(shell_glob_intersects_rule(
            &long_sudoers,
            "/etc/sudoers.d/*",
            true
        ));

        let long_netrc = format!("/tmp/{}/{}/.netr*", "a".repeat(250), "b".repeat(250));
        assert!(shell_glob_intersects_rule(&long_netrc, "*.netrc", true));

        let long_proc = format!("/proc/1/task/{}/{}/env*", "a".repeat(250), "b".repeat(250));
        assert!(shell_glob_intersects_rule(
            &long_proc,
            "/proc/*/environ",
            true
        ));

        let long_benign = format!("/tmp/{}/{}/*", "a".repeat(250), "b".repeat(250));
        assert!(!shell_glob_intersects_rule(&long_benign, "*.netrc", true));
        assert!(!shell_glob_intersects_rule(
            &long_benign,
            "/etc/sudoers.d/*",
            true
        ));

        // Adversarial repeated unclosed `[` and `[:` must stay linear (O(L)).
        let unclosed_brackets = "[".repeat(10_000);
        assert!(!shell_glob_intersects_rule(
            &unclosed_brackets,
            "/etc/shadow",
            false
        ));
        let repeated_posix = "[[:a:]".repeat(2_000);
        assert!(!shell_glob_intersects_rule(
            &repeated_posix,
            "/etc/shadow",
            false
        ));

        // Ultra-long adversarial glob exceeding MAX_PRODUCT_STATES fails closed
        // unless its literal prefix contradicts the rule.
        let huge_sudoers = format!("/etc/sudoers.?/{}*", "a/".repeat(20_000));
        assert!(shell_glob_intersects_rule(
            &huge_sudoers,
            "/etc/sudoers.d/*",
            true
        ));
        let huge_tmp = format!("/tmp/{}*", "a/".repeat(20_000));
        assert!(!shell_glob_intersects_rule(
            &huge_tmp,
            "/etc/sudoers.d/*",
            true
        ));
    }

    #[test]
    fn shell_glob_supports_globstar_segments_with_fnm_period() {
        assert!(shell_glob_intersects_rule(
            "/**/etc/shadow",
            "/etc/shadow",
            false
        ));
        assert!(shell_glob_intersects_rule("/**", "/etc/shadow", false));
        assert!(shell_glob_intersects_rule(
            "/etc/**/shadow",
            "/etc/shadow",
            false
        ));
        assert!(shell_glob_intersects_rule(
            "/**/shadow",
            "/etc/shadow",
            false
        ));
        assert!(shell_glob_intersects_rule(
            "/tmp/**/.netr*",
            "*.netrc",
            true
        ));
        assert!(shell_glob_intersects_rule(
            "/**/.ssh/id_*",
            "/home/*/.ssh/*",
            true
        ));

        // `**/` must end at a `/` boundary and respect FNM_PERIOD.
        assert!(!shell_glob_intersects_rule(
            "/**/shadow",
            "/etcshadow",
            false
        ));
        assert!(!shell_glob_intersects_rule("/tmp/**", "*.netrc", true));
        assert!(!shell_glob_intersects_rule("/tmp/**", "*.ssh/*", true));
        assert!(!shell_glob_intersects_rule(
            "/tmp/**",
            "*.bash_history",
            true
        ));
        assert!(!shell_glob_intersects_rule(
            "/etc/hosts**",
            "/etc/shadow",
            false
        ));
        assert!(!shell_glob_intersects_rule(
            "/proc/*",
            "/proc/*/environ",
            true
        ));
        assert!(!shell_glob_intersects_rule(
            "/home/*/*",
            "/home/*/.ssh/*",
            true
        ));
    }

    #[test]
    fn shell_glob_intersects_rule_globs_without_hidden_file_false_positives() {
        // True positives
        assert!(shell_glob_intersects_rule(
            "/etc/sudoers.d/a*",
            "/etc/sudoers.d/*",
            true
        ));
        assert!(shell_glob_intersects_rule(
            "/etc/sudoers.?/*",
            "/etc/sudoers.d/*",
            true
        ));
        assert!(shell_glob_intersects_rule(
            "/proc/self/env*",
            "/proc/self/*",
            true
        ));
        assert!(shell_glob_intersects_rule(
            "/proc/1/env*",
            "/proc/*/environ",
            true
        ));
        assert!(shell_glob_intersects_rule("~/.ssh/id_*", "~/.ssh/*", true));
        assert!(shell_glob_intersects_rule("~/.s*/*", "~/.ssh/*", true));
        assert!(shell_glob_intersects_rule(
            "/home/alice/.bash_hist*",
            "*.bash_history",
            true
        ));
        assert!(shell_glob_intersects_rule(".netr*", "*.netrc", true));

        // Zero false positives on ordinary globs (FNM_PERIOD)
        assert!(!shell_glob_intersects_rule("/tmp/*", "*.netrc", true));
        assert!(!shell_glob_intersects_rule(
            "/tmp/*",
            "*.bash_history",
            true
        ));
        assert!(!shell_glob_intersects_rule("/tmp/*", "*.ssh/*", true));
        assert!(!shell_glob_intersects_rule("/tmp/*.txt", "*.netrc", true));
        assert!(!shell_glob_intersects_rule(
            "/tmp/*",
            "/etc/sudoers.d/*",
            true
        ));
        assert!(!shell_glob_intersects_rule("/tmp/*", "/proc/self/*", true));
    }
}
