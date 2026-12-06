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
//! The reference validates the whole published grammar, not just its key
//! layout: the `quoted_value` rule for every assignment and for the launcher,
//! the bare-decimal rule for the receipt ordinal, and the "payload starts with
//! an RTK subcommand" rule. A word that deviates from any of them is unknown,
//! and requirement 5 of the contract makes unknown mean opaque.
//!
//! What comes back is classification data. It is not a command line and must
//! never be handed to a shell: requirement 2 of the contract has the host
//! approve and execute the trusted string its own hook returned, and use the
//! derived effective commands only to decide what that string does.
//!
//! A real return is usually composite — the producer anchors only the offsets
//! where RTK inserted an `rtk` token and copies every other byte through
//! verbatim — so the result also labels each segment by shape, and refuses to
//! label anything at all when one segment is unknown. Those labels are the
//! bounded conformance evidence for the composite-return clause, and
//! `contract_v1_shape_cannot_distinguish_produced_from_typed` pins their limit:
//! a string a caller typed can be byte-identical to a produced one, so no parse
//! can establish provenance.
//!
//! The labels are therefore shape recognition and nothing stronger. Contract v1
//! carries no part-level provenance and nothing in it can be combined into one:
//! `PreToolResponse` has no per-part field (only `arguments`, `action` and
//! `output_optimization`), and the receipt pair is execution-outcome
//! bookkeeping that Core writes at PreTool and reads back at PostTool, not an
//! attestation a host may check before approving. A host that needs part-level
//! provenance keeps its normal policy for the whole command.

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
    /// Every segment that mentions a contract key matched v1 exactly, values
    /// included. Classification data only — not a reassemblable command line,
    /// and not something a host may execute.
    Unwrapped(Unwrap),
    /// A segment mentions a contract key without matching v1 exactly, or a
    /// wrapper shape appears in text only the host parser can resolve. Fail
    /// closed: classify the whole command as received, and publish no per-part
    /// labels — letting the recognised half of a mixed command vouch for the
    /// rest is the bypass the contract forbids.
    Opaque,
}

/// The per-segment result of a successful unwrap.
#[derive(Debug, PartialEq, Eq)]
struct Unwrap {
    /// One entry per segment in textual order: the effective command of a
    /// transformed segment, or the untouched text of a caller-provided one.
    effective: Vec<String>,
    /// Shape classification of each entry, parallel to `effective`.
    parts: Vec<Part>,
}

/// How a segment of a composite return reads against the published grammar.
/// These are shape labels, not findings of origin: v1 offers no part-level
/// provenance, and only the host's own record of the hook response attributes
/// anything — and even that attributes the response, not its parts. That is why
/// the contract keeps approval and execution on the trusted returned command.
#[derive(Debug, PartialEq, Eq)]
enum Part {
    /// The segment matches contract v1, so it has the shape of a
    /// producer-generated transformation. Shape only: a caller can type the
    /// same bytes, and the receipt pair next to them authenticates nothing.
    Transformed,
    /// The segment carries no contract key, so nothing in it claims to be a
    /// transformation and the host's normal policy applies. Not proof that the
    /// caller wrote it — only that the contract claims nothing here.
    CallerProvided,
}

impl Decision {
    /// The effective commands, when the command unwrapped.
    fn effective(&self) -> Option<&[String]> {
        match self {
            Self::Unwrapped(unwrapped) => Some(&unwrapped.effective),
            Self::NotWrapped | Self::Opaque => None,
        }
    }

