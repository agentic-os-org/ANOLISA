//! Differential coverage against the original exhaustive scanner.

use super::*;

const MIXED_RULES: &[u8] = r#"
- {ubuntu: a, alinux: b, direction: bidirectional, auto_apply: always}
- {ubuntu: ab, alinux: longest, direction: bidirectional, auto_apply: always}
- {ubuntu: b, alinux: c, direction: bidirectional, auto_apply: always}
- {ubuntu: cat, alinux: dog, direction: bidirectional, auto_apply: always, match: token}
- {ubuntu: cat/path, alinux: dog/path, direction: bidirectional, auto_apply: never}
- {ubuntu: forward, alinux: reverse, direction: ubuntu_to_alinux_only, auto_apply: always}
- {ubuntu: same, alinux: same, direction: bidirectional, auto_apply: always}
- {ubuntu: é, alinux: ê, direction: bidirectional, auto_apply: always}
- {ubuntu: éclair, alinux: pastry, direction: bidirectional, auto_apply: never}
- {ubuntu: 😀, alinux: 😁, direction: bidirectional, auto_apply: always}
"#
.as_bytes();

// Keep file-order candidates and the pre-index matching algorithm independent
// of FirstByteIndex, so omitted candidates and precedence changes are visible.
fn exhaustive_apply(compiled: &rules::CompiledRules, input: &str) -> String {
    let mut out = String::new();
    let mut i = 0;
    while i < input.len() {
        let mut best_from: Option<&str> = None;
        let mut best_to: Option<&str> = None;
        for rule in &compiled.rules {
            if rule.match_mode.matches(input, i, &rule.source)
                && best_from.is_none_or(|best| rule.source.len() > best.len())
            {
                best_from = Some(&rule.source);
                best_to = Some(&rule.target);
            }
        }
        for protection in &compiled.protects {
            if protection.match_mode.matches(input, i, &protection.source)
                && best_from.is_none_or(|best| protection.source.len() > best.len())
            {
                best_from = Some(&protection.source);
                best_to = None;
            }
        }
        if let Some(from) = best_from {
            out.push_str(best_to.unwrap_or(from));
            i += from.len();
        } else if let Some(ch) = input[i..].chars().next() {
            out.push(ch);
            i += ch.len_utf8();
        } else {
            unreachable!("i < input.len() guarantees a non-empty remainder");
        }
    }
    out
}

#[test]
fn indexed_scanner_preserves_overlap_boundaries_and_unicode() -> Result<(), OsAdapterError> {
    let stage = OsAdapterStage::from_bytes(MIXED_RULES, OsTarget::Alinux, Path::new("mixed"))?;
    for (input, expected) in [
        ("", ""),
        ("ab a b", "longest b c"),
        ("cat cat2 _cat cat/path", "dog cbt2 _dog cat/path"),
        ("forward reverse same", "reverse reverse same"),
        (
            "é ê éclair 😀 😁 \0\u{10ffff}",
            "ê ê éclair 😁 😁 \0\u{10ffff}",
        ),
    ] {
        assert_eq!(stage.apply(input), expected, "input={input:?}");
    }
    let reverse = OsAdapterStage::from_bytes(MIXED_RULES, OsTarget::Ubuntu, Path::new("mixed"))?;
    assert_eq!(reverse.apply("reverse b c ê 😁"), "reverse a b é 😀");
    Ok(())
}

#[test]
fn indexed_scanner_matches_exhaustive_scan_for_both_catalogs() -> Result<(), OsAdapterError> {
    for bytes in [MIXED_RULES, BUILTIN_RULES] {
        for target in [OsTarget::Ubuntu, OsTarget::Alinux] {
            let path = Path::new("differential");
            let compiled = rules::compile(bytes, target, path)?;
            let stage = OsAdapterStage::from_bytes(bytes, target, path)?;
            let sources = compiled
                .rules
                .iter()
                .map(|rule| rule.source.as_str())
                .chain(compiled.protects.iter().map(|rule| rule.source.as_str()));
            let mut combined = String::new();
            for source in sources {
                // Exercise matches and token rejections next to ASCII, Unicode,
                // punctuation, and another source with the same leading byte.
                for (prefix, suffix) in [("", ""), ("x", "2"), ("_", "/"), ("é", "😀")] {
                    let input = format!("{prefix}{source}{suffix} {source}{source}\n");
                    assert_eq!(
                        stage.apply(&input),
                        exhaustive_apply(&compiled, &input),
                        "target={target:?}, input={input:?}"
                    );
                }
                combined.push_str(source);
                combined.push('\n');
            }
            combined.push_str("\0 unmatched 中文 ê 😁 \u{10ffff}");
            assert_eq!(
                stage.apply(&combined),
                exhaustive_apply(&compiled, &combined)
            );
        }
    }
    Ok(())
}
