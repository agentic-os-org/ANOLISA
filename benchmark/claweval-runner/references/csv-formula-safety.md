# Spreadsheet-safe report CSV cells

ClawEval report commands export CSV for people who open the files in
spreadsheet applications. Task IDs, task names, trial names, run directory
names and failure text can come from custom task files, batch results, or model
traces, so a cell can begin with a character a spreadsheet treats as a formula.

## Neutralized cells

Every text cell written to CSV is passed through
`report_formatting.csv_safe_cell()`:

- `=` `+` `-` `@` at the start of the cell, including after leading spaces or
  tabs, prefix the cell with a single apostrophe (`'`).
- A leading tab or carriage return is also prefixed, because spreadsheet apps
  may ignore it and evaluate the rest of the cell.
- Cells that are plain numbers (`-0.5`, `+1e-3`, `2`) stay unchanged so scores,
  counts and deltas keep their numeric type in the spreadsheet.
- `None` is written as an empty cell, matching the previous writer behavior.

Only the CSV representation changes. `report.json`, `summary.txt`, trial report
files and terminal tables keep the original text.

## Writers covered

- `report_formatting.render_csv()` covers `analyze.py` (`summary.csv`) and
  `summarize_results.py` (`--format csv` and `--output`).
- `compare_batch_results.py` neutralizes every row before `DictWriter`.
- `compare_session_trace_tokens.py --csv` neutralizes run names, trial names
  and status text before writing.

## Regression coverage

`tests/test_csv_formula_safety.py` covers the helper, `render_csv`, and the
CSV output of all four commands, including negative numeric deltas that must
not be prefixed.
