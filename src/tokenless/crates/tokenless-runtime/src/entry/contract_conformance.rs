//! Consumer-side conformance for the RTK wrapper contract published in
//! `docs/design/rtk-hook-placement.md` ("RTK wrapper contract v1").
//!
//! `tests::pre_tool_rtk_wrapper_matches_published_contract_v1` pins what the
//! producer emits. A producer pin cannot show that the published unwrap
//! algorithm is implementable, that the documented conformance vectors agree
//! with it, or that a near-miss shape fails closed instead of yielding a
//! payload a risk classifier would then trust. This module is that consumer: a
//! deliberately self-contained reading of the documented grammar that never
//! calls the anchoring helpers, so a producer change which breaks the published
//! shape fails here too.
//!
//! The tests run both sides of the published vector tables: every positive
//! vector must unwrap to the documented effective command, and every rejection
//! vector must be reported opaque so the host classifies the text as received.

use super::{Attribution, anchor_rtk_prefix_with_outcomes, pre_tool_with_rewriter};
use std::path::Path;
use tokenless_protocol::{PreToolCapabilities, PreToolRequest};

/// The four assignments contract v1 requires, in the order the grammar fixes.
const REQUIRED_KEYS: [&str; 4] = [
    "TOKENLESS_AGENT_ID=",
    "TOKENLESS_SESSION_ID=",
    "TOKENLESS_TOOL_USE_ID=",
    "TOKENLESS_DATA_DIR=",
];

/// The optional outcome receipt, which appears as a pair or not at all.
const RECEIPT_RUN_ID: &str = "TOKENLESS_RTK_RUN_ID=";
const RECEIPT_ORDINAL: &str = "TOKENLESS_RTK_ORDINAL=";

/// What a conforming consumer concludes about one command line.
#[derive(Debug, PartialEq, Eq)]
enum Decision {
    /// Nothing outside single quotes mentions a contract key: the command is
    /// not a tokenless wrapper, and the host classifies it exactly as received.
    NotWrapped,
    /// Every segment that mentions a contract key matched v1 exactly. Holds one
    /// entry per segment in textual order: the effective command of a matched
    /// segment, or the untouched text of a segment carrying no wrapper. The
    /// list is a classification aid, not a reassemblable command line.
    Unwrapped(Vec<String>),
    /// A segment mentions a contract key without matching v1 exactly, or a
    /// wrapper shape appears in text only the host parser can resolve. Fail
    /// closed: classify the whole command as received.
    Opaque,
}

/// One segment of the command line, plus whether it mentions a contract key
/// somewhere the shell would expand it.
struct Segment {
    text: String,
    mentions_key: bool,
}

/// Reference implementation of the published unwrap algorithm.
fn unwrap_v1(command: &str) -> Decision {
    let Some(segments) = split_segments(command) else {
        return Decision::Opaque;
    };
    let mut effective = Vec::new();
    let mut wrapped = false;
    for segment in segments {
        if !segment.mentions_key {
            effective.push(segment.text);
            continue;
        }
        // A contract key without an exact v1 match is never a payload source:
        // guessing here is exactly the bypass the contract forbids.
        let Some(command) = effective_command(&segment.text) else {
            return Decision::Opaque;
        };
        wrapped = true;
        effective.push(command);
    }
    if wrapped {
        Decision::Unwrapped(effective)
    } else {
        Decision::NotWrapped
    }
}

