//! Backwards navigation for the multi-step `/auth` flow.
//!
//! `/auth` asks for one field per panel, so ESC has to mean "back one step" before it means
//! "abandon the flow": a typo in the Model field must not cost the user the API key and Base URL
//! they already confirmed. The decision is a pure transition on [`RuntimeAuthState`] so the card
//! dispatcher only has to choose between re-rendering the panel and cancelling it.

use super::menu::{management_entry_index, AuthManagementEntry};
use super::provider_management::{provider_actions, ExistingProvider, ProviderAction};
use super::runtime::{AuthPhase, RuntimeAuthState};

pub(super) fn focus<W: std::io::Write>(
    state: &mut crate::runtime::state::InlineState,
    id: &str,
    selected: usize,
    output: &mut W,
) -> std::io::Result<bool> {
    let Some(auth) = state.auth.state.as_mut() else {
        return Ok(false);
    };
    if !super::capture::matches_auth_capture(auth, id) {
        return Ok(false);
    }
    match auth.phase {
        AuthPhase::ManagingProviders => {
            auth.selected_provider = selected.min(
                super::menu::hosted_entry_count(
                    state.auth.host,
                    &auth.sysom,
                    auth.existing_providers.len(),
                )
                .saturating_sub(1),
            )
        }
        AuthPhase::SelectingProvider => {
            auth.selected_provider = selected.min(auth.providers.len().saturating_sub(1))
        }
        AuthPhase::ProviderAction { .. } => auth.selected_provider = selected,
        AuthPhase::ConfirmDelete { .. } => {
            super::delete_confirm::focus_delete_confirmation(auth, selected)
        }
        _ => return Ok(true),
    }
    super::prompt::clear_active_auth_panel(state, output)?;
    super::prompt::render_current_auth_panel(state, output)?;
    Ok(true)
}

/// What the caller must do after ESC was applied to the pending auth panel.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(super) enum BackOutcome {
    /// The flow moved one step back; clear the stale panel and render the current one.
    Redraw,
    /// There is no earlier step to return to; cancel the whole flow.
    Cancel,
}

pub(super) fn step_back_for_host(
    auth: &mut RuntimeAuthState,
    host: super::host::AuthHost,
) -> BackOutcome {
    if !host.is_guide() {
        return step_back(auth);
    }
    match auth.phase {
        AuthPhase::SelectingProvider => {
            auth.phase = AuthPhase::ManagingProviders;
            auth.selected_provider = super::menu::hosted_entry_index(
                host,
                &auth.sysom,
                auth.existing_providers.len(),
                AuthManagementEntry::AddNew,
            );
        }
        AuthPhase::ProviderAction { provider_idx } => {
            auth.phase = AuthPhase::ManagingProviders;
            auth.selected_provider = super::menu::hosted_entry_index(
                host,
                &auth.sysom,
                auth.existing_providers.len(),
                AuthManagementEntry::Existing(provider_idx),
            );
        }
        AuthPhase::ConfirmDelete { provider_idx } => {
            return_from_delete(auth, provider_idx);
        }
        _ => {
            let outcome = step_back(auth);
            if auth.phase != AuthPhase::FillingField {
                auth.collected_values.clear();
            }
            return outcome;
        }
    }
    auth.field_input.clear();
    auth.field_error = None;
    auth.collected_values.clear();
    BackOutcome::Redraw
}

pub(super) fn return_from_delete(auth: &mut RuntimeAuthState, provider_idx: usize) {
    auth.phase = AuthPhase::ProviderAction { provider_idx };
    auth.selected_provider = auth
        .existing_providers
        .get(provider_idx)
        .and_then(|p| {
            provider_actions(p.is_active, p.editable, p.deletable())
                .iter()
                .position(|a| *a == ProviderAction::Delete)
        })
        .unwrap_or(0);
}

/// Moves the flow one step back, reporting whether there was a step left to take.
pub(super) fn step_back(auth: &mut RuntimeAuthState) -> BackOutcome {
    // Every other phase is a menu the user reaches in one keystroke, so ESC there keeps the
    // cancel it already had.
    if auth.phase != AuthPhase::FillingField {
        return BackOutcome::Cancel;
    }
    if let Some(previous) = (0..auth.current_field.min(auth.current_provider().fields.len()))
        .rev()
        .find(|&index| auth.field_is_editable(index))
    {
        auth.current_field = previous;
        auth.field_error = None;
        // `collected_values` is the form and `field_input` only the editable projection of the
        // field under the cursor, so re-projecting is what both restores the earlier value and
        // discards the draft — including a secret one — typed into the field being left.
        auth.load_current_field_input();
        return BackOutcome::Redraw;
    }
    leave_form(auth)
}

/// Returns from the first field to the menu the form was entered from.
///
/// A `Cancel` outcome leaves the state untouched, so the caller's cancellation sees exactly the
/// flow the user pressed ESC on.
fn leave_form(auth: &mut RuntimeAuthState) -> BackOutcome {
    let Some(provider_name) = auth.editing_provider_name.as_deref() else {
        if auth.from_sysom_shortcut {
            auth.phase = AuthPhase::ManagingProviders;
            auth.selected_provider = management_entry_index(
                &auth.sysom,
                auth.existing_providers.len(),
                AuthManagementEntry::SysomShortcut,
            );
        } else {
            auth.phase = AuthPhase::SelectingProvider;
        }
        discard_field_draft(auth);
        return BackOutcome::Redraw;
    };
    let Some(provider_idx) = auth
        .existing_providers
        .iter()
        .position(|existing| existing.name == provider_name)
    else {
        // Without the row the edit started from there is no action menu to return to; an
        // `AuthRequired` prompt raised by a running agent carries no saved-provider list.
        return BackOutcome::Cancel;
    };
    // `selected_provider` indexes the action list in this phase, so the row has to be resolved
    // rather than reset: it decides what the next Enter does.
    let selected = auth
        .existing_providers
        .get(provider_idx)
        .map_or(0, edit_action_row);
    auth.phase = AuthPhase::ProviderAction { provider_idx };
    auth.selected_provider = selected;
    discard_field_draft(auth);
    BackOutcome::Redraw
}

/// Drops what the abandoned field held, since no later phase re-projects `field_input`.
///
/// Inside the form `load_current_field_input` overwrites the draft, but on the way out to a menu
/// nothing does — and the draft can be a secret the user typed and never submitted, which must
/// not outlive the prompt that asked for it.
fn discard_field_draft(auth: &mut RuntimeAuthState) {
    auth.field_input.clear();
    auth.field_error = None;
}

/// Row of "Edit configuration" in this provider's action menu.
///
/// `ManagingProviders` opens that menu at row 0, but row 0 is "Set as active provider" for an
/// inactive provider — returning there from an edit would turn the next Enter into a provider
/// switch. The `0` fallback is unreachable for a provider whose edit form is open, because Edit
/// is offered exactly when `editable` is set.
fn edit_action_row(existing: &ExistingProvider) -> usize {
    provider_actions(existing.is_active, existing.editable, existing.deletable())
        .iter()
        .position(|action| *action == ProviderAction::Edit)
        .unwrap_or(0)
}

#[cfg(test)]
mod tests;
