//! Boundary checks for signed download query keys.

use super::*;

const URL: &str = "https://downloads.example.com/file?token=abc-123";

fn protect(text: &str) -> Option<String> {
    shield(text, &["downloads.example.com".into()])
}

#[test]
fn only_whole_https_links_with_one_supported_query_are_eligible() {
    for word in [
        "token=abc",
        "http://downloads.example.com/file?token=abc",
        "https://downloads.example.com.evil.test/file?token=abc",
        "https://sub.downloads.example.com/file?token=abc",
        "https://downloads.example.com@evil.test/file?token=abc",
        "https://user:pass@downloads.example.com/file?token=abc",
        "https://downloads.example.com:443/file?token=abc",
        "https://downloads.example.com/file?password=abc",
        "https://downloads.example.com/file?token=",
        "https://downloads.example.com/a%ZZ?token=abc",
        "https://downloads.example.com/file?token=abc#fragment",
        "https://downloads.example.com/file?token=abc&password=xyz",
        "https://downloads.example.com/file?token=abc&token=xyz",
        "https://downloads.example.com/file?token=abc\\xyz",
        "https://evil.test/?redirect=https://downloads.example.com/file?token=abc",
    ] {
        assert_eq!(protect(word), None, "{word}");
    }
    assert_eq!(shield(URL, &[]), None);
    assert_eq!(protect(&format!("{URL} ?~url~=collision")), None);
}

#[test]
fn restoration_requires_intact_unique_marker_sequence() {
    for (key, alias) in KEYS {
        assert_eq!(key.len(), alias.len());
    }
    let text = format!("界\t{URL}\n\"{}\" secret", URL.replace("token", "sig"));
    let input = protect(&text).unwrap();
    assert_eq!(input.matches(MARKER).count(), 2);
    assert_eq!(
        restore(&input, input.replace("secret", "[MASKED]")).unwrap(),
        text.replace("secret", "[MASKED]")
    );
    for changed in [
        input.replace("?~url~=", ""),
        input.replace("abc-123", "other"),
        input.replace("downloads", "other"),
        input.replace("~url~", "~s~"),
        format!("{input} {input}"),
        input.split_whitespace().rev().collect::<Vec<_>>().join(" "),
    ] {
        assert_eq!(restore(&input, changed), Err("unsupported_pii_result"));
    }
}