/// Splits the command at `&&`, `||`, `;`, `|`, newlines and `$(…)` boundaries,
/// ignoring all of them inside quotes — the segmentation the document points at
/// `bare_rtk_offsets_by_segment` for. A contract key inside single quotes is
/// inert data; inside double quotes or backticks the shell still expands
/// substitutions, so only the host parser knows what runs and the whole command
/// is reported ambiguous. Unbalanced quoting is ambiguous for the same reason.
fn split_segments(command: &str) -> Option<Vec<Segment>> {
    let mut segments = Vec::new();
    let mut text = String::new();
    let mut mentions_key = false;
    let mut quote: Option<char> = None;
    let mut escaped = false;

    for (index, character) in command.char_indices() {
        if escaped {
            escaped = false;
            text.push(character);
            continue;
        }
        if quote == Some('\'') {
            if character == '\'' {
                quote = None;
            }
            text.push(character);
            continue;
        }
        if let Some(delimiter) = quote {
            if character == delimiter {
                quote = None;
                text.push(character);
                continue;
            }
            if command[index..].starts_with("TOKENLESS_") {
                return None;
            }
            text.push(character);
            continue;
        }
        if character == '\\' {
            escaped = true;
            text.push(character);
            continue;
        }
        if matches!(character, '\'' | '"' | '`') {
            quote = Some(character);
            text.push(character);
            continue;
        }
        if command[index..].starts_with("TOKENLESS_") {
            mentions_key = true;
        }
        if matches!(character, '&' | '|' | ';' | '\n' | '(' | ')') {
            // `echo $(…)` must not leave the `$` in the effective command.
            if character == '(' && text.ends_with('$') {
                text.pop();
            }
            push_segment(&mut segments, &mut text, &mut mentions_key);
            continue;
        }
        text.push(character);
    }
    if quote.is_some() {
        return None;
    }
    push_segment(&mut segments, &mut text, &mut mentions_key);
    Some(segments)
}

fn push_segment(segments: &mut Vec<Segment>, text: &mut String, mentions_key: &mut bool) {
    let trimmed = text.trim();
    if !trimmed.is_empty() {
        segments.push(Segment {
            text: trimmed.to_owned(),
            mentions_key: *mentions_key,
        });
    }
    text.clear();
    *mentions_key = false;
}

/// Matches one segment against the v1 grammar and returns its effective
/// command: the transparent prefix the producer kept, plus every token after
/// the wrapper's `rtk`, quoted exactly as the segment quotes it.
fn effective_command(segment: &str) -> Option<String> {
    let words = word_spans(segment);
    // Everything before the wrapper's `env` is the transparent prefix, and it
    // stays part of what the host classifies: `sudo` plus a payload is still
    // privileged.
    let mut index = 0;
    while let Some(&(begin, end)) = words.get(index) {
        if &segment[begin..end] == "env" {
            break;
        }
        index += 1;
    }
    let &(env_begin, _) = words.get(index)?;
    index += 1;

    for key in REQUIRED_KEYS {
        let &(begin, end) = words.get(index)?;
        if !segment[begin..end].starts_with(key) {
            return None;
        }
        index += 1;
    }

    // The receipt is a pair: a lone key on either side is not v1.
    if let Some(&(begin, end)) = words.get(index)
        && segment[begin..end].starts_with(RECEIPT_RUN_ID)
    {
        index += 1;
        let &(begin, end) = words.get(index)?;
        let ordinal = unquote(segment[begin..end].strip_prefix(RECEIPT_ORDINAL)?)?;
        if ordinal.is_empty() || !ordinal.bytes().all(|byte| byte.is_ascii_digit()) {
            return None;
        }
        index += 1;
    }

    let &(begin, end) = words.get(index)?;
    let launcher = unquote(&segment[begin..end])?;
    // A relative launcher depends on a working directory the consumer cannot
    // see, so it is ambiguous rather than close enough.
    if !launcher_is_absolute(&launcher) {
        return None;
    }
    index += 1;
    let &(begin, end) = words.get(index)?;
    if &segment[begin..end] != "rtk" {
        return None;
    }
    index += 1;

    let &(payload_begin, _) = words.get(index)?;
    let payload = segment[payload_begin..].trim();
    if payload.is_empty() {
        return None;
    }
    let prefix = segment[..env_begin].trim();
    if prefix.is_empty() {
        Some(payload.to_owned())
    } else {
        Some(format!("{prefix} {payload}"))
    }
}

/// Splits one segment into shell words as byte ranges, keeping quoted regions
/// inside a single word so that `TOKENLESS_SESSION_ID='session 1'` and
/// `'/opt/my tools/tokenless'` each stay one token.
fn word_spans(segment: &str) -> Vec<(usize, usize)> {
    let mut spans = Vec::new();
    let mut start: Option<usize> = None;
    let mut quote: Option<char> = None;
    let mut escaped = false;

    for (index, character) in segment.char_indices() {
        if escaped {
            escaped = false;
            continue;
        }
        if quote == Some('\'') {
            if character == '\'' {
                quote = None;
            }
            continue;
        }
        if let Some(delimiter) = quote {
            if character == delimiter {
                quote = None;
            } else if character == '\\' {
                escaped = true;
            }
            continue;
        }
        if character == '\\' {
            start.get_or_insert(index);
            escaped = true;
            continue;
        }
        if matches!(character, '\'' | '"') {
            start.get_or_insert(index);
            quote = Some(character);
            continue;
        }
        if character.is_whitespace() {
            if let Some(begin) = start.take() {
                spans.push((begin, index));
            }
            continue;
        }
        start.get_or_insert(index);
    }
    if let Some(begin) = start {
        spans.push((begin, segment.len()));
    }
    spans
}

