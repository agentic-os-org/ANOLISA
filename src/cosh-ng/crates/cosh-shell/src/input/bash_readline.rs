use std::sync::atomic::{AtomicU8, Ordering};
use std::sync::Arc;

use super::InputClassifier;

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
#[repr(u8)]
pub(crate) enum BashReadlineMode {
    Modern = 0,
    Legacy = 1,
    Unavailable = 2,
}

#[derive(Clone, Debug, Default)]
pub(crate) struct BashReadlineState(Arc<AtomicU8>);

impl BashReadlineState {
    pub(crate) fn set_legacy_available(&self, available: bool) {
        let mode = if available {
            BashReadlineMode::Legacy
        } else {
            BashReadlineMode::Unavailable
        };
        self.0.store(mode as u8, Ordering::Relaxed);
    }

    pub(crate) fn mode(&self) -> BashReadlineMode {
        match self.0.load(Ordering::Relaxed) {
            1 => BashReadlineMode::Legacy,
            2 => BashReadlineMode::Unavailable,
            _ => BashReadlineMode::Modern,
        }
    }
}

impl PartialEq for BashReadlineState {
    fn eq(&self, other: &Self) -> bool {
        Arc::ptr_eq(&self.0, &other.0) || self.mode() == other.mode()
    }
}

impl Eq for BashReadlineState {}

impl InputClassifier {
    pub(crate) fn with_bash_readline_state(mut self, state: BashReadlineState) -> Self {
        self.bash_readline_state = state;
        self
    }

    pub(crate) fn bash_legacy_readline(&self) -> bool {
        self.bash_readline_state.mode() == BashReadlineMode::Legacy
    }

    pub(crate) fn bash_readline_available(&self) -> bool {
        self.bash_readline_state.mode() != BashReadlineMode::Unavailable
    }
}
