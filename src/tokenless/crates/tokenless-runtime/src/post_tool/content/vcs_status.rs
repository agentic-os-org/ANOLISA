use tokenless_compressors::VcsStatusCompressor;

/// Standard English `git status` output recognized by its domain compressor.
pub(super) fn is_vcs_status(content: &str) -> bool {
    VcsStatusCompressor::detect(content)
}
