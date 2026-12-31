# FTS5 query sanitization

`src/fts5-sanitize.ts` turns a free-form search query into an FTS5 `MATCH`
expression. Every term and quoted phrase is wrapped in double quotes so SQL
operators in user or model text (`OR`, `NEAR`, `-`, `*`, `:`) are matched as
literal text rather than interpreted.

## NUL characters

SQLite reads an FTS5 `MATCH` expression as a C string, so a NUL code point ends
the expression early. Before this fix, `sanitizeFts5Query("foo\u0000bar")`
returned `"foo\u0000bar"`, SQLite saw the unterminated prefix `"foo`, raised
`unterminated string`, and `MessageStore.searchMessages()` swallowed the error
and returned `[]` — a silent search miss for a query that should match rows
containing both terms.

`sanitizeFts5Query` now replaces each NUL with a space before parsing, so the
terms on either side are stacked as separate quoted tokens (`"foo" "bar"`) and
the query matches again. No other code point has this effect; quotes, tabs and
newlines keep their existing handling.

## Empty input

Whitespace-only or quote-only input yields `""` (FTS5's empty phrase), which
matches nothing and does not error.
