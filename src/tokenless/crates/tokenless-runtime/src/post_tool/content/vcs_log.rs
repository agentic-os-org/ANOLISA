use tokenless_compressors::VcsLogCompressor;

/// Standard `git log` / `git show --stat` output recognized by its domain compressor.
pub(super) fn is_vcs_log(content: &str) -> bool {
    VcsLogCompressor::detect(content)
}
