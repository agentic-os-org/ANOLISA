# Reading `openclaw.json` safely

`scripts/check_openclaw_env.py` inspects the user's `openclaw.json` for
ce-runner leftovers in check-only and `--fix` modes. The loader has to accept
the same files `scripts/configure_openclaw.py` writes and rewrite.

## BOM-prefixed configs

`_read_config_document()` reads the file as bytes and decodes it with
`utf-8-sig`, so a leading UTF-8 BOM is dropped before `json.load` sees the
text. Windows PowerShell 5 `Set-Content -Encoding UTF8` and several editors
add exactly that BOM; reading with plain `encoding="utf-8"` leaked `\ufeff`
into the parser and reported a valid config as `invalid JSON`.

`configure_openclaw.py` already opens with `utf-8-sig`, so both scripts agree
on the same file.

## Error kinds

`_describe_config_error()` maps the three load failures to one line each:

| Failure | Reported text |
| --- | --- |
| bytes are not valid UTF-8 | `config is not valid UTF-8 (<path>): ...` |
| JSON does not parse (including a BOM-only file) | `config is invalid JSON (<path>): ...` |
| open/read rejected by the OS | `config is unreadable (<path>): ...` |

A structurally valid document that is not a JSON object returns
`config root must be a JSON object (...)`. A missing file returns
`(None, None)` and a symlink that resolves nowhere returns
`config symlink is broken: <path>`.

## Rewrite notes

`_load_json_noting_rewrite_problems()` still records repeated object keys,
non-finite numbers, floats that cannot round-trip through `json.dumps`, and
integers too long for `int()`. Those notes are advisory: they let `--fix`
decide whether rewriting the file would lose user data, and do not fail a
check-only read.
