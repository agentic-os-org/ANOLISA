//! Document errors report plain source locations, not `Some(..)` wrappers.

use super::{Error, VALIDATOR};

#[test]
fn document_errors_print_plain_source_locations() {
    let duplicate = VALIDATOR
        .parse(b"a: 1\nb: 2\na: 3\n")
        .err()
        .expect("duplicate key accepted");
    assert!(matches!(
        duplicate,
        Error::Document {
            line: Some(_),
            column: Some(_),
            ..
        }
    ));
    assert_eq!(
        duplicate.to_string(),
        "invalid AW configuration: duplicate mapping key (line 1, column 1)"
    );
    let encoding = VALIDATOR
        .parse(&[0xff, 0xfe, b'a', 0])
        .err()
        .expect("non-UTF-8 input accepted");
    assert_eq!(
        encoding.to_string(),
        "invalid AW configuration: expected UTF-8 input"
    );
}
