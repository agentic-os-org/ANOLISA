"""Shared ATIF user-message handling for batch conversion and triage."""

#: XML-style tag pairs injected into user turns by IDEs/CLIs; mirrors
#: `SYSTEM_TAG_PAIRS` in `agentsight-trajectory-collector/src/store.rs`.
SYSTEM_TAG_PAIRS = (
    ("<system-reminder>", "</system-reminder>"),
    ("<current_notes_content>", "</current_notes_content>"),
    ("<command-message>", "</command-message>"),
    ("<command-name>", "</command-name>"),
    ("<command-args>", "</command-args>"),
    ("<local-command-caveat>", "</local-command-caveat>"),
    ("<local-command-stdout>", "</local-command-stdout>"),
    ("<local-command-stderr>", "</local-command-stderr>"),
)


def strip_system_context(text: str) -> str:
    """Strip IDE/CLI-injected tag blocks left-to-right, mirroring `strip_system_context`."""
    out = []
    cursor = 0
    while cursor < len(text):
        best_pos = -1
        best_open = ""
        best_close = ""
        for open_tag, close_tag in SYSTEM_TAG_PAIRS:
            pos = text.find(open_tag, cursor)
            if pos != -1 and (best_pos == -1 or pos < best_pos):
                best_pos = pos
                best_open = open_tag
                best_close = close_tag
        if best_pos == -1:
            out.append(text[cursor:])
            break
        out.append(text[cursor:best_pos])
        after_open = best_pos + len(best_open)
        close_pos = text.find(best_close, after_open)
        if close_pos == -1:
            break
        cursor = close_pos + len(best_close)
    result = "".join(out)
    while "\n\n\n" in result:
        result = result.replace("\n\n\n", "\n\n")
    return result.strip()
