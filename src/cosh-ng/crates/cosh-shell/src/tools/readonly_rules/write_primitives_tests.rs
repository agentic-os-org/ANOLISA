//! Write-primitive rejection coverage for the readonly spec layer.
//!
//! Declared only from `lib.rs` (the `traversal_tests` pattern) so the
//! cases stay out of the lib/bin test overlap ratchet
//! (`scripts/check-test-inventory.sh`): the module is compiled for the
//! `--lib` target only, while `main.rs` does not declare it.

use crate::tools::readonly_rules::is_readonly_command;

fn tokens(cmd: &str) -> Vec<String> {
    cmd.split_whitespace().map(String::from).collect()
}

fn allowed(cmd: &str) -> bool {
    is_readonly_command(&tokens(cmd))
}

#[test]
fn readonly_specs_reject_write_primitives() {
    // GNU uniq's second file operand is the OUTPUT file: `uniq INPUT
    // OUTPUT` rewrites OUTPUT wholesale (an rc-file overwrite persists
    // code execution for the next shell). Single-input forms, including
    // the `-f N`/`-w N` value spellings, stay readonly.
    assert!(allowed("uniq file.txt"));
    assert!(allowed("uniq -c file.txt"));
    assert!(allowed("uniq -w 5 file.txt"));
    assert!(allowed("uniq -f 2 -c file.txt"));
    assert!(!allowed("uniq in.txt out.txt"));
    assert!(!allowed("uniq -c in.txt out.txt"));
    assert!(!allowed("uniq -- in.txt out.txt"));
    assert!(!allowed("uniq -w 5 in.txt out.txt"));
    assert!(allowed("uniq -s 3 file.txt"));
    assert!(!allowed("uniq -s 3 in.txt out.txt"));
}
