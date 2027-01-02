//! Single-file Stage 2 folding classifiers, `GIT binary patch` validation, and stub rendering.
//!
//! All folding decisions here apply exclusively to retrievable Stage 2 diff
//! compression (when Stash and a supported `RecoveryMethod` are available).
//! Stage 1 lossless cleanup and public `vcs::diff::render` never fold sections.

use tokenless_ccr::{RecoveryMethod, recovery_instruction};
use tokenless_protocol::estimate_tokens;

/// Minimum hunk body lines required before folding a Tier-1 lockfile, codegen
/// output, or minified asset.
const TIER1_MIN_BODY_LINES: usize = 30;

/// Minimum hunk body lines required before folding a file identified by a
/// generated-file header comment.
const GENERATED_HEADER_MIN_BODY_LINES: usize = 80;

/// Maximum leading new-file content lines inspected for generated-file header
/// comments.
pub(super) const GENERATED_HEADER_SCAN_LINES: usize = 12;

/// Maximum byte prefix of an extracted comment body inspected for
/// generated-file header markers so pathological multi-megabyte comment lines
/// stay bounded without truncating block-comment closing delimiters.
const MAX_GENERATED_HEADER_COMMENT_BYTES: usize = 256;

const GIT_EN85: &[u8; 85] =
    b"0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz!#$%&()*+-;<=>?@^_`{|}~";

const GIT_DE85: [u8; 128] = {
    let mut table = [u8::MAX; 128];
    let mut i = 0;
    while i < GIT_EN85.len() {
        table[GIT_EN85[i] as usize] = i as u8;
        i += 1;
    }
    table
};

/// Minimum deleted lines (`> 150`) required before folding a whole-file
/// deletion (`deleted file mode`).
const DELETED_FILE_MIN_LINES: usize = 151;

/// Minimum estimated token savings a single folded file must achieve over its
/// unfolded Stage 2 body after paying for the stub and recovery instruction.
const MIN_PER_FILE_FOLD_SAVINGS: usize = 32;

const TIER1_LOCKFILES: &[&[u8]] = &[
    b"Cargo.lock",
    b"package-lock.json",
    b"pnpm-lock.yaml",
    b"yarn.lock",
    b"poetry.lock",
    b"uv.lock",
    b"Gemfile.lock",
    b"composer.lock",
    b"Pipfile.lock",
    b"flake.lock",
    b"go.sum",
    b"Podfile.lock",
    b"pubspec.lock",
    b"mix.lock",
    b"bun.lock",
    b"bun.lockb",
];

const TIER1_MINIFIED_SUFFIXES: &[&[u8]] =
    &[b".min.js.map", b".min.css.map", b".min.js", b".min.css"];

/// Encoded patch block type inside a `GIT binary patch` section.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(super) enum BinaryBlockKind {
    Literal,
    Delta,
}

impl BinaryBlockKind {
    fn as_str(self) -> &'static str {
        match self {
            Self::Literal => "literal",
            Self::Delta => "delta",
        }
    }
}

/// Validated `literal <bytes>` or `delta <bytes>` block inside a `GIT binary patch`.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(super) struct BinaryBlock {
    pub(super) kind: BinaryBlockKind,
    pub(super) declared_bytes: u64,
}

/// File lifecycle kind for a unified `diff --git` section.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(super) enum FileMode {
    Modified,
    New,
    Deleted,
}

/// Deterministic Stage 2 folding reason for a text `diff --git` section.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(super) enum TextFoldReason {
    Lockfile,
    Codegen,
    Minified,
    GeneratedHeader,
    DeletedFile,
}

impl TextFoldReason {
    fn label(self) -> &'static str {
        match self {
            Self::Lockfile => "lockfile",
            Self::Codegen | Self::GeneratedHeader => "generated file",
            Self::Minified => "minified asset",
            Self::DeletedFile => "deleted file",
        }
    }
}

