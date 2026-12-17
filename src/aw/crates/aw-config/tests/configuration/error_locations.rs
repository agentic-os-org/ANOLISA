//! Document errors report plain source locations, not `Some(..)` wrappers.

use super::{Error, VALIDATOR};

#[test]
fn document_errors_print_plain_source_locations() {
    let duplicate = VALIDATOR
        .parse(b"a: 1\nb: 2\na: 3\n")
        .err()
        .expect("duplicate key accepted");
    let Error::Document {
        reason,
        line: Some(line),
        column: Some(column),
        ..
    } = &duplicate
    else {
        panic!("expected located document error, got {duplicate:?}");
    };
    assert_eq!(
        duplicate.to_string(),
        format!("invalid AW configuration: {reason} (line {line}, column {column})")
    );
    let encoding = VALIDATOR
        .parse(&[0xff, 0xfe, b'a', 0])
        .err()
        .expect("non-UTF-8 input accepted");
    assert_eq!(
        encoding.to_string(),
        "invalid AW configuration: expected UTF-8 input"
    );

    let line_only = Error::Document {
        reason: "invalid YAML syntax or scalar",
        line: Some(12),
        column: None,
    };
    assert_eq!(
        line_only.to_string(),
        "invalid AW configuration: invalid YAML syntax or scalar (line 12)"
    );
}