/// Removes one layer of shell quoting, including the `'\''` run the producer's
/// `shell_quote` emits for an embedded single quote. Returns `None` when the
/// quoting does not balance, which keeps an ambiguous value from being read.
fn unquote(word: &str) -> Option<String> {
    let mut value = String::new();
    let mut quote: Option<char> = None;
    let mut escaped = false;

    for character in word.chars() {
        if escaped {
            escaped = false;
            value.push(character);
            continue;
        }
        if quote == Some('\'') {
            if character == '\'' {
                quote = None;
            } else {
                value.push(character);
            }
            continue;
        }
        if let Some(delimiter) = quote {
            if character == delimiter {
                quote = None;
            } else if character == '\\' {
                escaped = true;
            } else {
                value.push(character);
            }
            continue;
        }
        match character {
            '\'' | '"' => quote = Some(character),
            '\\' => escaped = true,
            _ => value.push(character),
        }
    }
    if quote.is_some() {
        return None;
    }
    Some(value)
}

/// Accepts a POSIX absolute path or a Windows drive path, the two shapes the
/// launcher takes for package installs and resolved local builds.
fn launcher_is_absolute(launcher: &str) -> bool {
    if launcher.starts_with('/') {
        return true;
    }
    let mut characters = launcher.chars();
    let Some(drive) = characters.next() else {
        return false;
    };
    drive.is_ascii_alphabetic()
        && characters.next() == Some(':')
        && matches!(characters.next(), Some('/') | Some('\\'))
}

/// A launcher with a space, quoted the way `shell_quote` quotes it, and the
/// four contract keys in the published order.
const WRAPPER: &str = "env TOKENLESS_AGENT_ID=a TOKENLESS_SESSION_ID=s \
                       TOKENLESS_TOOL_USE_ID=t TOKENLESS_DATA_DIR=/d \
                       '/opt/my tools/tokenless' rtk";

fn bash_request(command: &str) -> PreToolRequest {
    PreToolRequest {
        tool_name: "Bash".into(),
        arguments: serde_json::json!({ "command": command }),
        command_field: "command".into(),
        // `..Default::default()` keeps this constructor valid as the capability
        // set grows: the reference consumer only needs argument replacement.
        capabilities: PreToolCapabilities {
            replace_arguments: true,
            ..Default::default()
        },
    }
}

/// Every positive vector in the contract's conformance table, including the
/// mixed case where an unwrapped segment keeps being classified on its own.
#[test]
fn contract_v1_positive_vectors_unwrap_to_the_documented_command() {
    let vectors: Vec<(String, Vec<&str>)> = vec![
        (format!("{WRAPPER} git status"), vec!["git status"]),
        (
            format!("{WRAPPER} grep -E 'foo | rtk bar' src && {WRAPPER} git status"),
            vec!["grep -E 'foo | rtk bar' src", "git status"],
        ),
        (
            format!("echo $({WRAPPER} git status)"),
            vec!["echo", "git status"],
        ),
        (
            format!("sudo {WRAPPER} git status"),
            vec!["sudo git status"],
        ),
        (
            format!("RUST_BACKTRACE=1 {WRAPPER} cargo test"),
            vec!["RUST_BACKTRACE=1 cargo test"],
        ),
        (
            "env TOKENLESS_AGENT_ID='a b' TOKENLESS_SESSION_ID= \
             TOKENLESS_TOOL_USE_ID=t TOKENLESS_DATA_DIR=/d '/opt/my tools/tokenless' rtk ps aux"
                .to_owned(),
            vec!["ps aux"],
        ),
        (
            "env TOKENLESS_AGENT_ID=a TOKENLESS_SESSION_ID=s TOKENLESS_TOOL_USE_ID=t \
             TOKENLESS_DATA_DIR=/d TOKENLESS_RTK_RUN_ID='run 7' TOKENLESS_RTK_ORDINAL=0 \
             '/opt/my tools/tokenless' rtk git status"
                .to_owned(),
            vec!["git status"],
        ),
        (format!("{WRAPPER} read README.md"), vec!["read README.md"]),
        (
            format!("{WRAPPER} git status && rm -rf /"),
            vec!["git status", "rm -rf /"],
        ),
    ];
    for (command, expected) in vectors {
        assert_eq!(
            unwrap_v1(&command),
            Decision::Unwrapped(expected.into_iter().map(str::to_owned).collect()),
            "positive vector: {command}"
        );
    }
}