/// Summary metadata for a foldable `diff --git` section.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(super) enum FoldSpec {
    Text {
        reason: TextFoldReason,
        mode: FileMode,
        added: usize,
        deleted: usize,
        body_lines: usize,
    },
    BinaryPatch {
        first: BinaryBlock,
        second: Option<BinaryBlock>,
    },
}

/// Aggregated line counts and leading header-comment detection collected while
/// parsing a unified `diff --git` section.
pub(super) struct TextSectionStats {
    pub(super) added: usize,
    pub(super) deleted: usize,
    pub(super) body_lines: usize,
    pub(super) first_hunk_starts_at_new_line_1: bool,
    pub(super) has_generated_header: bool,
}

/// Classifies a validated `diff --git` text section for Stage 2 folding.
pub(super) fn classify_text_section(
    decoded_path: &[u8],
    mode: FileMode,
    stats: &TextSectionStats,
) -> Option<FoldSpec> {
    let basename = match decoded_path.iter().rposition(|&b| b == b'/') {
        Some(pos) => &decoded_path[pos + 1..],
        None => decoded_path,
    };
    if basename.is_empty() || is_excluded_asset(basename) {
        return None;
    }

    if let Some(reason) = classify_tier1_basename(basename)
        && stats.body_lines >= TIER1_MIN_BODY_LINES
    {
        return Some(FoldSpec::Text {
            reason,
            mode,
            added: stats.added,
            deleted: stats.deleted,
            body_lines: stats.body_lines,
        });
    }

    if mode != FileMode::Deleted
        && (mode == FileMode::New || stats.first_hunk_starts_at_new_line_1)
        && stats.body_lines >= GENERATED_HEADER_MIN_BODY_LINES
        && stats.has_generated_header
    {
        return Some(FoldSpec::Text {
            reason: TextFoldReason::GeneratedHeader,
            mode,
            added: stats.added,
            deleted: stats.deleted,
            body_lines: stats.body_lines,
        });
    }

    if mode == FileMode::Deleted
        && stats.added == 0
        && stats.body_lines == stats.deleted
        && stats.deleted >= DELETED_FILE_MIN_LINES
    {
        return Some(FoldSpec::Text {
            reason: TextFoldReason::DeletedFile,
            mode,
            added: 0,
            deleted: stats.deleted,
            body_lines: stats.body_lines,
        });
    }

    None
}

/// Parses and validates the `literal`/`delta` base85 block(s) immediately
/// following a `GIT binary patch` header line.
///
/// Supports both single-block (forward-only) and standard Git two-block
/// (forward + reverse) binary patches. Returns `None` on any truncated stream,
/// missing terminating blank line, invalid encoded line length, or non-base85
/// byte so malformed input always fails open.
pub(super) fn parse_git_binary_patch(
    lines: &[&str],
    start: usize,
) -> Option<(usize, BinaryBlock, Option<BinaryBlock>)> {
    let (after_first, first) = parse_binary_block(lines, start)?;
    if after_first < lines.len() && parse_binary_block_header(lines[after_first]).is_some() {
        let (after_second, second) = parse_binary_block(lines, after_first)?;
        Some((after_second, first, Some(second)))
    } else {
        Some((after_first, first, None))
    }
}

/// Renders the single-line Stage 2 replacement stub for a folded file section.
pub(super) fn render_stub(
    spec: &FoldSpec,
    key: &str,
    recovery: &RecoveryMethod,
    ending: &str,
) -> String {
    let hint = recovery_instruction(key, recovery);
    match *spec {
        FoldSpec::Text {
            reason,
            mode,
            added,
            deleted,
            body_lines,
        } => {
            let label = reason.label();
            match mode {
                FileMode::Deleted => {
                    format!("[Folded {label}: -{deleted} lines. {hint}]{ending}")
                }
                FileMode::New => {
                    format!("[Folded {label}: +{added} lines. {hint}]{ending}")
                }
                FileMode::Modified => {
                    format!(
                        "[Folded {label}: +{added}/-{deleted} lines ({body_lines} lines). {hint}]{ending}"
                    )
                }
            }
        }
        FoldSpec::BinaryPatch { first, second } => match second {
            Some(second) => format!(
                "[Folded GIT binary patch: {} {} bytes, {} {} bytes. {hint}]{ending}",
                first.kind.as_str(),
                first.declared_bytes,
                second.kind.as_str(),
                second.declared_bytes,
            ),
            None => format!(
                "[Folded GIT binary patch: {} {} bytes. {hint}]{ending}",
                first.kind.as_str(),
                first.declared_bytes,
            ),
        },
    }
}

