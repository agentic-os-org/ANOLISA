/// Whether the content opens as a complete HTML document.
///
/// A leading byte-order mark has already been stripped by `detect()` — for
/// every domain at once, so the HTML detector does not strip a second one
/// here: only the first mark is a BOM, a second is content, and a doctype
/// behind content no longer opens the document.
pub(super) fn is_html_document(scan: &str) -> bool {
    let head = scan.trim_start().as_bytes();
    // `/` can start a self-closing element tag, but extends a doctype name.
    name_terminator(head, b"<!doctype html")
        .is_some_and(|byte| byte.is_ascii_whitespace() || byte == b'>')
        || name_terminator(head, b"<html")
            .is_some_and(|byte| byte.is_ascii_whitespace() || matches!(byte, b'/' | b'>'))
}

/// Returns the byte after a matching name. A name with no following byte is
/// deliberately insufficient to open a document, even on a truncated scan.
fn name_terminator(head: &[u8], name: &[u8]) -> Option<u8> {
    let (prefix, tail) = head.split_at_checked(name.len())?;
    if !prefix.eq_ignore_ascii_case(name) {
        return None;
    }
    tail.first().copied()
}
