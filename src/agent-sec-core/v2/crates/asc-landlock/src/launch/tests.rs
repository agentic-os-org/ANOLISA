use super::require_abi;

#[test]
fn minimum_abi_includes_truncate_support() {
    for unsupported in [0, 1, 2] {
        assert!(require_abi(unsupported).is_err());
    }
    for supported in [3, 4, 5, 20] {
        assert!(require_abi(supported).is_ok());
    }
}