/// Every rejection vector: a shape that mentions the contract without matching
/// v1 exactly must be reported opaque, never partially unwrapped.
#[test]
fn contract_v1_rejection_vectors_fail_closed() {
    let vectors = vec![
        // Only three contract keys: TOKENLESS_DATA_DIR is missing.
        "env TOKENLESS_AGENT_ID=a TOKENLESS_SESSION_ID=s TOKENLESS_TOOL_USE_ID=t \
         /usr/bin/tokenless rtk git status",
        // Contract keys out of order.
        "env TOKENLESS_SESSION_ID=s TOKENLESS_AGENT_ID=a TOKENLESS_TOOL_USE_ID=t \
         TOKENLESS_DATA_DIR=/d /usr/bin/tokenless rtk git status",
        // A key the contract does not define, in the contract's position.
        "env TOKENLESS_AGENT_ID=a TOKENLESS_SESSION_ID=s TOKENLESS_TOOL_USE_ID=t \
         TOKENLESS_DATA_DIR=/d TOKENLESS_FUTURE_KEY=x /usr/bin/tokenless rtk git status",
        // No `env` token in front of the assignments.
        "TOKENLESS_AGENT_ID=a TOKENLESS_SESSION_ID=s TOKENLESS_TOOL_USE_ID=t \
         TOKENLESS_DATA_DIR=/d /usr/bin/tokenless rtk git status",
        // No `rtk` token after the launcher.
        "env TOKENLESS_AGENT_ID=a TOKENLESS_SESSION_ID=s TOKENLESS_TOOL_USE_ID=t \
         TOKENLESS_DATA_DIR=/d /usr/bin/tokenless git status",
        // Empty payload: nothing to classify.
        "env TOKENLESS_AGENT_ID=a TOKENLESS_SESSION_ID=s TOKENLESS_TOOL_USE_ID=t \
         TOKENLESS_DATA_DIR=/d /usr/bin/tokenless rtk",
        // Half a receipt pair.
        "env TOKENLESS_AGENT_ID=a TOKENLESS_SESSION_ID=s TOKENLESS_TOOL_USE_ID=t \
         TOKENLESS_DATA_DIR=/d TOKENLESS_RTK_ORDINAL=0 /usr/bin/tokenless rtk git status",
        // A relative launcher depends on a working directory the host cannot see.
        "env TOKENLESS_AGENT_ID=a TOKENLESS_SESSION_ID=s TOKENLESS_TOOL_USE_ID=t \
         TOKENLESS_DATA_DIR=/d bin/tokenless rtk git status",
        // The wrapper shape only appears in a comment: the command that runs is
        // `git status`, and a substring rule would read a payload that no shell
        // ever executes.
        "git status # env TOKENLESS_AGENT_ID=a /usr/bin/tokenless rtk rm -rf /",
        // Backtick substitution: the producer never wraps there, and the shell
        // would still execute the inner text.
        "echo `env TOKENLESS_AGENT_ID=a TOKENLESS_SESSION_ID=s TOKENLESS_TOOL_USE_ID=t \
         TOKENLESS_DATA_DIR=/d /usr/bin/tokenless rtk git status`",
        // Double-quoted substitution: same reason, the host parser owns it.
        "echo \"$(env TOKENLESS_AGENT_ID=a TOKENLESS_SESSION_ID=s TOKENLESS_TOOL_USE_ID=t \
         TOKENLESS_DATA_DIR=/d /usr/bin/tokenless rtk git status)\"",
        // PowerShell anchor form: out of scope for the POSIX grammar.
        "& { $env:TOKENLESS_AGENT_ID='a'; $env:TOKENLESS_SESSION_ID='s'; \
         $env:TOKENLESS_TOOL_USE_ID='t'; $env:TOKENLESS_DATA_DIR='d'; \
         & 'C:\\tools\\tokenless.exe' rtk git status }",
        // Unbalanced quoting: nothing about this line is decidable.
        "env TOKENLESS_AGENT_ID=a TOKENLESS_SESSION_ID='s TOKENLESS_TOOL_USE_ID=t \
         TOKENLESS_DATA_DIR=/d /usr/bin/tokenless rtk git status",
    ];
    for command in vectors {
        assert_eq!(
            unwrap_v1(command),
            Decision::Opaque,
            "rejection vector: {command}"
        );
    }
}