/// Returns true when replacing `unfolded_body` with `stub` shrinks bytes,
/// characters, and estimated tokens by at least [`MIN_PER_FILE_FOLD_SAVINGS`].
pub(super) fn saves_enough_to_fold(unfolded_body: &str, stub: &str) -> bool {
    stub.len() < unfolded_body.len()
        && stub.chars().count() < unfolded_body.chars().count()
        && estimate_tokens(unfolded_body).saturating_sub(estimate_tokens(stub))
            >= MIN_PER_FILE_FOLD_SAVINGS
}

fn is_excluded_asset(basename: &[u8]) -> bool {
    ends_with_ignore_ascii_case(basename, b".snap")
        || ends_with_ignore_ascii_case(basename, b".svg")
}

fn ends_with_ignore_ascii_case(haystack: &[u8], suffix: &[u8]) -> bool {
    haystack
        .len()
        .checked_sub(suffix.len())
        .is_some_and(|start| haystack[start..].eq_ignore_ascii_case(suffix))
}

fn classify_tier1_basename(basename: &[u8]) -> Option<TextFoldReason> {
    if TIER1_LOCKFILES.contains(&basename) {
        return Some(TextFoldReason::Lockfile);
    }
    if TIER1_MINIFIED_SUFFIXES
        .iter()
        .any(|suffix| basename.len() > suffix.len() && basename.ends_with(suffix))
    {
        return Some(TextFoldReason::Minified);
    }
    if (basename.len() > b".pb.go".len() && basename.ends_with(b".pb.go"))
        || (basename.len() > b"_pb2.py".len() && basename.ends_with(b"_pb2.py"))
        || has_generated_infix(basename)
    {
        return Some(TextFoldReason::Codegen);
    }
    None
}

fn has_generated_infix(basename: &[u8]) -> bool {
    const INFIX: &[u8] = b".generated.";
    if basename.len() <= INFIX.len() + 1 {
        return false;
    }
    basename[1..basename.len() - 1]
        .windows(INFIX.len())
        .any(|window| window == INFIX)
}

#[derive(Clone, Copy, PartialEq, Eq)]
enum BlockComment {
    None,
    CStyle,
    Html,
}

/// Inspects up to [`GENERATED_HEADER_SCAN_LINES`] leading new-file lines for
/// generated-file header comment markers, tracking block-comment delimiters on
/// complete lines before bounding per-line marker inspection.
pub(super) fn has_generated_header<'a>(
    path: &[u8],
    top_new_lines: impl IntoIterator<Item = &'a str>,
) -> bool {
    let markdown = ends_with_ignore_ascii_case(path, b".md")
        || ends_with_ignore_ascii_case(path, b".markdown");
    let mut block = BlockComment::None;
    let mut saw_generated_by = false;
    let mut saw_do_not_edit = false;

    for raw in top_new_lines.into_iter().take(GENERATED_HEADER_SCAN_LINES) {
        let trimmed = raw
            .trim_start_matches('\u{feff}')
            .trim_start_matches([' ', '\t']);
        // In Markdown, headings and list items can discuss generated code.
        // Only scan HTML comments, including their continuation lines.
        if markdown && block == BlockComment::None && !trimmed.starts_with("<!--") {
            continue;
        }
        let Some(comment_body) = extract_comment_body(trimmed, &mut block) else {
            continue;
        };
        let inspected = prefix_within_bytes(comment_body, MAX_GENERATED_HEADER_COMMENT_BYTES);
        let lower = inspected.to_ascii_lowercase();
        if lower.contains("code generated")
            || lower.contains("automatically generated")
            || lower.contains("auto-generated")
            || contains_at_generated(&lower)
        {
            return true;
        }
        saw_generated_by |= lower.contains("generated by");
        saw_do_not_edit |= lower.contains("do not edit");
        if saw_generated_by && saw_do_not_edit {
            return true;
        }
    }
    false
}

