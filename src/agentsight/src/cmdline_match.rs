//! Positional command-line glob matching for process discovery.
use glob::Pattern;

/// Match cmdline args against glob patterns position-by-position.
///
/// Rules:
/// - `patterns[i]` is matched against `cmdline[i]` using glob (case-insensitive)
/// - If patterns is shorter than cmdline, extra cmdline args are ignored (prefix match)
/// - If cmdline is shorter than patterns, returns false (not enough args)
/// - `"*"` matches any value at that position
pub fn match_cmdline_glob(patterns: &[String], cmdline: &[String]) -> bool {
    if cmdline.len() < patterns.len() {
        return false;
    }
    for (pat, arg) in patterns.iter().zip(cmdline.iter()) {
        let pat_lower = pat.to_lowercase();
        let arg_lower = arg.to_lowercase();
        // Fast path for literal "*"
        if pat_lower == "*" {
            continue;
        }
        match Pattern::new(&pat_lower) {
            Ok(p) => {
                if !p.matches(&arg_lower) {
                    return false;
                }
            }
            Err(_) => return false,
        }
    }
    true
}
