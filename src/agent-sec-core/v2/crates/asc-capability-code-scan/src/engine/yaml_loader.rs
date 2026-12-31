//! Decide whether a `yaml.load(` match selects a restricted loader.
//!
//! A regex cannot track arbitrarily nested brackets, so the rule matches every
//! `yaml.load(` and this scanner looks for the call's own `Loader=` keyword.
//! Strings, comments and nested calls in the other arguments are skipped.

/// Loaders that can construct arbitrary Python objects.
const UNSAFE_LOADERS: &[&[u8]] = &[
    b"Loader",
    b"CLoader",
    b"FullLoader",
    b"CFullLoader",
    b"UnsafeLoader",
    b"CUnsafeLoader",
];

/// Returns whether a call must be reported, given the text after its opening
/// parenthesis.
///
/// The call stays quiet only when it has its own `Loader=` keyword that does not
/// name an unsafe loader. Text that cannot be read as an argument list is
/// reported. `budget` is the number of bytes all calls of one scan may read
/// together; calls left over once it runs out are reported as well.
pub(super) fn is_unrestricted(arguments: &str, budget: &mut usize) -> bool {
    let mut cursor = Cursor {
        bytes: arguments.as_bytes(),
        pos: 0,
    };
    let unrestricted = cursor
        .find_loader(*budget)
        .is_none_or(|unsafe_name| unsafe_name);
    *budget = budget.saturating_sub(cursor.pos);
    unrestricted
}

struct Cursor<'a> {
    bytes: &'a [u8],
    pos: usize,
}

impl Cursor<'_> {
    /// Finds the top-level `Loader=` and returns whether it names an unsafe
    /// loader, or `None` when the call has no such keyword.
    fn find_loader(&mut self, limit: usize) -> Option<bool> {
        let mut depth = 0usize;
        // A keyword can only start an argument, so `my.Loader` or `x == Loader`
        // is not mistaken for one.
        let mut argument_start = true;
        while self.pos < limit {
            self.skip_trivia();
            let byte = self.peek()?;
            match byte {
                b'"' | b'\'' => self.skip_string(byte)?,
                b'(' | b'[' | b'{' => {
                    depth += 1;
                    self.pos += 1;
                }
                b')' | b']' | b'}' => {
                    depth = depth.checked_sub(1)?;
                    self.pos += 1;
                }
                _ if is_word(byte) => {
                    let is_keyword = self.word() == b"Loader" && argument_start && depth == 0;
                    if is_keyword && self.skip_assignment() {
                        return Some(self.names_unsafe_loader());
                    }
                }
                _ => self.pos += 1,
            }
            argument_start = byte == b',' && depth == 0;
        }
        None
    }

    fn peek(&self) -> Option<u8> {
        self.bytes.get(self.pos).copied()
    }

    /// Skips whitespace, line continuations and comments.
    fn skip_trivia(&mut self) {
        while let Some(byte) = self.peek() {
            match byte {
                b'#' => {
                    while self.peek().is_some_and(|byte| byte != b'\n') {
                        self.pos += 1;
                    }
                }
                b'\\' if matches!(self.bytes.get(self.pos + 1), Some(b'\n' | b'\r')) => {
                    self.pos += 2;
                }
                _ if byte.is_ascii_whitespace() => self.pos += 1,
                _ => return,
            }
        }
    }

    /// Skips a string literal, or returns `None` when it is not terminated.
    fn skip_string(&mut self, quote: u8) -> Option<()> {
        let triple = self.bytes[self.pos..].starts_with(&[quote; 3]);
        self.pos += if triple { 3 } else { 1 };
        loop {
            let byte = self.peek()?;
            if byte == b'\\' {
                self.pos += 2;
            } else if triple && self.bytes[self.pos..].starts_with(&[quote; 3]) {
                self.pos += 3;
                return Some(());
            } else if !triple && byte == quote {
                self.pos += 1;
                return Some(());
            } else if !triple && byte == b'\n' {
                return None;
            } else {
                self.pos += 1;
            }
        }
    }

    fn word(&mut self) -> &[u8] {
        let start = self.pos;
        while self.peek().is_some_and(is_word) {
            self.pos += 1;
        }
        &self.bytes[start..self.pos]
    }

    /// Skips a keyword argument's `=`, but not the `==` operator.
    fn skip_assignment(&mut self) -> bool {
        self.skip_trivia();
        if self.peek() != Some(b'=') || self.bytes.get(self.pos + 1) == Some(&b'=') {
            return false;
        }
        self.pos += 1;
        true
    }

    /// Reads a dotted name such as `yaml.SafeLoader` and checks its last part.
    fn names_unsafe_loader(&mut self) -> bool {
        loop {
            self.skip_trivia();
            let is_unsafe = UNSAFE_LOADERS.contains(&self.word());
            self.skip_trivia();
            if self.peek() != Some(b'.') {
                return is_unsafe;
            }
            self.pos += 1;
        }
    }
}

fn is_word(byte: u8) -> bool {
    byte.is_ascii_alphanumeric() || byte == b'_' || !byte.is_ascii()
}
