//! Streaming literal match for captured health-probe output.

/// Retain only a prefix table and the current match length. The prefix
/// table avoids rescanning input on repeated, overlapping partial matches.
pub(super) struct OutputMatcher<'a> {
    pattern: &'a [u8],
    fallback: Vec<usize>,
    matched: usize,
}

impl<'a> OutputMatcher<'a> {
    pub(super) fn new(pattern: &'a str) -> Self {
        let pattern = pattern.as_bytes();
        let mut fallback = vec![0; pattern.len()];
        let mut matched = 0;
        for i in 1..pattern.len() {
            while matched > 0 && pattern[matched] != pattern[i] {
                matched = fallback[matched - 1];
            }
            if pattern[matched] == pattern[i] {
                matched += 1;
            }
            fallback[i] = matched;
        }
        Self {
            pattern,
            fallback,
            matched: 0,
        }
    }

    pub(super) fn is_match(&self) -> bool {
        self.matched == self.pattern.len()
    }

    pub(super) fn push(&mut self, chunk: &[u8]) {
        if self.is_match() {
            return;
        }
        for &byte in chunk {
            while self.matched > 0 && self.pattern[self.matched] != byte {
                self.matched = self.fallback[self.matched - 1];
            }
            if self.pattern[self.matched] == byte {
                self.matched += 1;
                if self.is_match() {
                    break;
                }
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::OutputMatcher;

    #[test]
    fn match_can_start_in_an_overlapping_prefix_and_cross_chunks() {
        let mut matcher = OutputMatcher::new("aaaab");
        matcher.push(b"aabaaaa");
        assert!(!matcher.is_match());
        matcher.push(b"ab tail");
        assert!(matcher.is_match());
        matcher.push(b"more output");
        assert!(matcher.is_match());
    }

    #[test]
    fn empty_pattern_matches_without_output() {
        let mut matcher = OutputMatcher::new("");
        matcher.push(b"output");
        assert!(matcher.is_match());
    }
}