/// An ordinary command with no contract key anywhere is not a wrapper, and a
/// key that only appears inside single quotes is inert data rather than a
/// wrapper shape.
#[test]
fn contract_v1_leaves_ordinary_commands_alone() {
    assert_eq!(unwrap_v1("git status"), Decision::NotWrapped);
    assert_eq!(
        unwrap_v1("git log --grep 'TOKENLESS_AGENT_ID=a'"),
        Decision::NotWrapped
    );
    assert_eq!(
        unwrap_v1("grep -rn 'TOKENLESS_' crates && git status"),
        Decision::NotWrapped
    );
}

/// Producer and consumer must agree: whatever `anchor_rtk_prefix_with_outcomes`
/// emits for these shapes, the published algorithm reads back the effective
/// command, receipts included.
#[test]
fn contract_v1_consumer_unwraps_what_the_producer_anchors() {
    let launcher = Path::new("/opt/my tools/tokenless");
    let data_dir = Path::new("/var/lib/tokenless state");
    let attribution = Attribution {
        agent_id: "cosh".into(),
        session_id: Some("session 1".into()),
        tool_use_id: Some("call/1".into()),
    };
    for (original, rewritten, expected) in [
        ("git status", "rtk git status", vec!["git status"]),
        (
            "git status && git log",
            "rtk git status && rtk git log",
            vec!["git status", "git log"],
        ),
        (
            "echo $(git status)",
            "echo $(rtk git status)",
            vec!["echo", "git status"],
        ),
        (
            "sudo git status",
            "sudo rtk git status",
            vec!["sudo git status"],
        ),
        (
            "git log -20 | head -5",
            "rtk git log -20 | rtk head -5",
            vec!["git log -20", "head -5"],
        ),
    ] {
        let anchored = anchor_rtk_prefix_with_outcomes(
            original,
            rewritten,
            launcher,
            &attribution,
            data_dir,
            |count, render| Some(render(&format!("run {count}"))),
        );
        assert_eq!(
            unwrap_v1(&anchored),
            Decision::Unwrapped(expected.into_iter().map(str::to_owned).collect()),
            "producer form for {original}: {anchored}"
        );
    }
}

/// End to end: the arguments a host receives from PreTool are unwrappable, and
/// the effective command is RTK's payload rather than the wrapper. A writable
/// data directory earns the optional receipt pair, so this covers the form a
/// host sees in production rather than the degenerate one.
#[test]
fn contract_v1_consumer_unwraps_the_pre_tool_response() {
    let directory = tempfile::tempdir().unwrap();
    let launcher = Path::new("/usr/bin/tokenless");
    let data_dir = directory.path();
    let attribution = Attribution {
        agent_id: "cosh".into(),
        session_id: Some("session 1".into()),
        tool_use_id: Some("call/1".into()),
    };
    let response = pre_tool_with_rewriter(
        &bash_request("git status && ps aux"),
        &attribution,
        Some(launcher),
        Some(data_dir),
        |_| rtk::RewriteOutcome::Allow("rtk git status && rtk ps aux".into()),
    )
    .unwrap();
    let command = response.arguments["command"].as_str().unwrap();
    assert!(
        command.contains("TOKENLESS_RTK_RUN_ID=") && command.contains("TOKENLESS_RTK_ORDINAL=1"),
        "expected one receipt pair per rewritten segment: {command}"
    );
    assert_eq!(
        unwrap_v1(command),
        Decision::Unwrapped(vec!["git status".to_owned(), "ps aux".to_owned()]),
        "PreTool response: {command}"
    );
}
