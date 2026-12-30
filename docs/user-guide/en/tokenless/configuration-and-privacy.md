# Tokenless Configuration and Data Privacy

[中文版](../../zh/tokenless/configuration-and-privacy.md)

Tokenless enables compression, local statistics, and SLS metrics by default. Because local statistics and Stash may contain complete tool output or truncated original payloads, review these defaults before processing source code, credentials, or production logs.

## Configuration precedence

In the normal path, each toggle uses:

```text
Environment variable > ~/.tokenless/config.json > default
```

An empty environment variable is treated as unset. Tokenless trims surrounding whitespace from Boolean environment variables before parsing them. A blank result falls back to `config.json` or the default, as applicable. `1`, `true`, and `yes` are true regardless of case. Other non-empty values are false. Prefer explicit `true` or `false` values for readability. For retention day environment variables (`TOKENLESS_STATS_RETENTION_DAYS`, `TOKENLESS_STATS_TEXT_RETENTION_DAYS`), a positive integer sets the retention window in days, `0` disables retention (overriding `config.json`), and empty or non-integer values fall back to `config.json` or the default.

There is one implementation exception: on non-lifecycle commands (`compress-schema`, `compress-toon`, `stats status`, `before_model`, `retrieve`, and `TokenlessRuntime::new`), when all five base settings (`TOKENLESS_STATS_ENABLED`, `TOKENLESS_SLS_ENABLED`, `TOKENLESS_COMPRESSION_ENABLED`, `TOKENLESS_STATS_RETENTION_DAYS`, and `TOKENLESS_STATS_TEXT_RETENTION_DAYS`) are supplied as valid non-empty environment overrides, the config file is skipped because every setting used by the operation is already determined. For `PreTool`, `tokenless` skips `~/.tokenless/config.json` only when all five base variables, a complete five-domain `TOKENLESS_RTK_ROLLOUT`, and a valid `TOKENLESS_EXCLUDE_COMMANDS` are supplied via environment variables; for `PostTool`, it skips `~/.tokenless/config.json` once the five base variables and a valid `TOKENLESS_EXCLUDE_COMMANDS` are supplied (without requiring `TOKENLESS_RTK_ROLLOUT`). Otherwise, Tokenless reads `~/.tokenless/config.json` to fill any unset option.

## Configuration file

Configuration path:

```text
~/.tokenless/config.json
```

Complete example:

```json
{
  "stats_enabled": true,
  "sls_enabled": true,
  "compression_enabled": true,
  "stats_retention_days": 30,
  "stats_text_retention_days": 7,
  "rtk_rollout": {
    "search": "posttool_native",
    "vcs": "pretool_rtk",
    "build_test": "posttool_native",
    "lint": "pretool_rtk",
    "cloud_net": "pretool_rtk"
  },
  "exclude_commands": []
}
```

A missing or unreadable file uses the built-in defaults (`true` for toggles, `30` days for `stats_retention_days`, `7` days for `stats_text_retention_days`, default `rtk_rollout`, and `[]` for `exclude_commands`) in memory. Invalid JSON syntax or non-object files warn to `stderr` and fall back to defaults; an invalid individual field (such as a mistyped `rtk_rollout` mode, invalid retention window, or non-array `exclude_commands`) warns and resets only that field while preserving valid settings such as `stats_enabled: false`, `sls_enabled: false`, and `stats_retention_days: 0`. Validate a manually edited file with:

```bash
jq . ~/.tokenless/config.json
```

