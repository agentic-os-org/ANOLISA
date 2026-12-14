/// Parse a boolean environment override after trimming surrounding whitespace.
/// Blank values are unset. `1`, `true`, and `yes` are true, ignoring ASCII
/// case. Other non-empty values are false.
pub fn parse_env_bool(value: &str) -> Option<bool> {
    let value = value.trim();
    (!value.is_empty()).then(|| {
        value == "1" || value.eq_ignore_ascii_case("true") || value.eq_ignore_ascii_case("yes")
    })
}
