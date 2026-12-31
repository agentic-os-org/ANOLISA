//! Paste handling for card captures.

use super::{CardInputState, RawInputCapture};

pub(super) fn tracks_paste(capture: &RawInputCapture) -> bool {
    matches!(
        capture,
        RawInputCapture::PromptDraft { .. }
            | RawInputCapture::Approval { .. }
            | RawInputCapture::Consultation { .. }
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

    /// Whether a byte read on a decision card is pasted text to drop.
    ///
    /// Dropped text must not decide the card, open its details, or stay behind
    /// as typed text that would refuse the next Enter. Without paste markers,
    /// a line break refused because text preceded it marks the rest of its read
    /// as pasted: a person cannot have seen the card react in between.
    pub(super) fn is_pasted_decision_byte(
        &self,
        capture: &RawInputCapture,
        byte: u8,
        line_break_refused: bool,
    ) -> bool {
        matches!(
            capture,
            RawInputCapture::Approval { .. } | RawInputCapture::Consultation { .. }
        ) && (self.pasting || line_break_refused)
            && !matches!(byte, super::CTRL_C | 0x1b)
    }
}
