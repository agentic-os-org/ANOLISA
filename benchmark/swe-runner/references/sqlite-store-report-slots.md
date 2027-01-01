# Token report slots and SQLite store discovery

Writing a token report into an otherwise absent agent slot leaves the real
store in that profile discoverable. `read_profiles_usage()` and
`build_usage_report()` continue to report one instance with the original
request and token totals.

## Report variants covered

The discovery rules apply equally to every way a report can land in a slot:

- A report written directly at a missing `agent/openclaw-agent.sqlite` path.
- A report written below that path, creating a directory named for the store.
- A dangling output link that resolves to the missing store path when the
  report is published.
- A linked agents directory or linked auxiliary agent whose target receives
  the report.
- A normal sibling report such as `agent/report.json`, which never occupied a
  store slot and remains allowed.

A profile that contains two real SQLite stores is still rejected as ambiguous,
even when unrelated report files also occupy other slots. A profile whose only
candidate entries are reports, directories, or links is reported as having no
agent SQLite store rather than trying to open a report as a database.

## Regression coverage

`tests/unit/trace_extraction/test_token_report_store_discovery.py` covers
reports at new, nested, linked, dangling-link, symlink, and hard-linked slots,
including profiles with multiple instances and stores without aggregates.
`tests/unit/trace_extraction/test_sqlite_store_candidate_validation.py`
covers candidate classification for reports, directories, links, empty files,
truncated headers, two real stores, and direct reader errors.
