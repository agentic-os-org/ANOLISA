//! Bracketed-paste payload handling for text-capable card captures.

use super::{CardInputState, RawInputCapture};

pub(super) fn tracks_paste(capture: &RawInputCapture) -> bool {
    matches!(
        capture,
        RawInputCapture::PromptDraft { .. }
            | RawInputCapture::TextQuestion { .. }
            | RawInputCapture::Question {
                allow_free_text: true,
                ..
            }
    )
}

/// Matches the complete paste closer or a prefix split across reads.
pub(super) fn is_paste_closer_prefix(bytes: &[u8]) -> bool {
    const CLOSER: &[u8] = b"\x1b[201~";
    bytes.starts_with(CLOSER) || CLOSER.starts_with(bytes)
}

impl CardInputState {
    pub(super) fn pasting(&self, capture: &RawInputCapture) -> bool {
        self.pasting && tracks_paste(capture)
    }
}