fn prefix_within_bytes(s: &str, max_bytes: usize) -> &str {
    if s.len() <= max_bytes {
        return s;
    }
    let mut end = max_bytes;
    while end > 0 && !s.is_char_boundary(end) {
        end -= 1;
    }
    &s[..end]
}

fn extract_comment_body<'a>(trimmed: &'a str, block: &mut BlockComment) -> Option<&'a str> {
    match *block {
        BlockComment::CStyle => {
            let body = if let Some(end) = trimmed.find("*/") {
                *block = BlockComment::None;
                &trimmed[..end]
            } else {
                trimmed
            };
            return Some(body.trim_start_matches(['*', ' ', '\t']).trim_end());
        }
        BlockComment::Html => {
            let body = if let Some(end) = trimmed.find("-->") {
                *block = BlockComment::None;
                &trimmed[..end]
            } else {
                trimmed
            };
            return Some(body.trim());
        }
        BlockComment::None => {}
    }

    if let Some(rest) = trimmed.strip_prefix("/*") {
        let body = if let Some(end) = rest.find("*/") {
            &rest[..end]
        } else {
            *block = BlockComment::CStyle;
            rest
        };
        return Some(body.trim_start_matches(['*', ' ', '\t']).trim_end());
    }
    if let Some(rest) = trimmed.strip_prefix("<!--") {
        let body = if let Some(end) = rest.find("-->") {
            &rest[..end]
        } else {
            *block = BlockComment::Html;
            rest
        };
        return Some(body.trim());
    }
    if let Some(rest) = trimmed.strip_prefix("//") {
        return Some(rest.trim_start_matches(['/', '!', ' ', '\t']).trim_end());
    }
    if let Some(rest) = trimmed.strip_prefix("--") {
        return Some(rest.trim_start_matches(['-', ' ', '\t']).trim_end());
    }
    if let Some(rest) = trimmed
        .strip_prefix('#')
        .or_else(|| trimmed.strip_prefix(';'))
        .or_else(|| trimmed.strip_prefix('*'))
    {
        return Some(
            rest.trim_start_matches(['#', ';', '*', ' ', '\t'])
                .trim_end(),
        );
    }
    None
}

fn contains_at_generated(lower: &str) -> bool {
    const NEEDLE: &str = "@generated";
    lower.match_indices(NEEDLE).any(|(pos, _)| {
        let after = &lower[pos + NEEDLE.len()..];
        !after
            .chars()
            .next()
            .is_some_and(|c| c.is_ascii_alphanumeric() || c == '_')
    })
}

fn parse_binary_block(lines: &[&str], start: usize) -> Option<(usize, BinaryBlock)> {
    let raw_header = *lines.get(start)?;
    let block = parse_binary_block_header(raw_header)?;
    let mut cursor = start + 1;
    let mut data_lines = 0usize;
    while let Some(&raw) = lines.get(cursor) {
        if !raw.ends_with('\n') {
            return None;
        }
        let body = raw.trim_end_matches(['\r', '\n']);
        if body.is_empty() {
            // Git always zlib-compresses binary patch payloads, including empty
            // files (`literal 0` emits `HcmV?d00001`), so every valid block has
            // at least one base85 line before the terminating blank line.
            return (data_lines > 0).then_some((cursor + 1, block));
        }
        if !is_valid_git_base85_line(body) {
            return None;
        }
        data_lines += 1;
        cursor += 1;
    }
    // Reached EOF without the blank line that terminates a Git binary block.
    None
}

