# L2 Module Comparison Benchmark

Paired comparison of **tokenless** (Rust) vs **headroom** (Python + PyO3)
on identical one-round tool outputs, across five payload categories:
`json`, `command`, `grep`, `code`, `diff`.

The harness is pure Rust (`src/l2/`, binary `l2_compare`); headroom runs as a
resident Python worker (`assets/worker/headroom_worker.py`) speaking a
line-delimited JSON protocol, so both compressors see byte-identical inputs
in the same round.

## Metrics

| Metric | Definition |
|---|---|
| Compression rate | `1 - tokens_after / tokens_before`, counted with **tiktoken-rs** on `o200k_base` (headline) and `cl100k_base` (side report) |
| Retention | Ground-truth items (substring/regex) still present after compression; Wilson 95% interval over pooled counts of the **independent** observations |
| Semantic score S | `retained / correct_uncompressed` — the share of questions the ORIGINAL text answered that the compressed text still answers, per question, at `temperature=0`; `None` when no key or zero denominator |
| Latency | p50/p95/p99 in ms — **bases differ per side, see below** |
| Sample size N | Independent observations behind compression/retention. Static categories compress deterministically, so repetitions of one sample count **once**; feeding every copy into bootstrap/Wilson would narrow the intervals without adding payload. Repetition count is sized from a 5-run pilot as `N = ceil((1.96·CV/0.05)²)` clamped to `[5, 50]` and still drives latency percentiles; bootstrap 95% CIs (10000 resamples, seed 42) |
| Comparability | `code` is reported but **not** cross-side comparable: tokenless' engine only accepts JSON values, so that payload reaches it inside a `{"content": ...}` envelope while headroom sees raw text. The paired gap is withheld and the report says why; each side's own rate still stands |

> **`json` sample shape:** author a `json` sample as an object or array at the
> top level. The enforced rule is narrower — a **top-level string** is rejected
> by both the asset check (`tests/l2_samples.rs`) and the tokenless entry point
> (`wire_before`). When the quoted text parses as an object or array the
> compressor unwraps it and is scored against the inner value while the
> before-count still reports the quoted form (one rate over two bases); when it
> does not, a bare string measures escaping rather than JSON compression. The
> guard therefore rejects every top-level string — deliberately broader than the
> engine's unwrap condition — while scalar top levels (number, bool, null) pass
> through unchanged. Use `content_json` or JSON `content_path` to let the loader
> normalize the payload to compact canonical wire form. When using `content_lines`,
> the content must already match that serialization; the asset check asserts this
> before comparing the two compressors.

### Latency bases (not cross-comparable)

| Side | Basis |
|---|---|
| tokenless (json/code) | **in-process**: `Instant` around the `JsonCompressor` call |
| tokenless (command/grep/diff) | **wrapped-minus-raw wall clock**: `tokenless rtk` run minus raw run (includes its process startup) |
| headroom | **worker-internal**: `perf_counter` around `router.compress` inside the worker (pipe/JSON framing excluded) |

## Running (three steps, all remote)

Everything builds and runs on a remote Linux host — tokenless is Linux-only
and headroom needs a Linux PyO3 build. Never build or run locally on macOS.

```bash
export L2_SSH_HOST=<host> L2_SSH_PASS=<password>   # L2_SSH_USER defaults to root
# Non-root account: also set L2_REMOTE_WORK to a writable dir, e.g.
#   export L2_SSH_USER=ubuntu L2_REMOTE_WORK=/home/ubuntu/work
./assets/scripts/remote_sync.sh                            # 1. rsync anolisa + headroom sources
./assets/scripts/remote_setup.sh                           # 2. idempotent env + builds
DASHSCOPE_API_KEY=<key> ./assets/scripts/remote_run.sh     # 3. resync, rebuild, run + pull reports/
```

`remote_run.sh` re-runs sync + setup so the measured binaries always match the
synced revision; setup is idempotent (it reuses a working headroom venv and
only does incremental cargo rebuilds), so the repeat is cheap and never
destroys the environment.

