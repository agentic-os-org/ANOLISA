//! cosh-core library re-exports for examples and tests.

#[cfg(test)]
macro_rules! library_tests {
    ($($item:item)*) => {$($item)*};
}

#[path = "config/guarded.rs"]
#[allow(dead_code)]
mod config_file;
pub mod provider;
// The library target only exposes provider constructors; the binary consumes the
// remaining redaction boundaries for hooks and sessions.
#[allow(dead_code)]
mod redaction;