| Field | Default | Actual behavior |
|-------|---------|-----------------|
| `stats_enabled` | `true` | Writes complete before/after text and metrics to local SQLite |
| `sls_enabled` | `true` | Appends a metrics-only record when the target JSONL file exists |
| `compression_enabled` | `true` | Returns compressed output when true; false runs dry-run and returns the original |
| `stats_retention_days` | `30` | Positive days enable sampled cleanup (every 64 rows across CLI compression, `tokenless rtk`, and `TokenlessRuntime` / Python SDK) deleting expired `stats` rows, their `compression_artifacts`, and expired `retrieve_events`; set `0` or `null` to disable (unlimited) |
| `stats_text_retention_days` | `7` | Positive days enable sampled cleanup clearing stored before/after text payloads on older `stats` rows while preserving numeric metrics and summaries; set `0` or `null` to disable (unlimited) |
| `rtk_rollout` *(since `0.9.8`)* | `search` & `build_test`: `posttool_native`; `vcs`, `lint`, `cloud_net`: `pretool_rtk` | Per-domain switch (`pretool_rtk` or `posttool_native`) controlling whether eligible hosts disable PreTool RTK rewriting for a command domain so raw output reaches PostTool, or keep PreTool RTK rewriting. Setting `posttool_native` only disables the PreTool rewrite; whether PostTool compresses the resulting output depends on existing native PostTool support for that format (outputs without a matching native compressor, such as plain `git status`, pass through unchanged instead of keeping RTK's rewrite reduction). `vcs` covers `git`/`diff`/`gt`/`yadm`; `cloud_net` covers `gh`/`glab`/`docker`/`kubectl`/`oc`/`aws`/`curl`/`wget`/`psql`/`helm`/`terraform`. Hosts without PostTool replacement (`none`) still keep RTK rewriting unless excluded via `exclude_commands`; `lossless_only` hosts only apply `posttool_native` to `search`. Released binaries up through `tokenless/v0.9.7` ignore this field. |
| `exclude_commands` *(since `0.9.8`)* | `[]` | Command names or word prefixes (e.g. `"custom-cli"`, `"cargo xtask"`, `"uv run pytest"`) skipped on **both** PreTool RTK rewriting and PostTool command-output compression (passing through unchanged on both success and error outputs). Matches transparent wrappers (including `env`, `timeout`, `uv run`, `npx`/`pnpx`) and Windows `.exe`/`.cmd`/`.bat`/`.ps1` launcher extensions. Released binaries up through `tokenless/v0.9.7` ignore this field. |

`rtk_rollout` and `exclude_commands` can also be overridden via `TOKENLESS_RTK_ROLLOUT` (partial or full JSON object) and `TOKENLESS_EXCLUDE_COMMANDS` (JSON array of strings, including `[]` to clear file exclusions). Python `TokenlessConfig` inherits the same file and environment defaults (`rtk_rollout`, `exclude_commands`) and forwards explicit arguments to `pre_tool` and in-process `post_tool`; direct Rust `RuntimeConfig` and native `TokenlessRuntime` constructors remain explicit and accept `exclude_commands` for in-process `post_tool` (`rtk_rollout` only applies where `PreTool` runs).

When Tokenless writes the configuration, it restricts the mode to `0600`. Confirm the mode after creating it manually:

```bash
chmod 600 ~/.tokenless/config.json
```

The `stats` subcommands change only `stats_enabled`. Other keys are kept as JSON values rather than verbatim text, so numbers are re-serialized and a duplicated key keeps its last value:

```bash
tokenless stats status
tokenless stats enable
tokenless stats disable
```

An environment override still wins after these commands. For example, `TOKENLESS_STATS_ENABLED=0 tokenless stats enable` saves `true` to the file, but recording remains disabled for processes that keep the environment override.

These commands publish a complete configuration only after writing and syncing
it successfully. A write or replacement failure reports an error and leaves the
previous file unchanged, so existing compression, SLS, retention and command
exclusions remain available for a retry. Saving does not recover an already
corrupted file or guarantee persistence across a power loss.

Saving requires write access to the existing file and its parent directory.
Final symbolic links are retained and their targets are updated. Unix saves
create private `0600` files and reject targets with multiple hard links. Atomic
replacement changes the file identity; custom ownership, ACLs and extended
attributes are not copied. On Windows, use ordinary configuration files rather
than depending on custom file ACLs or hard-link relationships. Concurrent saves
still publish whole snapshots; they do not merge independent edits.

If `config.json` is not a valid JSON object, `stats enable` / `stats disable` leave it unchanged and exit with status 1 (`Failed to save config: ... is not a valid JSON object`). Fix the file first; until then the defaults apply, and `TOKENLESS_STATS_ENABLED=0` turns recording off for a session.

## Optional Git Diff compression

Git Diff compression is enabled by default. Set `TOKENLESS_DIFF_COMPRESSION_ENABLED=0`
in the environment inherited by Tokenless or its host agent to disable it. Unset or empty
values retain the enabled default; `1`, `true`, and `yes` enable it case-insensitively,
and other non-empty values disable it. This option is independent of the general compression switch
and is not a `config.json` field. With diff compression enabled,
`TOKENLESS_COMPRESSION_ENABLED=0` measures candidates but returns the original.

Rust callers use `RuntimeConfig.diff_compression_enabled`; Python callers use
`TokenlessConfig(diff_compression_enabled=False)` or the native `TokenlessRuntime`
keyword of the same name to disable it. Both default to true. `TokenlessConfig` inherits
the environment default, including in QwenPaw and AgentScope; explicit arguments take
precedence. The direct native Runtime uses its explicit constructor configuration.

The compressor handles complete Git diffs (including `git show`, `git log -p`, and
standard inline `git format-patch` output with optional `To:`/`Cc:` headers and
`--base` trailers) and bare unified `diff -u` / `diff -ru` output received as command
output (including non-zero exit results such as `diff -u` exit code `1` when eligible
for error-path compression) or shell file reads. It also accepts blank context lines
produced under `diff.suppressBlankEmpty=true`. MIME-attached (`--attach`) or custom
non-version `--signature` `format-patch` outputs pass through unchanged. It requires a
text replacement slot. Stage 1 strips only producer-scoped, unambiguous outer presentation ANSI SGR
framing sequences losslessly (`terminal_cleanup`, `lossless`) while preserving all
literal escape sequences inside file content, with zero Stash writes and a 1-token
minimum savings threshold, so unambiguous colored diffs (such as bare unified
`diff -u --color=always`, delete-only colored Git diffs, or Git diffs emitted under
`--ws-error-highlight=none`) still shrink even when recovery or Stash is unavailable.
Colored Git diffs that retain any residual SGR sequence after outer framing
cleanup (such as `+` sign-split, custom `color.diff.*`, trailing-whitespace
highlights, or literal escapes inside a colored Git diff) pass through intact in
Stage 1 instead of emitting half-stripped patches.
Stage 2 runs when an available Stash and a supported recovery method are present: it
cleans framing, colored `commit`/`tag` `--stat` bars, and uniform Git `+` sign-split
framing (passing colored Git diffs through unchanged if unexplained residual SGR
sequences remain on any non-folded section or on a folded section's header, such as custom
`color.diff.*`, `--ws-error-highlight=all`, or trailing-whitespace/CRLF highlights), crops
distant context in non-folded code files while retaining all additions, deletions, commit
preambles, metadata, combined merge sections (`diff --cc` / `diff --combined`, including
`--combined-all-paths`), submodules, and up to two available context lines around changes,
and independently folds high-volume, low-signal `diff --git` sections behind per-file Stash
keys (each storing that section's exact raw received bytes):
- Tier-1 lockfiles (`Cargo.lock`, `package-lock.json`, `pnpm-lock.yaml`, `yarn.lock`,
  `poetry.lock`, `uv.lock`, `Gemfile.lock`, `composer.lock`, `Pipfile.lock`, `flake.lock`,
  `go.sum`, `Podfile.lock`, `pubspec.lock`, `mix.lock`, `bun.lock`, `bun.lockb`),
  protobuf/schema codegen (`*.pb.go`, `*_pb2.py`, `*.generated.*`), and minified bundles or
  sourcemaps (`*.min.js`, `*.min.css`, `*.min.js.map`, `*.min.css.map`) with at least 30
  body lines (covers modified, `new file mode`, and `deleted file mode`; explicitly excludes
  `.snap`, `.svg`, and unmatched `vendor/` paths).
- Validated `GIT binary patch` base85 streams (`literal`/`delta` blocks with valid base85
  encoding and closing blank lines; folded to declared byte sizes in Stage 2 and preserved
  verbatim in Stage 1 without poisoning surrounding files; malformed or truncated streams
  still fail open).
- Generated-comment header files (`new file mode` or first hunk starting at `+1,` whose
  leading 12 comment lines contain explicit markers such as `Code generated`,
  `automatically generated`, `auto-generated`, `Generated by` + `do not edit`, or
  `@generated`) with at least 80 body lines.
- Large whole-file deletions (`deleted file mode` with more than 150 deleted lines; `-`
  lines inside modified files are never folded).

Text diffs from `git diff --no-prefix` or Git's `diff.noprefix=true` setting use the same
context cropping and per-file folding when the headers identify the file.

Each folded section must individually shrink bytes and characters and save at least 32
estimated tokens after accounting for its replacement stub and recovery instruction. When
Stage 2 also crops or Stage-2-cleans non-folded sections, the top shared Stash stores only
those non-folded slices; if a diff only folds sections without modifying non-folded
sections in Stage 2, no top shared Stash entry is written. Within each cropped hunk, it may
retain extra context when splitting would add more header overhead. Stage 2 output is
adopted only when bytes and characters decrease and the heuristic token estimate saves at
least 16 tokens, including the notice and recovery instruction (and at least 16 tokens
beyond Stage 1 cleanup when Stage 1 ran). This estimate uses no runtime tokenizer and does
not guarantee a reduction for every model tokenizer.

Stage 1 emits `terminal_cleanup` with `lossless` recoverability and never folds files;
Stage 2 emits `terminal_cleanup` (when ANSI sequences were stripped) and `diff_reduction`
(when unmodified context was omitted or eligible files were folded) with `retrievable`
recoverability. Follow the emitted shell or tool instruction to retrieve the received
original while it is in Stash; recovery requires an additional tool call. On error-status
runs, if the fact-invariant guard rejects a Stage 2 candidate, all Stage 2 Stash writes
are rolled back and the pipeline falls back to the Stage 1 lossless candidate when
available. File-content results and RTK-owned output bypass this compressor. Core releases
RTK ownership only after complete receipts confirm unchanged bytes; fallback still requires
the host's declared recovery capability for Stage 2 context cropping and file folding.
Common Hooks, Hermes and OpenClaw declare no recovery for RTK results, so their fallback
cannot use Stage 2 Diff reduction. Enabling this option does not change RTK command
rewriting. Unsupported or incomplete diffs (including header, mid-hunk, or binary base85
truncation) pass through unchanged (even if ANSI sequences are present). When only the
final hunk content line lacks a trailing newline — for example when a host trims trailing
newlines from `Bash` stdout — Stage 1 stays strict and passes through, while retrievable
Stage 2 (with the untouched original slices in Stash) still compresses the diff, keeps the
trailing suffix from the final change through EOF contiguously (or folds the final eligible
file with its exact received bytes stashed), and omits the `[End diff]` footer; colored EOF
lines must still close with an SGR reset, carry non-empty content on changed lines, and
pass the Stage 2 residual-SGR check on non-folded sections. Special file sections such as
renames, combined merge diffs, submodules, and binary summaries retain their received
bytes; valid `GIT binary patch` sections are preserved verbatim in Stage 1 and folded in
Stage 2 when profitable. Tokenless does not open host-persisted output files to complete
truncated diffs or change the host's truncation limit.

Local compression and original recovery have been verified on finite samples.
Stable whole-Agent token savings have not been established, so this feature remains
opt-in.

## HTML page rendering

HTML page rendering is enabled by default. Set `TOKENLESS_HTML_EXTRACTION_ENABLED=0`
in the environment inherited by Tokenless or its host agent to disable it. When unset
or empty it stays enabled; `1`, `true`, and `yes` also enable it (case-insensitively),
and any other value disables it. This option is independent of the general compression
switch and is not a `config.json` field. With rendering enabled,
`TOKENLESS_COMPRESSION_ENABLED=0` measures candidates but returns the original.

The SDKs and native bindings do not read this environment variable. To turn rendering
off there, Rust callers set `RuntimeConfig.html_extraction_enabled` to `false`, and
Python callers pass `TokenlessConfig(html_extraction_enabled=False)` or the native
`TokenlessRuntime` keyword of the same name.

The compressor handles complete HTML documents (starting with `<!doctype html` or
`<html>`) received as successful command output or API responses, for example a page
fetched with `curl` or returned by an MCP tool. It requires a text replacement slot,
an available Stash, and a supported recovery method. Text after the closing `</html>`
tag, such as a status code or the output of a following command, is kept after the
view. The page is rendered as a Markdown subset: headings, paragraphs, lists, tables,
fenced code with its language, links with targets, image alt text, quotes, and
admonitions. MathML formulas render as their TeX annotation or `alttext` between `$`
signs; cells spanning rows or columns leave empty cells in the slots they cover, rows
are not padded to the widest row, and a table's first header and footer groups are
placed where a browser draws them, at the top and bottom; ordered lists keep the
numbers a browser shows, following `start`, `reversed` and an item's `value`;
paragraph lines that start like a Markdown heading, list item, quote, rule or code
fence are escaped. The content root is `<main>`, an element with `role=main`, or the
only outermost `<article>` (articles nested inside it, such as comments, do not
count); otherwise the whole body.
Scripts, styles, `noscript`, templates, SVG, iframes, comments, `nav`, `aside`,
page-level `header`/`footer`, elements with navigation, banner, contentinfo, or
complementary roles, form controls (`button`, `input`, `select`, `textarea`,
`datalist`, `progress`, `meter`), media embeds (`audio`, `video`, `canvas`, `object`,
`embed`, `map`), and `dialog` are removed; `menu` renders as a list, and `label`,
`legend`, and `fieldset` stay because content tabs keep their titles there. The first line of the view names
the root, the number of nodes omitted outside it, and every removal count by
category. Pages whose
rendered body is shorter than 64 characters, such as application shells, pass through,
and so do pages whose markup nests deeper than 512 elements: HTML parsing time grows
quadratically with nesting depth, so such pages are not parsed at all.
It only adopts output when both characters decrease and the heuristic token estimate
saves at least 16 tokens, including the notice and recovery instruction.

Inline code whose text starts or ends with a backtick gets one padding space at each
end inside its delimiters; CommonMark removes those spaces when rendering. Adjacent
code spans are separated by an empty HTML comment (`<!-- -->`) to prevent their
delimiters from merging without adding a visible space. Raw-text consumers see the
padding and comment markup; renderers with raw HTML disabled display the comment
literally, although the code spans remain separate. Consumers can ignore this
generated separator as markup. Literal backslashes immediately before a generated
opening code-span delimiter are doubled, including when the run starts outside a link
and continues inside its fallback text. CommonMark then preserves both the
backslashes and the code span. These rules also apply to HTML rendered as
Markdown inside JSON string values. Literal backticks in ordinary text remain
unescaped and can disrupt Markdown parsing next to a code span. If they form
an unintended code span, its contents can include the literal separator even
when raw HTML is enabled.

The emitted operation is `html_extraction` and recoverability is `retrievable`, not
`lossless`: markup and the removed elements are not in the visible output. Follow the
emitted shell or tool instruction to retrieve the received original while it is in
Stash. Content that a page loads through scripts is not visible in the view. Content
origin is classified by the adapters: file read tool results pass through, and shell
tool results carry the command line, from which Core reports commands that only print
local files (`cat`, `head`, `tail`, `nl`, `less`, `more`, `bat`, and `sed -n` with a
print-only script, optionally after `cd … &&`) as `file_read`. JSON, CSV, build logs
and diffs in such output still compress, but a printed HTML page is source the agent
may edit and stays verbatim. A read combined with a pipe, redirection or another
command, and a page returned by an MCP file tool, is still rendered like a fetched page
and must be retrieved to see its source.

Local rendering and original recovery have been verified on finite samples.

### HTML inside JSON values

The same switch also covers HTML carried inside JSON results, such as an API record
whose `content` or `body` field holds rich text or an UI card. Field names play no part:
a string value is considered when it is at least 256 characters long, starts with a
supported HTML5 or SVG tag, a comment, or `<!doctype html`, and ends with `>`.
The doctype name must end at `>` or ASCII whitespace, including form feed.
For example, `<!doctype html5>` leaves the field untouched by HTML extraction.
Results from printed local files (`file_read`) keep their HTML verbatim, as above. A text
replacement slot is not required, because the result stays JSON. An available Stash and
a supported recovery method are required.

Only the value changes. Field names, other values, JSON types, exact number literals,
and the position of the value in its record are kept. The new value starts with a line
such as `[HTML rendered as Markdown; removed 1 style. If needed, run in shell: tokenless
retrieve <hash>]`, followed by the hybrid Markdown view. The instruction retrieves that
one value exactly as received. Serialized JSON inside a string is never turned into an
object or array; when eligible, its inner string slots are routed in place while keeping
the outer string representation intact (see below).

Unlike a page, a value is rendered whole and nothing visible is removed. Only cosmetic
style sheets and comments are removed and counted in the first line, and cosmetic inline
styling (including non-reordering flex/grid layout, spacing, shadows, outlines, and
presentational attributes) is dropped. Line breaks from `br` and block elements are
kept, also inside code. Plain button labels and adjacent flex or `inline-block` items
stay separated as distinct words, images without alt text and links without text keep
their targets, a link or image tooltip (`title`) becomes its Markdown title, and `id`
or `name` anchors referenced within the fragment (such as `#section` links or `for`,
`headers`, and `aria-*` references) are retained while unused anchors drop.

Elements or attributes whose meaning Markdown cannot express stay in place as compact
HTML around compressed rich-text subtrees instead of forcing the whole field back to raw
HTML:

- Inline `<svg>` icons and graphics (including namespaced attributes such as
  `xlink:href`, with cosmetic outer `style`/`class` stripped) and valid JSON data blocks
  in `<script type="application/json">` or `<script type="application/ld+json">` without
  `src`.
- Semantic containers (`nav`, `header`, `footer`, `aside`, `hgroup`, `search`, or
  containers carrying `data-*`, `aria-*`, non-presentational `role`, `cite`, or a
  referenced `id`), which keep their HTML open and close tags while compressing eligible
  rich text inside them.
- Non-GFM tables (multiple header rows, mid-table header rows, nested tables, or
  multi-line cells) and lists whose numbering or item state Markdown would alter
  (`reversed`, `type`, `li[value]`, non-plain `start`, empty numbered items, or
  `data-*`/`aria-*` task items), which keep coherent HTML table or list tags and
  compress rich text inside cells or items when present.
- Form controls and state (`input`, `select`, `textarea`, `form`, `label`, and `button`
  elements carrying `name`, `value`, `disabled`, or `data-*`/`aria-*`), media (`audio`,
  `video`, `picture`, `canvas`), local phrasing tags (`del`, `ins`, `s`, `sub`, `sup`,
  `q`, `time`, `data`, `abbr` with `title`, `bdi`, `bdo`, `ruby`), non-empty
  `aria-hidden` icon ligatures, inline `line-through`, `sub`/`super` or bounded
  `vertical-align`, preserved `white-space`, and `javascript:`, `data:`, or
  unbalanced-bracket links and images.

Zero `text-indent` values such as `0`, `0px`, and `0%` are cosmetic and removed.
An otherwise unclassified inline declaration keeps its element, original `style`
attribute, and complete subtree as HTML; independent sibling subtrees can still
convert to Markdown. Known visibility and cross-element effects (including
non-zero indentation, logical sizes, positioning, grid placement, counters, and
animation) still reject the whole value. Unknown declarations in a `<style>` sheet also reject the
value because selectors are not matched to individual elements.

A value still passes through unchanged as a whole when global safety cannot be verified,
when the view could reveal hidden text or obscure legible text, or when no subtree
converts to Markdown:

- Executable or external `<script>` elements, inline event handlers (`on*`),
  `javascript:` or `data:` form actions, `<template>`, frames and embedded objects
  (`iframe`, `frame`, `object`, `embed`, `portal`, `fencedframe`), MathML, custom
  elements or XML tags outside HTML/SVG, `<base>`, and `<link>`.
- Metadata the view would drop: a `meta` other than a character set, content type,
  compatibility mode, viewport, or mail formatting hint (so a description or refresh
  passes through), and a `title` outside the head or after the first.
- Content a browser shows only after the reader acts: the body of a closed `details`, or
  a `details` without a `summary` or grouped by `name`.
- `<style>` rules that go beyond cosmetic colors, fonts, alignment, borders, sizes, or
  spacing (selectors are not matched, so a sheet rule cannot be localized to one
  element), the `hidden` attribute, hidden or generated content, non-zero flex/grid
  `order`, `flex-basis: 0` clipping, symbol fonts such as Wingdings, negative or very
  wide letter or word spacing, and CSS escapes, vendor prefixes, custom properties, or
  functions such as `var()` that the check cannot read.
- Text that its styling makes hard or impossible to see. Colors, sizes, and line
  heights are followed through the value's inline styles, presentational attributes
  such as `bgcolor` or a `font` element's `color`, its `<style>` sheets and column
  backgrounds, and a browser's defaults for links, marks, buttons, and form fields
  (skipping non-rendered `<script>`, `<style>`, and SVG metadata/definition nodes). Any
  text with a contrast ratio below 1.5 against a color it may sit on (white on white, or
  text the color of the page) passes the value through, as does text over a background
  image or gradient, smaller than 6 pixels, or with lines closer than half its font
  size. So do a fixed width or height that text could overflow onto other content, and
  an inline element's vertical padding or border taller than 8 pixels, or a text
  decoration with a set thickness, either of which can paint over neighboring lines. The
  page behind the value is taken to be a browser's default: white, with black 16-pixel
  text. Stylesheets outside the value, such as those of the application that displays
  it, its dark mode, or fonts it loads, are unknown and not considered. Margins or
  padding may move text right or down, where a page scrolls to it; whether the
  displaying application clips it there is also unknown.
- Any visible text, retained HTML tag, or link/image target that would not appear in the
  view in browser source order, or text a browser shows apart that the view would run
  together.

Each rewritten value must save at least 16 estimated tokens in its JSON-escaped form,
including its first line, and the rewritten document must be smaller than the compact
JSON or TOON result without rewrites. That comparison happens before the 15% lossless
threshold ends the search, so compact formatting no longer hides the markup inside
fields. When the result is also reduced (records omitted or strings bounded), a value
whose view exceeds the string limit is truncated instead. Work is bounded per result:
values up to 256 KiB, nested at most 32 levels deep, at most 128 parsed values and
2 MiB of parsed HTML. The legibility check compares each pair of text and background
colors once, and a value that needs more than 65,536 distinct comparisons passes
through. A value repeated in several records is rendered and stashed once.

The response reports `html_extraction` with content type `json` and recoverability
`retrievable`. Statistics therefore tell embedded fragments (`json`) from rendered
pages (`html`). These rules have been verified with synthetic fragments and documents;
they are guards, not proof that every fragment keeps its meaning for a model.

### Build logs, tables, and serialized JSON inside JSON values

Embedded non-HTML string routing is enabled by default when Stash-backed recovery is
available (including on `file_read` outputs, where only HTML stays verbatim; `file_content`
still passes through at pipeline entry). Set `TOKENLESS_EMBEDDED_CONTENT_ENABLED=0` (or
pass `TokenlessConfig(embedded_content_enabled=False)` /
`RuntimeConfig.embedded_content_enabled = false`) to disable it independently of
`TOKENLESS_HTML_EXTRACTION_ENABLED`. Consulting only the value itself (256 characters up
to 256 KiB) and never the field name, the router handles three non-HTML shapes:

- **Build and test logs**: multi-line values recognized by the build-log detector reuse
  terminal cleanup, Stage 1 layout compaction, and inline routine-progress collapse while
  retaining diagnostics, stack traces, warnings, and summaries (`DiagnosticFailure` mode
  on `exit_code`-opted error responses so `FactInvariantGuard` anchors stay intact). The
  slot begins with `[Build log reduced; <recovery_instruction>]` and writes the complete
  original string to Stash once when the rewritten view saves at least 16 estimated
  tokens and fits within the active outer string bound (values whose reduced form or
  enclosing container still exceeds `truncate_strings_at` fall back to normal bounded
  truncation without orphan Stash writes).
- **CSV and TSV tables** (non-error responses only): multi-line rectangular tables
  compact redundant quoting and CRLF endings behind
  `[Tabular data compacted; <recovery_instruction>]`, pruning tables whose unquoted size
  or rendered view exceeds the active string limit before touching Stash and writing one
  Stash entry only when the JSON-escaped view still saves at least 16 estimated tokens.
- **Serialized JSON containers (`{...}` or `[...]`)**: valid JSON objects and arrays
  encoded inside strings stay JSON strings and are never expanded into objects or arrays.
  When the outer non-slot skeleton fits within the active string bound, the scanner
  locates inner string value literals that use canonical RFC 8259 escaping and routes
  them recursively (counting nested container depth toward the 32-level limit), leaving
  surrounding whitespace, key order, exact numeric literals, and non-canonical escapes
  such as `\u003c` untouched so restoring leaf Stash entries reconstructs the outer
  string byte for byte.

All embedded domains share the same per-document budget (depth 32, 128 rendered values,
2 MiB) and reuse the existing `build_log_reduction`, `tabular_compaction`, and
`html_extraction` operation labels with content type `json`.

## Browser snapshot re-encoding

Browser snapshot re-encoding is enabled by default. Set
`TOKENLESS_BROWSER_SNAPSHOT_ENABLED=0` in the environment inherited by Tokenless or its
host agent to disable it. When unset or empty it stays enabled; `1`, `true`, and `yes`
also enable it (case-insensitively), and any other value disables it. This option is
independent of the general compression switch and is not a `config.json` field.

The lifecycle `TokenlessConfig` inherits this environment default; an explicit
`TokenlessConfig(browser_snapshot_enabled=False)` argument overrides it. The direct
`TokenlessRuntime` API keeps its explicit constructor configuration: Rust callers set
`RuntimeConfig.browser_snapshot_enabled` to `false`, and Python callers pass the native
keyword of the same name.

The compressor handles accessibility snapshots from Playwright MCP (a `### Page`
wrapper around a fenced YAML aria tree) received as successful command output or API
responses, for example snapshots returned by MCP browser tools. It requires a text
replacement slot, an available Stash, and a supported recovery method. File reads of
saved snapshot files pass through unchanged. chrome-devtools-mcp uid snapshots (a
`## Latest page snapshot` listing) are recognized but passed through unchanged: upstream
wraps names and attribute values in raw quotes without escaping embedded quotes or
newlines, so record boundaries are byte-ambiguous and cannot be decomposed losslessly.

The view is a TSV record table retaining every ref, name, and URL; wrappers and
trailers stay verbatim, redundant `cursor=pointer` annotations are removed only on
interactive roles, and repeated URL prefixes are shared behind a legend only when that
reduces both characters and estimated tokens. Unparseable input passes through whole,
and candidates saving fewer than 16 estimated tokens are rejected. The complete
original stays retrievable through Stash, so the pipeline is lossless. With the switch
disabled, snapshot content is labeled `plain_text` and passes through, so responses
carry no new protocol values.

## VCS status compression

Lossless `git status` compression is enabled by default. Set
`TOKENLESS_VCS_STATUS_ENABLED=0` in the environment inherited by Tokenless or its
host agent to disable it. When unset or empty it stays enabled; `1`, `true`, and `yes`
also enable it (case-insensitively), and any other value disables it. This option is
independent of the general compression switch and is not a `config.json` field.

The lifecycle `TokenlessConfig` inherits this environment default; an explicit
`TokenlessConfig(vcs_status_enabled=False)` argument overrides it. The direct
`TokenlessRuntime` API keeps its explicit constructor configuration: Rust callers set
`RuntimeConfig.vcs_status_enabled` to `false`, and Python callers pass the native
keyword of the same name.

The compressor handles standard English `git status` listings received as successful
command output when the host can replace output with text. Because Stage 1 compaction
is purely lossless and writes no Stash entries, it also runs without recovery (such as
on `lossless_only` hosts). File reads, API responses, error outputs, `--short` /
`--porcelain`, non-English locales, `git status -v`, and outputs with unrecognized
trailing lines pass through unchanged.

Stage 1 strips ANSI SGR framing, Git CLI usage advice lines, and redundant trailing
reminders while preserving branch, detached-HEAD, upstream tracking, rebase/merge/
cherry-pick/revert/bisect, submodule annotations, stash counts, and full English
`Unmerged paths` conflict descriptions verbatim. Section entries in `Staged:` and
`Unstaged:` use single-letter status codes (`M`, `A`, `D`, `R`, `C`, `T`), and three
or more plain paths sharing a directory and status code are grouped with shell brace
syntax (`dir/{a,b,c}`) only when that strictly reduces bytes (quoted, renamed,
submodule, conflict, and special-character paths stay ungrouped). With the switch
disabled, status output is labeled `plain_text` and passes through, so responses carry
no new protocol values.

## VCS log compression

Two-stage `git log` / `git show --stat` compression is enabled by default. Set
`TOKENLESS_VCS_LOG_ENABLED=0` in the environment inherited by Tokenless or its host
agent to disable it. When unset or empty it stays enabled; `1`, `true`, and `yes` also
enable it (case-insensitively), and any other value disables it. This option is
independent of the general compression switch and is not a `config.json` field.

The lifecycle `TokenlessConfig` inherits this environment default; an explicit
`TokenlessConfig(vcs_log_enabled=False)` argument overrides it. The direct
`TokenlessRuntime` API keeps its explicit constructor configuration: Rust callers set
`RuntimeConfig.vcs_log_enabled` to `false`, and Python callers pass the native keyword
of the same name.

The compressor handles standard `git log` (`medium`, `full`, `fuller`, `short`, with
optional `--stat` / `--summary`, `--shortstat`, `--numstat`, or `--name-status`)
received as successful command output when the host can replace output with text. File
reads, API responses, error outputs, search-protected outputs, `--graph`, `--name-only`,
`--raw`, `gpg:` signatures, `Notes:`, annotated `tag` outputs, `git log -p` patches
(handled by Diff), and compound command tails pass through unchanged.

Small and medium logs (`<= 10` commits, or `< 1,500` estimated tokens after lossless
cleanup), as well as any log on hosts without Stash or recovery (`lossless_only`), stay
in strictly lossless Stage 1 with zero Stash writes: full 40/64-character SHAs,
decorations, `Merge:` parents, full author/email and date strings, complete commit
messages and trailers, and full `--stat` bars are preserved verbatim while ANSI SGR
framing, redundant header labels, 4-space body indentation, and `--stat` padding are
stripped. Larger logs (`> 10` commits and `>= 1,500` Stage 1 estimated tokens) with
Stash and recovery available enter Stage 2 only when previewing saves at least 500
extra estimated tokens over Stage 1: prose bodies, boilerplate trailers
(`Signed-off-by` / `Assisted-by` / `Co-Authored-By`), timestamp seconds, and (for
`medium` / `short` logs) author emails are folded behind a single-key Stash of the
byte-exact original log, while all commits, full 40/64-character SHAs, decorations,
`Merge:` parents, full author/committer identities (`Name <email>`) and `CommitDate`
for `full` / `fuller` logs, timestamps with minute precision and preserved UTC offsets
(`YYYY-MM-DD HH:MM±HHMM` / `Z`, or `YYYY-MM-DD` for date-only inputs), complete
subjects, unfolded key trailers (`Fixes` / `Closes` / `Resolves` / `Refs` /
`Supplements` / `Revert` / `cherry picked from` / review trailers / `BREAKING CHANGE`),
and all filenames in `--stat` / `--numstat` / `--name-status` sections are preserved.
The top preservation banner explicitly lists the folded and preserved fields. With the
switch disabled, log output is labeled `plain_text` and passes through, so responses
carry no new protocol values.

## Optional mixed-content region compression

Mixed-content region compression is disabled by default. Set
`TOKENLESS_MIXED_CONTENT_ENABLED=1` in the environment inherited by Tokenless or its
host agent to enable it; unset the variable or set it to `0` to disable it. `1`,
`true`, and `yes` enable it (case-insensitively). This option is independent of the
general compression switch and is not a `config.json` field. With it enabled,
`TOKENLESS_COMPRESSION_ENABLED=0` measures candidates but returns the original.

Mixed compression skips recognized diffs, build logs and search results even when
their own route is disabled or does not handle the input source. For example, with
`TOKENLESS_DIFF_COMPRESSION_ENABLED=0`, it leaves JSON arrays in patch context
lines intact so the patch can still be applied.

Python `TokenlessConfig` reads this environment variable by default; an explicit
`mixed_content_enabled` argument takes precedence. Rust and direct native binding
callers set `RuntimeConfig.mixed_content_enabled` to `true` or pass the native
`TokenlessRuntime(mixed_content_enabled=True)` keyword.

The route handles tool outputs that are neither a whole structured document nor
handled by another domain. It recognizes explicitly bounded typed regions — fenced
code blocks labeled `json`, `csv`, or `tsv` (indented at most three spaces, closed by
a fence of the same marker at least as long), and bare JSON documents that start with
`{` or `[` within the first three columns and balance their brackets — and compresses
each region with the same compressor and policy as the standalone route. Prose,
logs, and separators around regions stay byte-for-byte; a region the compressor
rejects stays verbatim; a fenced JSON region that selects TOON has its fence label
rewritten to `toon` (only the info word is replaced; the remaining attributes keep
their text and order); an unclosed fence or an unbalanced document protects its
remainder.

Include the opening tag when reading a range of lines from a web page.
Mixed compression leaves the contents of `script`, `style`, `textarea`,
`title`, `xmp`, `noscript`, `iframe`, `noembed` and `noframes` intact.
It also skips HTML comments and CDATA sections.
JSON in a script or a quoted attribute such as `data-products`
keeps its original bytes, even when the value spans several lines or
follows a template binding such as `@click` or `[hidden]`. This includes
custom elements with names such as `x-café`. A literal
`<script>` in a comment or quoted attribute leaves separate data on later
lines eligible for compression.
The scan resumes on the line after the closing delimiter. An unmatched
opener or a `<plaintext>` tag protects the rest of the excerpt.

Regions are recognized only inside the same 64 KiB / 200-line detection
window the other domains use; a region opening past it is preserved verbatim. Regions
run only when the output is neither from Grep nor a recognized shell `grep`/`rg`
command and the host can replace output with text. Search output stays excluded even
when search path sharing is disabled.

Mixed compression skips output classified as `source_code`. A Python list
can look like a JSON region, but converting it to TOON would break the script.
Within the first 64 KiB and 200 lines, the source detector looks for a leading
`#!`, five declaration markers outside fenced examples, or three simple Python
imports on the first three nonblank lines with at least one `from … import …`.
Each import must start at column one and name a single module or member.
An `as` alias and a trailing `#` comment are allowed.
A Markdown report can quote code in a fence and still compress a separate data
region. Scripts without these signals can still be classified as plain text.

The whole candidate still passes the pipeline's
character and token arbitration. A candidate with no changed region, no tentative
Stash write, and no Stash error passes through; an unchanged candidate carrying
tentative writes reports `no_savings` and rolls them back. Any region's Stash write
failure rolls back all tentative writes from the request, including successful writes
from other regions, before the runtime reports the storage error.

Local region compression and reconstruction have been verified on finite samples.

## Environment variables

### Common user variables

| Variable | Purpose | Constraint |
|----------|---------|------------|
| `TOKENLESS_STATS_ENABLED` | Override local statistics | Does not affect SLS or Stash |
| `TOKENLESS_SLS_ENABLED` | Override SLS metrics | Does not affect local statistics |
| `TOKENLESS_COMPRESSION_ENABLED` | Override active compression | False is dry-run, not a full stop |
| `TOKENLESS_STATS_RETENTION_DAYS` | Override row retention window in days for `stats.db` | Positive integer sets days; `0` disables (`config.json` overridden); invalid/empty falls back |
| `TOKENLESS_STATS_TEXT_RETENTION_DAYS` | Override text-payload retention window in days for `stats.db` | Positive integer sets days; `0` disables (`config.json` overridden); invalid/empty falls back |
| `TOKENLESS_RTK_ROLLOUT` | Override per-domain `rtk_rollout` routing (`pretool_rtk` / `posttool_native`) *(since `0.9.8`)* | JSON object patching one or more of `search`, `vcs`, `build_test`, `lint`, `cloud_net`; invalid entries warn to `stderr` and are ignored |
| `TOKENLESS_EXCLUDE_COMMANDS` | Override dual-end `exclude_commands` list *(since `0.9.8`)* | JSON array of command names or word prefixes (`[]` clears file entries); invalid JSON warns to `stderr` and is ignored |
| `TOKENLESS_DATA_DIR` | Directory containing `stats.db`, `stash.db` and `rtk-outcomes.db` | Any accessible absolute directory except filesystem root; no parent traversal |
| `TOKENLESS_STATS_DB` | Override the statistics database | Must be under the real user home or selected data directory |
| `TOKENLESS_STASH_DB` | Override the Stash database | Must be under the real user home or selected data directory |
| `TOKENLESS_SLS_PATH` | Override the SLS JSONL path | Must be under `/var/log/` or `/tmp/` |
| `TOKENLESS_DIFF_COMPRESSION_ENABLED` | Enable Git Diff compression (Stage 1 lossless ANSI cleanup and Stage 2 context cropping / per-file folding) | On by default; `0` disables; explicit SDK options take precedence |
| `TOKENLESS_VCS_STATUS_ENABLED` | Switch lossless English `git status` compression | On by default; `1`, `true`, or `yes` enables, any other non-empty value disables; does not override SDK options |
| `TOKENLESS_VCS_LOG_ENABLED` | Switch two-stage `git log` / `git show --stat` compression | On by default; `1`, `true`, or `yes` enables, any other non-empty value disables; does not override SDK options |
| `TOKENLESS_HTML_EXTRACTION_ENABLED` | Switch HTML page rendering, including HTML inside JSON values | On by default; `1`, `true`, or `yes` enables, any other non-empty value disables; does not override SDK options |
| `TOKENLESS_EMBEDDED_CONTENT_ENABLED` | Switch build-log, CSV/TSV, and serialized-JSON routing inside JSON string values | On by default; `1`, `true`, or `yes` enables, any other non-empty value disables; does not override SDK options |
| `TOKENLESS_BROWSER_SNAPSHOT_ENABLED` | Switch browser-snapshot re-encoding (Playwright MCP snapshots; chrome-devtools-mcp snapshots are recognized and passed through) | On by default; `1`, `true`, or `yes` enables, any other non-empty value disables; does not override SDK options |
| `TOKENLESS_MIXED_CONTENT_ENABLED` | Enable mixed-content region compression | Off by default; `1`, `true`, or `yes` enables; does not override SDK options |

### Adapter and diagnostic variables

| Variable | Purpose |
|----------|---------|
| `TOKENLESS_AGENT_ID` | Agent identifier injected by an adapter |
| `TOKENLESS_SESSION_ID` | Session identifier injected by an adapter |
| `TOKENLESS_TOOL_USE_ID` | Tool-call identifier injected by an adapter |
| `TOKENLESS_TRACEPARENT` | W3C trace context override stamped onto SLS records |
| `TRACEPARENT` | Standard W3C trace context variable, injected by the launching host or adapter |
| `TOKENLESS_TOOL_READY_SPEC` | Override the Tool Ready dependency specification |
| `TOKENLESS_ENV_FIX_SCRIPT` | Override the environment repair script |
| `TOKENLESS_PACKAGE_MANAGER` | Override package-manager detection, mainly for tests |

Tool Ready is hard-disabled in this build. Its specification and repair-script overrides are retained for the dormant legacy implementation but have no runtime effect. They are subject to trusted-path validation and are not recommended for normal users.

`TOKENLESS_TRACEPARENT` and the standard `TRACEPARENT` carry a W3C trace context for SLS records. Injecting one is the launcher's job: OpenTelemetry propagates W3C context through in-process carriers and does not export the active span as a process variable, so a host or adapter that wants correlation has to set one of these two variables in the environment it spawns Tokenless with. Tokenless only reads them. The override is read first, and an empty or unparsable override falls back to the standard variable so one typo cannot drop correlation for a whole session. Both are optional: when neither carries a usable context, records keep the previous shape and are written uncorrelated. The identity is stamped only onto the SLS JSONL — the local statistics database does not store it.

Database path priority is:

- Stats: `TOKENLESS_STATS_DB` > `TOKENLESS_DATA_DIR/stats.db` > `~/.tokenless/stats.db`
- Stash: `--stash-db` > `TOKENLESS_STASH_DB` > `TOKENLESS_DATA_DIR/stash.db` > `~/.tokenless/stash.db`
- RTK receipts: `TOKENLESS_DATA_DIR/rtk-outcomes.db` > `~/.tokenless/rtk-outcomes.db`

RTK receipts are independent of the statistics switch. They store the original and exact executed commands,
agent/session/tool identifiers, execution generation and output-change flags, not tool-output
text. PostTool consumes them once only when its command matches the registered execution. Unconsumed receipts expire after one day and
are deleted on a subsequent rewrite. An unusable receipt directory disables this fallback;
PostTool retains RTK ownership and returns the original output.

`TOKENLESS_DATA_DIR` is an explicit directory-level relocation and may point outside the real user home, including to a managed service directory under `/var/lib`. Both the CLI and bundled RTK writer reject filesystem root, relative paths, parent traversal, and existing non-directory targets. Without a valid higher-priority file override, an invalid explicit data directory disables that operation's SQLite state instead of silently falling back to home.

An empty value is treated as unset. `TOKENLESS_DATA_DIR` may name a directory that does not exist yet; Tokenless canonicalizes its nearest existing ancestor before creating it. File-level overrides are accepted only beneath the canonical real home or selected data directory, and existing database symlinks are rejected. `TOKENLESS_DATA_DIR` does not relocate `~/.tokenless/config.json` or the SLS JSONL output.

DeepSeek Harness is an exception to the default database location because its
sandbox removes inherited `TOKENLESS_*` variables and may not expose the home
directory. Its adapter uses `.tokenless` in the session workspace unless
`TOKENLESS_DATA_DIR` is set, and publishes managed shell aliases for that
directory plus `TOKENLESS_STATS_DB` and `TOKENLESS_STASH_DB`. The default
workspace directory contains a `.gitignore` with `*`, so complete tool text,
Stash payloads, and SQLite sidecars are not staged by `git add -A`. Custom paths
are not modified; make them accessible to the DSH shell sandbox and exclude
them from source control or backups as required by your data policy.

## Local and external data

| Data | Default path | Default content | Retention | Stop new data |
|------|--------------|-----------------|-----------|---------------|
| Local statistics | `~/.tokenless/stats.db` | Complete before/after text, identifiers, and metrics | Default 30 days for rows/events and 7 days for stored text payloads (sampled cleanup every 64 rows across CLI compression, `tokenless rtk`, and `TokenlessRuntime` / Python SDK); override via `stats_retention_days` / `stats_text_retention_days` (`0` or `null` for unlimited) or manual `tokenless stats prune` / `clear` / `compact` | `tokenless stats disable` |
| Stash | `~/.tokenless/stash.db` | Original strings, dropped middle segments of truncated arrays, complete object record arrays reduced to a sampled subset, deep subtrees, schema descriptions removed by truncation, build/log gaps, the complete original of rendered HTML pages, and each embedded string value (HTML, build log, or CSV/TSV table) rewritten inside JSON | One-hour TTL and 10,000 live entries; expired rows are purged lazily with non-blocking WAL checkpointing after batch or large-WAL purges | CLI: `--no-stash`; agent: disable the adapter |
| Configuration | `~/.tokenless/config.json` | Boolean toggles, optional retention day settings, `rtk_rollout`, and `exclude_commands` | Persistent | Not applicable |
| SLS JSONL | `/var/log/anolisa/sls/ops/tokenless.jsonl` | Metrics and identifiers, no compressed source text | Managed by SLS/Logtail infrastructure | `TOKENLESS_SLS_ENABLED=0` or config false |

### Sensitivity of local statistics

`before_text` and `after_text` in `stats.db` preserve complete content. `tokenless stats show` prints that content, while record-level and tool-use-level `tokenless stats diff` commands can render changed lines from it. They may contain:

- Source code and patches.
- Paths, user names, or environment details from command output.
- Business data returned by an API.
- Access tokens, cookies, or credentials found in logs.

On Unix, both writers enforce `0600` on `stats.db` and its existing `-wal`, `-shm`, and `-journal` sidecars before SQLite opens the file, so new databases and SQLite-created sidecars are not left world-readable:

- The `tokenless` CLI's SQLite recorder creates or tightens `stats.db` and existing sidecars before opening SQLite, checks sidecars again after WAL initialization (and re-tightens existing files during space reclamation), and then reuses the open connection for ordinary record writes. If `stats.db` or an existing sidecar cannot be secured before open—or sidecars fail the post-WAL check—opening fails closed (`tokenless stats` commands return an error, while compression hooks warn and continue without recording).
- The bundled RTK statistics patch runs the same pre-open check before opening `stats.db`—silently skipping the stats write while preserving wrapped command output and exit status if securing fails—and performs a best-effort sidecar check after the write attempt.

Legacy `0644` files created by earlier versions are tightened on the next write; do not rely on the process umask, and verify the deployed database and sidecars:

```bash
ls -l ~/.tokenless/stats.db*
```

### Sensitivity of Stash

Stash saves the original content removed by truncation, not a summary. For record reduction, the stashed entry is the complete original array before reduction, not only the omitted records. JSON fields are retained regardless of their names or empty values; their names and empty values do not trigger Stash writes. Explicit truncation and record reduction can still write to Stash. The `tokenless` CLI restricts its path to the real user home or selected data directory, but also verify that the database and SQLite sidecar files are not readable by other local users:

```bash
ls -l ~/.tokenless/stash.db*
```

TTL means that `retrieve` no longer returns an entry after one hour. Expired rows are deleted lazily during a later successful stash write or retrieval, so compression-only workloads also reclaim old entries. TTL is not an immediate secure-erasure guarantee for disk data, and deleting rows does not immediately shrink the SQLite file. When more than 10,000 live entries exist, the store evicts entries with the earliest expiry first, so retrieval can fail before one hour under heavy use.

### SLS excludes original text

Tokenless SLS JSONL includes the component, operation, session/tool-use identifiers, the host trace identity when one was propagated, the compression mode (`active` or `dry-run`), and character/token metrics. It does not include `before_text` or `after_text`. Identifiers can still be organizational runtime metadata and should follow the platform's log policy.

## Guidance for sensitive workloads

JSON compression retains diagnostic fields such as `debug`, `trace`, and `logs`.
The host may send these values to its configured model endpoint. If those fields
contain credentials or internal details, redact them at the tool or host boundary
before model submission. The former name-based deletion was not a reliable
sanitizer; disabling compression or Stash also does not redact outgoing content.

### Compress without recording

```bash
TOKENLESS_STATS_ENABLED=0 \
TOKENLESS_SLS_ENABLED=0 \
  tokenless compress-response --no-stash -f response.json
```

This applies to standalone CLI use. Agent adapters may use Stash by default. If the framework does not provide an appropriate exclusion rule, disable the adapter for sensitive tasks.

### Keep the adapter but do not apply compression

Set this in the environment used to start the agent:

```bash
export TOKENLESS_COMPRESSION_ENABLED=0
```

This is a dry-run and may still write local statistics or SLS. To avoid persistence, also set:

```bash
export TOKENLESS_STATS_ENABLED=0
export TOKENLESS_SLS_ENABLED=0
```

Dry-run does not create Stash entries, but it also does not disable RTK rewriting. Tool Ready is independently hard-disabled. Disable the adapter when all hook behavior must stop.

### Stop Tokenless completely in an agent

```bash
anolisa adapter disable tokenless <framework>
```

Restart the agent afterwards. Setting only `compression_enabled=false` does not stop hook or plugin execution.

## Clear data

Prune old local statistics or clear old stored text payloads non-destructively, then reclaim freed disk pages:

```bash
# Delete records, orphaned artifacts, and retrieve events older than 30 days
tokenless stats prune --older-than 30 --compact

# Clear only stored before/after text older than 7 days while keeping summary counts
tokenless stats prune --older-than 7 --trim-text --compact

# Apply configured stats_retention_days / stats_text_retention_days immediately
tokenless stats prune --compact

# Reclaim freed pages and truncate stats.db-wal explicitly
tokenless stats compact
```

Clear all local statistics records:

```bash
tokenless stats clear --yes
```

`stats clear` deletes all records and attempts best-effort WAL truncation plus `VACUUM` compaction (preserving `0600` permissions on `stats.db`), without removing the database file or SQLite sidecars. Tokenless currently has no Stash clear subcommand. For irreversible local-database removal:

1. Disable every Tokenless adapter.
2. Exit agents and Tokenless processes that may still use the databases.
3. Confirm that statistics history and Stash retrieval are no longer needed.
4. Back up anything that must be retained.
5. Inspect path overrides in the actual environment used to start the agent, service, and Tokenless:

```bash
env | grep -E '^TOKENLESS_(DATA_DIR|STATS_DB|STASH_DB)='
```

The statistics path resolves in this order: `TOKENLESS_STATS_DB`, `TOKENLESS_DATA_DIR/stats.db`, then `~/.tokenless/stats.db`. The Stash path resolves in this order: command-line `--stash-db`, `TOKENLESS_STASH_DB`, `TOKENLESS_DATA_DIR/stash.db`, then `~/.tokenless/stash.db`. Write the final values as verified absolute paths; do not expand untrusted environment values directly into a removal command.

The following command works for default and custom paths. Replace and print both paths first, then confirm that they are the Tokenless databases to remove:

```bash
stats_db='/absolute/path/to/resolved/stats.db'
stash_db='/absolute/path/to/resolved/stash.db'
printf '%s\n' "$stats_db" "$stash_db"
rm -f -- \
  "$stats_db" \
  "$stats_db-wal" \
  "$stats_db-shm" \
  "$stats_db-journal" \
  "$stash_db" \
  "$stash_db-wal" \
  "$stash_db-shm" \
  "$stash_db-journal"
```

This cannot be undone. Do not recursively remove the data directory or `~/.tokenless/` because either location may contain configuration or other files that you want to keep.

## Fine-grained OpenClaw control

The OpenClaw plugin also provides framework-level options:

| Option | Purpose |
|--------|---------|
| `rtk_enabled` | Rewrite supported shell commands through RTK |
| `tool_ready_enabled` | OpenClaw-side Tool Ready registration gate |
| `post_tool_enabled` | Replace supported live tool text before the model request |
| `verbose` | Plugin diagnostic logging |

The OpenClaw plugin does not compress tool schemas or provide content retrieval. Results that cannot
be safely optimized without retrieval pass through unchanged.

RTK, the OpenClaw-side Tool Ready registration gate, and PostTool default to on; verbose logging
defaults to off. The Tool Ready option currently has no operational effect because Tokenless
hard-disables the underlying check. Tokenless automatically decides whether JSON compaction or TOON is
useful and which tool outputs must pass through unchanged. The removed
`response_compression_enabled`, `toon_compression_enabled`, `skip_tools`, and `shell_tools` keys no
longer control the adapter.

These values are managed by OpenClaw plugin configuration, not `~/.tokenless/config.json`. The
adapter requires OpenClaw 2026.6.6 or later and explicit plugin enablement. Its manifest declares
`contracts.agentToolResultMiddleware: ["openclaw"]`. Unsupported or unrecognized versions are
rejected before installation. Missing runtime middleware disables PostTool with a warning rather
than using transcript-only compression. Restart the gateway as instructed after
changing them. On legacy hosts, registering middleware can itself truncate results before
Tokenless receives them; fail-open cannot undo that preprocessing. Supported hosts remain
usable within this limit. See the [OpenClaw compatibility notes](framework-integration.md#openclaw)
for the recommended upstream fix. Set `post_tool_enabled: false` to stop Tokenless from
registering result middleware while leaving RTK independently configurable.

## Related documents

- [Measuring savings](measuring-savings.md)
- [CLI reference](cli-reference.md)
- [Agent integration](framework-integration.md)
- [Troubleshooting](troubleshooting.md)