Reports land in this workspace's own `reports/` directory (`report.json` +
`L2_MODULE_COMPARISON_REPORT.md`), keeping L2 results separate from the L1
layer's. That directory is gitignored: reports are run/machine-specific
artifacts and are never committed — regenerate them or attach them to the PR as
CI artifacts.
Extra arguments to `remote_run.sh` are forwarded to `l2_compare`:
`--categories all|json,command,grep,code,diff`, `--n auto|<int>`,
`--no-probe`, `--model <id>`, `--report-dir <dir>`.

## Environment variables

| Variable | Used by | Meaning |
|---|---|---|
| `L2_SSH_HOST` | scripts | remote host or IP (never hard-coded) |
| `L2_SSH_USER` | scripts | remote user, default `root` |
| `L2_REMOTE_WORK` | scripts | remote workspace root, default `/root/work`. Set this to a writable dir when `L2_SSH_USER` is not root, or the run fails on permissions. |
| `L2_SSH_PASS` | scripts | ssh password (never stored in files) |
| `HEADROOM_SRC` | remote_sync | local headroom checkout, default `~/git_repo/headroom` |
| `DASHSCOPE_API_KEY` | l2_compare | enables the semantic probe; unset ⇒ all S = None |
| `HEADROOM_PYTHON` | l2_compare | python that can `import headroom`, default `python3` |
| `TOKENLESS_BIN` | l2_compare | tokenless run as `tokenless rtk`; default discovery: Tokenless release build, then `PATH` |

## Degradation matrix

The harness never aborts on a missing toolchain; it degrades and records the
degradation in the report:

| Missing | Effect |
|---|---|
| headroom worker (spawn/import failure) | headroom side skipped everywhere; one-sided report |
| Usable worker timing (`wall_time_s`) | Observation retained for compression and retention. The degradation list counts it by category. |
| `tokenless` | tokenless side of command/grep/diff skipped; raw commands still feed headroom |
| `DASHSCOPE_API_KEY` or `--no-probe` | all semantic scores reported as `None` |
| `/models` discovery failure | silent fallback to `qwen-max` |

## Timing coverage

Latency percentiles use valid timings from successful runs. Missing, null
or non-numeric `wall_time_s` values leave the payload usable but untimed.
A quoted number is not a measurement. The same rule applies to a timing
that overflows or underflows during conversion. For example, `0e-400` is
a measured zero while `1e-400` supplies no timing. Malformed JSON still
fails the request. The worker must still return a matching
request ID and compressed text without an error. The report shows
`—` in Markdown and `null` in JSON when a side has zero timed observations.
`latency_samples` and `latency_missing` count timed and untimed observations,
including repetitions. Task replay averages the available timings per sample and
shows an unavailable duration when a covered step has no valid timing.
The p99 check is unavailable if a side has no timed observations. With partial
timing, the report evaluates p99 from valid measurements and lists the missing
observations under Degradations. A measured zero counts as a valid timing.

## Quality gate

* tokenless trailing headroom by **> 15pp** compression in a category ⇒ L1 candidate signal
* semantic score **S < 0.85** ⇒ flagged
* p99 over budget ⇒ flagged (json < 2 ms, code < 5 ms, command/grep/diff < 10 ms, each on its own basis)

The Markdown report shows evaluated and unavailable counts for each check.
A paired gap uses one measurement per category. Semantic score and p99 latency
use one measurement per category and side. The report reserves an all-passed
conclusion for a run with complete quality measurements and no findings.
In `report.json`, `quality_gate` lists findings and `quality_gate_coverage`
contains the evaluated and unavailable counts for each check.

## Security note

> The remote scripts authenticate non-interactive SSH/rsync with
> `SSHPASS="$L2_SSH_PASS" sshpass -e`. `-e` reads the password from the
> environment rather than argv: with `-p` the password appears in the process
> table and any local user can read it out of `ps`. Never hard-code passwords
> or keys anywhere in the repository (see AGENTS.md §10 sensitive-data gate);
> prefer key-based auth when wiring these scripts into any longer-lived
> pipeline.
>
> `-e` narrows the exposure but does not remove it. The password still lives in
> the process environment, so anything running as the same user (or as root) can
> read it from `/proc/<pid>/environ` for as long as the process exists. On a
> shared or multi-tenant runner, treat that as unacceptable and use key-based
> auth instead: `-e` is a fix for the `ps`-visible-to-everyone case, not a way to
> make password auth safe on a host you do not control.