fn parse_binary_block_header(raw: &str) -> Option<BinaryBlock> {
    if !raw.ends_with('\n') {
        return None;
    }
    let trimmed = raw.trim_end_matches(['\r', '\n']);
    let (kind, rest) = if let Some(rest) = trimmed.strip_prefix("literal ") {
        (BinaryBlockKind::Literal, rest)
    } else {
        let rest = trimmed.strip_prefix("delta ")?;
        (BinaryBlockKind::Delta, rest)
    };
    if !is_canonical_decimal(rest) {
        return None;
    }
    let declared_bytes = rest.parse::<u64>().ok()?;
    if kind == BinaryBlockKind::Delta && declared_bytes == 0 {
        return None;
    }
    Some(BinaryBlock {
        kind,
        declared_bytes,
    })
}

fn is_canonical_decimal(s: &str) -> bool {
    let bytes = s.as_bytes();
    match bytes {
        [] => false,
        [b'0'] => true,
        [b'1'..=b'9', rest @ ..] => rest.iter().all(u8::is_ascii_digit),
        _ => false,
    }
}

fn is_valid_git_base85_line(body: &str) -> bool {
    let bytes = body.as_bytes();
    let Some(&first) = bytes.first() else {
        return false;
    };
    let raw_len = match first {
        b'A'..=b'Z' => usize::from(first - b'A') + 1,
        b'a'..=b'z' => usize::from(first - b'a') + 27,
        _ => return false,
    };
    let expected_len = 1 + raw_len.div_ceil(4) * 5;
    if bytes.len() != expected_len {
        return false;
    }
    bytes[1..].as_chunks::<5>().0.iter().all(|chunk| {
        let mut acc = 0u64;
        for &b in chunk {
            let Some(digit) = decode_git_base85_digit(b) else {
                return false;
            };
            acc = acc * 85 + u64::from(digit);
        }
        acc <= u64::from(u32::MAX)
    })
}

