//! Selects the Cedar input for requests the launch Sandbox can issue.

use asc_policy_cedar::selection::{SelectedStatement, Selection, ValidatedStatement};

/// Selects one statement from a policy admitted by the request-policy header check.
#[must_use]
pub fn select(statement: &ValidatedStatement<'_>) -> Selection {
    let rule = statement.rule;
    if !rule.request_eligible() {
        return statement.selection(SelectedStatement::Unrelated);
    }
    let write = rule.may_match(&["file.write"], "SecCore::File");
    let other = rule.may_match(&["file.read", "file.exec"], "SecCore::File")
        || rule.may_match(&["process.spawn"], "SecCore::Process")
        || rule.may_match(&["network.use"], "SecCore::Network");
    let selected = match (write, other) {
        // Only ordinary writes reach this header. Keep the original header and subject.
        (true, false) => statement.select_write_view(&["write"]),
        (true, true) => SelectedStatement::Undetermined,
        (false, true) => SelectedStatement::Whole,
        (false, false) => SelectedStatement::Unrelated,
    };
    statement.selection(selected)
}