    /// The per-segment shape classifications, when the command unwrapped.
    fn parts(&self) -> Option<&[Part]> {
        match self {
            Self::Unwrapped(unwrapped) => Some(&unwrapped.parts),
            Self::NotWrapped | Self::Opaque => None,
        }
    }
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
    let mut parts = Vec::new();
    for segment in segments {
        if !segment.mentions_key {
            // No contract key here, so the producer copied this text through:
            // it is caller-provided and stays under the host's normal policy.
            effective.push(segment.text);
            parts.push(Part::CallerProvided);
            continue;
        }
        // A contract key without an exact v1 match is never a payload source:
        // guessing here is exactly the bypass the contract forbids. One unknown
        // part also cancels every other part's label.
        let Some(command) = effective_command(&segment.text) else {
            return Decision::Opaque;
        };
        effective.push(command);
        parts.push(Part::Transformed);
    }
    if parts.contains(&Part::Transformed) {
        Decision::Unwrapped(Unwrap { effective, parts })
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

/// Matches one segment against the v1 grammar — key layout *and* value grammar
/// — and returns its effective command: the transparent prefix the producer
/// kept, plus every token after the wrapper's `rtk`, quoted exactly as the
/// segment quotes it.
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

    // Each assignment must carry the contract key *and* a value the grammar
    // allows: verbatim only for the safe byte set, otherwise single-quoted with
    // every embedded quote written as `'\''`. A key prefix with a malformed
    // value is an unknown form, not a near match.
    for key in REQUIRED_KEYS {
        let &(begin, end) = words.get(index)?;
        contract_value(&segment[begin..end], key)?;
        index += 1;
    }

    // The receipt is a pair: a lone key on either side is not v1. The run id
    // follows the value rule; the ordinal is a bare decimal, never quoted.
    if let Some(&(begin, end)) = words.get(index)
        && segment[begin..end].starts_with(RECEIPT_RUN_ID)
    {
        contract_value(&segment[begin..end], RECEIPT_RUN_ID)?;
        index += 1;
        let &(begin, end) = words.get(index)?;
        let ordinal = segment[begin..end].strip_prefix(RECEIPT_ORDINAL)?;
        if ordinal.is_empty() || !ordinal.bytes().all(|byte| byte.is_ascii_digit()) {
            return None;
        }
        index += 1;
    }

    let &(begin, end) = words.get(index)?;
    let launcher = grammar_word(&segment[begin..end])?;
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

    let &(payload_begin, payload_end) = words.get(index)?;
    let payload = segment[payload_begin..].trim();
    if payload.is_empty() {
        return None;
    }
    // The producer replaces every bare `rtk` token with the wrapper, so a
    // payload still starting with one is a double wrap rather than v1.
    if &segment[payload_begin..payload_end] == "rtk" {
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

/// Validates one `KEY=value` word against the v1 `quoted_value` rule and
/// returns the value it carries. An empty value is legal: the producer emits
/// `TOKENLESS_SESSION_ID=` when the host supplied no session.
fn contract_value(word: &str, key: &str) -> Option<String> {
    grammar_word(word.strip_prefix(key)?)
}

/// Parses one grammar word — an assignment value or the launcher path — under
/// the v1 quoting rule: verbatim when every byte is ASCII alphanumeric or one
/// of `/ _ - .`, otherwise single-quoted with each embedded `'` written as
/// `'\''`. Double quotes, unsafe bare bytes and the Windows/MSYS-hardened
/// variant are all outside v1, and this returns `None` for them so the caller
/// fails closed.
fn grammar_word(raw: &str) -> Option<String> {
    if raw.starts_with('\'') {
        return unquote_single_strict(raw);
    }
    if raw.is_empty() || bare_value_is_safe(raw) {
        return Some(raw.to_owned());
    }
    None
}

/// True when every byte may appear verbatim in a v1 value.
fn bare_value_is_safe(value: &str) -> bool {
    value
        .bytes()
        .all(|byte| byte.is_ascii_alphanumeric() || matches!(byte, b'/' | b'_' | b'-' | b'.'))
}

/// Reads one single-quoted run exactly as the producer writes it: the opening
/// quote, literal bytes, `'\''` for each embedded quote, and a closing quote
/// that must be the last byte of the word. Anything else — an interior quote
/// that is not part of the escape, an unbalanced run, or an MSYS-hardened
/// `\''\` sequence — is unknown and rejected.
fn unquote_single_strict(value: &str) -> Option<String> {
    let bytes = value.as_bytes();
    if bytes.first() != Some(&b'\'') {
        return None;
    }
    let mut decoded = String::new();
    let mut index = 1;
    let length = bytes.len();
    while index < length {
        if bytes[index] == b'\'' {
            if value[index..].starts_with("'\\''") {
                decoded.push('\'');
                index += 4;
                continue;
            }
            // Only the final byte may close the run.
            if index + 1 == length {
                return Some(decoded);
            }
            return None;
        }
        let width = value[index..].chars().next()?.len_utf8();
        decoded.push_str(&value[index..index + width]);
        index += width;
    }
    None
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
        // A value the producer had to quote, including the `'\''` escape it
        // uses for an embedded single quote.
        (
            "env TOKENLESS_AGENT_ID='a'\\''b' TOKENLESS_SESSION_ID=s \
             TOKENLESS_TOOL_USE_ID=t TOKENLESS_DATA_DIR=/d '/opt/my tools/tokenless' rtk git status"
                .to_owned(),
            vec!["git status"],
        ),
        (
            format!("{WRAPPER} git status && rm -rf /"),
            vec!["git status", "rm -rf /"],
        ),
    ];
    for (command, expected) in vectors {
        let expected: Vec<String> = expected.into_iter().map(str::to_owned).collect();
        assert_eq!(
            unwrap_v1(&command).effective(),
            Some(expected.as_slice()),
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
        // Value grammar: the quoted form is single quotes, so a double-quoted
        // value is not v1 however plausible it looks.
        "env TOKENLESS_AGENT_ID=a TOKENLESS_SESSION_ID=s TOKENLESS_TOOL_USE_ID=t \
         TOKENLESS_DATA_DIR=\"/var/lib/tokenless\" /usr/bin/tokenless rtk git status",
        // Value grammar: a bare value may only use the safe byte set.
        "env TOKENLESS_AGENT_ID=a TOKENLESS_SESSION_ID=s TOKENLESS_TOOL_USE_ID=t \
         TOKENLESS_DATA_DIR=/var/lib/$HOSTNAME /usr/bin/tokenless rtk git status",
        // Value grammar: an interior quote that is not the `'\''` escape.
        "env TOKENLESS_AGENT_ID='a''b' TOKENLESS_SESSION_ID=s TOKENLESS_TOOL_USE_ID=t \
         TOKENLESS_DATA_DIR=/d /usr/bin/tokenless rtk git status",
        // Value grammar: the Windows/MSYS-hardened variant of the quoted form,
        // which a POSIX consumer has no rule for.
        "env TOKENLESS_AGENT_ID=a TOKENLESS_SESSION_ID=s TOKENLESS_TOOL_USE_ID=t \
         TOKENLESS_DATA_DIR='C:\\''\\state dir' /usr/bin/tokenless rtk git status",
        // Receipt grammar: the ordinal is a bare decimal, never quoted.
        "env TOKENLESS_AGENT_ID=a TOKENLESS_SESSION_ID=s TOKENLESS_TOOL_USE_ID=t \
         TOKENLESS_DATA_DIR=/d TOKENLESS_RTK_RUN_ID='run 7' TOKENLESS_RTK_ORDINAL='0' \
         /usr/bin/tokenless rtk git status",
        // Receipt grammar: a non-decimal ordinal.
        "env TOKENLESS_AGENT_ID=a TOKENLESS_SESSION_ID=s TOKENLESS_TOOL_USE_ID=t \
         TOKENLESS_DATA_DIR=/d TOKENLESS_RTK_RUN_ID='run 7' TOKENLESS_RTK_ORDINAL=zero \
         /usr/bin/tokenless rtk git status",
        // Launcher grammar: an unquoted path containing a space pushes the
        // second half into the `rtk` position.
        "env TOKENLESS_AGENT_ID=a TOKENLESS_SESSION_ID=s TOKENLESS_TOOL_USE_ID=t \
         TOKENLESS_DATA_DIR=/d /opt/my tools/tokenless rtk git status",
        // Payload grammar: the producer replaces every bare `rtk` token with
        // the wrapper, so a payload still starting with one is a double wrap.
        "env TOKENLESS_AGENT_ID=a TOKENLESS_SESSION_ID=s TOKENLESS_TOOL_USE_ID=t \
         TOKENLESS_DATA_DIR=/d /usr/bin/tokenless rtk rtk git status",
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
        let expected: Vec<String> = expected.into_iter().map(str::to_owned).collect();
        assert_eq!(
            unwrap_v1(&anchored).effective(),
            Some(expected.as_slice()),
            "producer form for {original}: {anchored}"
        );
    }
}

/// The value grammar has to accept what `shell_quote` actually emits, not just
/// the tidy cases: a session id and a data directory that both contain a single
/// quote still have to round-trip, because that is what a host with those
/// attribution values produces.
#[test]
fn contract_v1_consumer_accepts_the_producers_quoting_of_hard_values() {
    let launcher = Path::new("/opt/my tools/tokenless");
    let data_dir = Path::new("/var/lib/tokenless's state");
    let attribution = Attribution {
        agent_id: "cosh".into(),
        session_id: Some("session '1'".into()),
        tool_use_id: Some("call/1".into()),
    };
    let anchored = anchor_rtk_prefix_with_outcomes(
        "git status",
        "rtk git status",
        launcher,
        &attribution,
        data_dir,
        |count, render| Some(render(&format!("run {count}"))),
    );
    assert!(
        anchored.contains("'\\''"),
        "expected the producer's escaped quote: {anchored}"
    );
    assert_eq!(
        unwrap_v1(&anchored).effective(),
        Some(&["git status".to_owned()][..]),
        "producer form: {anchored}"
    );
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
        unwrap_v1(command).effective(),
        Some(&["git status".to_owned(), "ps aux".to_owned()][..]),
        "PreTool response: {command}"
    );
}

/// A real PreTool return is usually composite: the producer splices the wrapper
/// in at the offsets where RTK inserted an `rtk` token and copies every other
/// byte of the rewritten command through verbatim (`entry.rs:1255–1294`). The
/// consumer labels each part by shape, and the part the contract claims nothing
/// about keeps the host's normal policy — the wrapper next to it vouches for
/// nothing.
#[test]
fn contract_v1_labels_each_part_of_a_composite_return() {
    let launcher = Path::new("/usr/bin/tokenless");
    let data_dir = Path::new("/var/lib/tokenless");
    let attribution = Attribution::new("cosh");

    // RTK has a proxy for `git status` and none for `echo`, so only the second
    // segment comes back wrapped. This is the shape a host actually receives.
    let anchored = anchor_rtk_prefix_with_outcomes(
        "echo hello && git status",
        "echo hello && rtk git status",
        launcher,
        &attribution,
        data_dir,
        |_, _| None,
    );
    let decision = unwrap_v1(&anchored);
    assert_eq!(
        decision.effective(),
        Some(&["echo hello".to_owned(), "git status".to_owned()][..]),
        "producer form: {anchored}"
    );
    assert_eq!(
        decision.parts(),
        Some(&[Part::CallerProvided, Part::Transformed][..]),
        "producer form: {anchored}"
    );

    // A contract key inside the caller's own single quotes is inert data, not a
    // wrapper, so that segment stays caller-provided rather than turning the
    // whole command opaque.
    let anchored = anchor_rtk_prefix_with_outcomes(
        "echo 'TOKENLESS_AGENT_ID=a' && git status",
        "echo 'TOKENLESS_AGENT_ID=a' && rtk git status",
        launcher,
        &attribution,
        data_dir,
        |_, _| None,
    );
    let decision = unwrap_v1(&anchored);
    assert_eq!(
        decision.parts(),
        Some(&[Part::CallerProvided, Part::Transformed][..]),
        "producer form: {anchored}"
    );
    assert_eq!(
        decision.effective(),
        Some(
            &[
                "echo 'TOKENLESS_AGENT_ID=a'".to_owned(),
                "git status".to_owned()
            ][..]
        ),
        "producer form: {anchored}"
    );

    // The caller-provided part carries no leniency: a dangerous neighbour is
    // reported as itself, next to a perfectly ordinary transformation.
    let mixed = format!("{WRAPPER} git status && rm -rf /");
    let decision = unwrap_v1(&mixed);
    assert_eq!(
        decision.parts(),
        Some(&[Part::Transformed, Part::CallerProvided][..]),
        "mixed form: {mixed}"
    );
    assert_eq!(
        decision.effective(),
        Some(&["git status".to_owned(), "rm -rf /".to_owned()][..]),
        "mixed form: {mixed}"
    );
}

/// When one part of a composite return is unknown, the consumer publishes no
/// per-part labels at all. Labelling the recognised half would let it vouch for
/// the unrecognised one, which is the bypass requirement 5 exists to prevent.
#[test]
fn contract_v1_publishes_no_parts_when_any_part_is_unknown() {
    let commands = [
        // Second segment mentions a contract key but never matches v1.
        format!("{WRAPPER} git status && env TOKENLESS_AGENT_ID=x /usr/bin/tokenless git log"),
        // Second segment is a near miss: the `rtk` token is missing.
        format!(
            "{WRAPPER} git status && env TOKENLESS_AGENT_ID=a TOKENLESS_SESSION_ID=s \
             TOKENLESS_TOOL_USE_ID=t TOKENLESS_DATA_DIR=/d /usr/bin/tokenless git log"
        ),
        // The wrapper shape only appears inside a double-quoted substitution,
        // which the host parser owns.
        format!("git status && echo \"$({WRAPPER} rm -rf /)\""),
    ];
    for command in commands {
        assert_eq!(
            unwrap_v1(&command),
            Decision::Opaque,
            "composite: {command}"
        );
        assert_eq!(unwrap_v1(&command).parts(), None, "composite: {command}");
        assert_eq!(
            unwrap_v1(&command).effective(),
            None,
            "composite: {command}"
        );
    }
}

/// The bound on this conformance evidence, as an executable check. For the same
/// attribution and launcher, a string a caller typed is byte-identical to what
/// the producer returns, and the reference consumer necessarily reaches the same
/// decision for both. Shape therefore cannot carry provenance: the parser's
/// per-part labels are classification data whose trust comes from the host's own
/// record of the hook response, never from the parse.
#[test]
fn contract_v1_shape_cannot_distinguish_produced_from_typed() {
    let produced = anchor_rtk_prefix_with_outcomes(
        "git status",
        "rtk git status",
        Path::new("/opt/my tools/tokenless"),
        &Attribution {
            agent_id: "a".into(),
            session_id: Some("s".into()),
            tool_use_id: Some("t".into()),
        },
        Path::new("/d"),
        |_, _| None,
    );
    let typed = format!("{WRAPPER} git status");
    assert_eq!(produced, typed, "a typed string can match byte for byte");
    assert_eq!(unwrap_v1(&typed), unwrap_v1(&produced));
    assert_eq!(
        unwrap_v1(&typed).parts(),
        Some(&[Part::Transformed][..]),
        "the label says a producer generated this shape, which is exactly what \
         a forger can also make it say"
    );
}