fn decode_git_base85_digit(b: u8) -> Option<u8> {
    let digit = *GIT_DE85.get(usize::from(b))?;
    (digit != u8::MAX).then_some(digit)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn base85_alphabet_matches_git_en85_table() {
        assert_eq!(GIT_EN85.len(), 85);
        for byte in 0u8..=255 {
            assert_eq!(
                decode_git_base85_digit(byte),
                GIT_EN85.iter().position(|&c| c == byte).map(|i| i as u8),
                "byte {byte:#x}"
            );
        }
        // `|NsC0` == u32::MAX (valid); `|NsC1` and `~~~~~` exceed u32::MAX (invalid).
        assert!(is_valid_git_base85_line("A|NsC0"));
        assert!(!is_valid_git_base85_line("A|NsC1"));
        assert!(!is_valid_git_base85_line("A~~~~~"));
    }

    #[test]
    fn validates_real_git_binary_blocks_and_rejects_malformed() {
        let lines = [
            "delta 22\n",
            "WcmX@WbAV?;3eSHy$jRSuffWFw9uDsS\n",
            "\n",
            "delta 11\n",
            "ScmX@WbAV@K!3EZd4Fv!mp#=~C\n",
            "\n",
        ];
        let (end, first, second) = parse_git_binary_patch(&lines, 0).unwrap();
        assert_eq!(end, 6);
        assert_eq!(
            first,
            BinaryBlock {
                kind: BinaryBlockKind::Delta,
                declared_bytes: 22,
            }
        );
        assert_eq!(
            second,
            Some(BinaryBlock {
                kind: BinaryBlockKind::Delta,
                declared_bytes: 11,
            })
        );

        // Missing terminating blank line must fail open.
        assert!(parse_git_binary_patch(&lines[..5], 0).is_none());
        // Truncated base85 payload (wrong length for 'W' = 23 bytes -> 31 chars) fails open.
        let bad_len = ["delta 22\n", "WcmX@WbAV?;3eSHy\n", "\n"];
        assert!(parse_git_binary_patch(&bad_len, 0).is_none());
        // Invalid alphabet character (space) fails open.
        let bad_char = ["delta 22\n", "WcmX@WbAV?;3eSHy$jRSuffWFw9uDs \n", "\n"];
        assert!(parse_git_binary_patch(&bad_char, 0).is_none());
        // Base85 5-char group exceeding u32::MAX fails open.
        let bad_overflow = ["literal 1\n", "A~~~~~\n", "\n"];
        assert!(parse_git_binary_patch(&bad_overflow, 0).is_none());
        // Real Git `literal 0` block (empty file side of added/deleted binary)
        // encodes an 8-byte empty zlib stream (`HcmV?d00001`).
        let zero_lit = ["literal 0\n", "HcmV?d00001\n", "\n"];
        let (end_zero, block_zero, second_zero) = parse_git_binary_patch(&zero_lit, 0).unwrap();
        assert_eq!(end_zero, 3);
        assert_eq!(block_zero.declared_bytes, 0);
        assert!(second_zero.is_none());
        // `literal 0` without any encoded payload is invalid.
        assert!(parse_git_binary_patch(&["literal 0\n", "\n"], 0).is_none());
        // Delta 0 is invalid.
        assert!(parse_git_binary_patch(&["delta 0\n", "\n"], 0).is_none());
    }

    #[test]
    fn tier1_and_exclusions_match_expected_paths() {
        let stats = TextSectionStats {
            added: 40,
            deleted: 0,
            body_lines: 40,
            first_hunk_starts_at_new_line_1: true,
            has_generated_header: false,
        };
        for (path, expected) in [
            ("Cargo.lock", Some(TextFoldReason::Lockfile)),
            ("web/package-lock.json", Some(TextFoldReason::Lockfile)),
            ("api/v1/service.pb.go", Some(TextFoldReason::Codegen)),
            ("vendor/pkg/service.pb.go", Some(TextFoldReason::Codegen)),
            ("proto/types_pb2.py", Some(TextFoldReason::Codegen)),
            ("src/schema.generated.ts", Some(TextFoldReason::Codegen)),
            ("dist/app.min.js", Some(TextFoldReason::Minified)),
            ("dist/app.min.css.map", Some(TextFoldReason::Minified)),
            ("tests/foo.snap", None),
            ("tests/foo.generated.snap", None),
            ("assets/logo.svg", None),
            ("assets/icon.generated.svg", None),
            ("vendor/lib/util.go", None),
            (".min.js", None),
            (".generated.ts", None),
        ] {
            let got =
                classify_text_section(path.as_bytes(), FileMode::Modified, &stats).map(|spec| {
                    match spec {
                        FoldSpec::Text { reason, .. } => reason,
                        FoldSpec::BinaryPatch { .. } => unreachable!(),
                    }
                });
            assert_eq!(got, expected, "path={path}");
        }
    }

    #[test]
    fn generated_header_requires_comment_prefix_and_top_lines() {
        let lines = [
            "/*",
            "  Code generated by openapi-generator. DO NOT EDIT.",
            "*/",
        ];
        assert!(has_generated_header(b"api.c", lines));

        let split = ["# Generated by sqlc", "# Do not edit manually"];
        assert!(has_generated_header(b"api.py", split));

        let non_comment = [
            "fn main() {",
            "    let msg = \"Code generated by tool. Do not edit.\";",
            "}",
        ];
        assert!(!has_generated_header(b"api.rs", non_comment));

        // A single-line `/* ... */` comment longer than 256 bytes must still
        // close on line 1 so a code string literal on line 2 is not misread.
        let long_comment = format!("/* {} */", "x".repeat(320));
        let long_comment_then_code = [
            long_comment.as_str(),
            "const MSG: &str = \"Code generated by tool. Do not edit.\";",
        ];
        assert!(!has_generated_header(b"api.rs", long_comment_then_code));

        let at_gen_ident = ["// @generated_fixture"];
        assert!(!has_generated_header(b"api.rs", at_gen_ident));
        let at_gen = ["// @generated"];
        assert!(has_generated_header(b"api.rs", at_gen));
    }
}
