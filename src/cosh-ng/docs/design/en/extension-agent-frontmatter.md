# Extension agent frontmatter boundaries

Extension agent files (`extensions/<name>/agents/*.md`) start with YAML
frontmatter delimited by `---` lines, followed by the agent prompt.

`parse_agent_file` in `crates/cosh-core/src/extension/agent.rs` normalizes
CRLF to LF after reading the file, strips an optional leading UTF-8 BOM in
`split_frontmatter`, and then parses the LF frontmatter delimiters
`---\n` .... `\n---\n`. CRLF and BOM-prefixed agent files therefore produce
the same prompt and configuration as the LF file byte for byte (including
multi-line prompts). Empty or missing opening/closing boundaries keep the
existing `extension_agent_invalid` diagnostics for both LF and CRLF files.

Regression coverage:
`crlf_and_bom_frontmatter_parse_like_lf` in `extension/agent.rs` loads the
same agent as LF, CRLF, and BOM + CRLF and asserts the parsed registry entry
and multi-line prompt match.
