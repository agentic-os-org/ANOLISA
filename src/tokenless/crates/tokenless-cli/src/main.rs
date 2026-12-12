//! Tokenless CLI - LLM token optimization via schema and response compression.
mod env_check;
mod init;
mod rewrite_deadline;

use clap::{Parser, Subcommand, ValueEnum};
use std::ffi::OsString;
use std::fs;
use std::io::{self, IsTerminal as _, Read, Write};
use std::path::{Path, PathBuf};
use std::process;
use std::sync::Arc;
use tokenless_ccr::{SqliteStore, StashStore};
use tokenless_protocol::{Disposition, Request, RequestEnvelope, Response};
use tokenless_runtime::{
    CompressOptions, CompressResult, EntryOptions, MAX_INPUT_BYTES, MIN_TOON_CHARS,
    compress_response_with_store, compress_toon, dispatch_with_store, normalize_hash,
    record_compression, retrieve_recorded,
};
use tokenless_schema::SchemaCompressor;
use tokenless_stats::config::parse_retention_env_override;
use tokenless_stats::{
    CompressionMode, DiffSort, OperationType, PruneReport, ReclaimReport, RetentionPolicy,
    StatsRecord, StatsRecorder, TokenlessConfig, estimate_tokens,
};
use tokenless_stats::{
    ensure_state_dir, format_compare, format_compare_json, format_diff_report, format_list,
    format_show, format_summary_window, record_report, resolve_data_dir, session_report,
    tool_use_report, validate_database_path,
};

#[derive(Parser)]
#[command(
    name = "tokenless",
    version,
    about = "LLM token optimization via schema and response compression"
)]
struct Cli {
    #[command(subcommand)]
    command: Commands,
}

#[derive(Subcommand)]
enum Commands {
    /// Run one Protocol v2 lifecycle operation from a JSON request.
    Compress {
        #[arg(short, long)]
        file: Option<String>,
        /// Override the stash database path. Defaults to
        /// $TOKENLESS_DATA_DIR/stash.db or ~/.tokenless/stash.db.
        /// Must remain under the real home or selected data directory.
        #[arg(long)]
        stash_db: Option<String>,
        /// Set by `compress` or a POSIX Hook supervising a PreTool rewrite;
        /// the caller must start this process in a group of its own.
        #[arg(long = rewrite_deadline::CHILD_FLAG, hide = true)]
        rewrite_child: bool,
    },
    /// Compress OpenAI Function Calling tool schemas
    CompressSchema {
        #[arg(short, long)]
        file: Option<String>,
        /// Compress a JSON array of schemas
        #[arg(long)]
        batch: bool,
        /// Agent ID for stats (e.g. "copilot-shell")
        #[arg(long)]
        agent_id: Option<String>,
        /// Session ID for grouping
        #[arg(long)]
        session_id: Option<String>,
        /// Tool use ID
        #[arg(long)]
        tool_use_id: Option<String>,
        /// Disable reversible stash. By default, truncated descriptions are
        /// stashed so they can be retrieved via `tokenless retrieve`; this
        /// flag makes truncation lossy (the pre-stash behavior).
        #[arg(long)]
        no_stash: bool,
        /// Override the stash database path. Defaults to
        /// $TOKENLESS_DATA_DIR/stash.db or ~/.tokenless/stash.db.
        /// Must remain under the real home or selected data directory.
        #[arg(long)]
        stash_db: Option<String>,
    },
    /// Compress API responses
    CompressResponse {
        #[arg(short, long)]
        file: Option<String>,
        /// Agent ID for stats
        #[arg(long)]
        agent_id: Option<String>,
        /// Session ID for grouping
        #[arg(long)]
        session_id: Option<String>,
        /// Tool use ID
        #[arg(long)]
        tool_use_id: Option<String>,
        /// Max string length before truncation
        #[arg(long)]
        truncate_strings_at: Option<usize>,
        /// Array length that triggers truncation; the first n items are
        /// kept plus a tail window (see --array-tail-preserve). Arrays of
        /// at least 33 JSON objects use record reduction instead.
        #[arg(long)]
        truncate_arrays_at: Option<usize>,
        /// Items preserved from the tail of truncated arrays (default: 8).
        /// Does not apply to record reduction.
        #[arg(long)]
        array_tail_preserve: Option<usize>,
        /// Max nesting depth before truncation
        #[arg(long)]
        max_depth: Option<usize>,
        /// Disable reversible stash. By default, dropped array items and
        /// the complete arrays behind record reduction are stashed so they
        /// can be retrieved via `tokenless retrieve`; this flag makes
        /// truncation lossy and skips record reduction.
        #[arg(long)]
        no_stash: bool,
        /// Override the stash database path. Defaults to
        /// $TOKENLESS_DATA_DIR/stash.db or ~/.tokenless/stash.db.
        /// Must remain under the real home or selected data directory.
        #[arg(long)]
        stash_db: Option<String>,
    },
    /// Retrieve a stashed payload by its hash key. Accepts a bare 24-hex hash
    /// or any text containing a `<<tokenless:HASH>>` marker (the marker is
    /// extracted automatically).
    Retrieve {
        /// The stash hash, or a line containing a `<<tokenless:HASH>>` marker.
        hash: String,
        /// Override the stash database path. Defaults to
        /// $TOKENLESS_DATA_DIR/stash.db or ~/.tokenless/stash.db.
        #[arg(long)]
        stash_db: Option<String>,
    },
    /// View and export statistics
    #[command(subcommand)]
    Stats(StatsCommands),
    /// Encode JSON to TOON format. Payloads shorter than the minimum
    /// length (500 characters by default, matching the adapter hooks) pass
    /// through unchanged because TOON savings on small JSON are near-zero.
    /// Passthrough and no-savings runs write the original payload to stdout
    /// byte-for-byte (no trailing newline is added or stripped) and exit 0;
    /// the stderr note is informational only, so automation should detect
    /// encoding by comparing stdout with the input payload, not by parsing
    /// stderr. Encoded runs emit the TOON text without a trailing newline.
    CompressToon {
        #[arg(short, long)]
        file: Option<String>,
        /// Agent ID for stats
        #[arg(long)]
        agent_id: Option<String>,
        /// Session ID for grouping
        #[arg(long)]
        session_id: Option<String>,
        /// Tool use ID
        #[arg(long)]
        tool_use_id: Option<String>,
        /// Minimum payload length (in characters) for TOON encoding.
        /// Shorter payloads pass through unchanged; set to 0 to encode any
        /// payload that yields token savings.
        #[arg(long, value_name = "CHARS", default_value_t = MIN_TOON_CHARS)]
        min_toon_chars: usize,
    },
    /// Decode TOON format back to JSON
    DecompressToon {
        #[arg(short, long)]
        file: Option<String>,
    },
    /// Check tool environment readiness
    EnvCheck {
        /// Check a specific tool
        #[arg(long)]
        tool: Option<String>,
        /// Check all tools
        #[arg(long)]
        all: bool,
        /// Auto-fix missing dependencies
        #[arg(long)]
        fix: bool,
        /// Output full checklist
        #[arg(long)]
        checklist: bool,
        /// Output machine-readable JSON (for hook/plugin consumption)
        #[arg(long)]
        json: bool,
    },
    /// Detect installed agent frameworks and install tokenless adapters
    Init {
        /// Install a specific framework by name (e.g. claude-code, qoder)
        ///
        /// Names the single target to act on, so it cannot be combined with
        /// the other selection modes: `--all` would install unrelated adapters
        /// after the named one, and `--list` promises not to install anything.
        #[arg(long, conflicts_with_all = ["all", "list"])]
        framework: Option<String>,
        /// Install all installable frameworks without prompting
        #[arg(long)]
        all: bool,
        /// List framework status without installing
        #[arg(long)]
        list: bool,
    },
    /// Run the embedded RTK command line (see `tokenless rtk --help`)
    ///
    /// Commands rewritten by PreTool run RTK through this subcommand.
    #[command(disable_help_flag = true)]
    Rtk {
        #[arg(trailing_var_arg = true, allow_hyphen_values = true)]
        args: Vec<OsString>,
    },
}

/// Subcommand that hands the remaining arguments to the embedded RTK.
const RTK_SUBCOMMAND: &str = "rtk";
/// Program name RTK prints in usage and recovery hints.
const RTK_PROGRAM: &str = "tokenless rtk";

/// Returns the arguments to hand to RTK, without the end-of-options marker
/// before the command name.
///
/// RTK v0.49.0 parses its own command line and rejects a `--` before the
/// command: clap fails the parse, then RTK's fallback executes `--` as a
/// program and exits 127. POSIX.1-2017 XCU Guideline 10 makes the first `--`
/// that is not an option-argument the end-of-options delimiter, and RTK's
/// pre-command options take no values, so consume it at this hand-off. The RTK
/// source is upstream code fetched by packaging/build/setup-rtk.sh, so
/// Tokenless owns this argument normalization instead of patching the vendored
/// parser; the standalone `rtk` target keeps upstream behavior and is not
/// shipped. Markers after the command stay untouched, so
/// `tokenless rtk run -- <command>` still forwards `--` to `run`.
fn rtk_args(args: impl IntoIterator<Item = OsString>) -> Vec<OsString> {
    let mut args = args.into_iter();
    let mut forwarded = Vec::new();
    for arg in args.by_ref() {
        if arg == "--" {
            break;
        }
        let is_option = arg.to_string_lossy().starts_with('-');
        forwarded.push(arg);
        if !is_option {
            break;
        }
    }
    forwarded.extend(args);
    forwarded
}

#[derive(Debug, Clone, Copy, ValueEnum)]
enum DiffSortArg {
    Saved,
    Time,
}

const DEFAULT_DIFF_LIMIT: usize = 20;

impl From<DiffSortArg> for DiffSort {
    fn from(value: DiffSortArg) -> Self {
        match value {
            DiffSortArg::Saved => DiffSort::Saved,
            DiffSortArg::Time => DiffSort::Time,
        }
    }
}

#[derive(Subcommand)]
enum StatsCommands {
    /// Serve existing statistics over HTTP with a service credential
    Serve {
        /// Existing Tokenless data directory (contains stats.db)
        #[arg(long)]
        data_dir: std::path::PathBuf,
        /// File containing the Bearer credential; read at startup
        #[arg(long)]
        credential_file: std::path::PathBuf,
        /// Listen address; use a private network or TLS proxy for remote access
        #[arg(long, default_value = "127.0.0.1:7397")]
        listen: std::net::SocketAddr,
    },
    /// Show summary statistics with breakdown by operation
    Summary {
        #[arg(long, value_parser = parse_positive_usize)]
        limit: Option<usize>,
        /// Output machine-readable JSON
        #[arg(long)]
        json: bool,
        /// Compare two runs by session: baseline (compression-off) vs tokenless (compression-on).
        /// Provide exactly two session IDs.
        #[arg(long, num_args = 2, value_names = ["BASELINE_SESSION", "TOKENLESS_SESSION"])]
        compare: Option<Vec<String>>,
    },
    /// List recent records
    List {
        #[arg(short, long, default_value = "20")]
        limit: usize,
    },
    /// Show before/after text content for a specific record
    Show {
        /// Record database ID
        id: i64,
    },
    /// Explain estimated token savings with a unified content diff
    Diff {
        /// Record database ID
        #[arg(
            value_name = "RECORD_ID",
            required_unless_present = "session",
            conflicts_with = "session"
        )]
        id: Option<i64>,
        /// Session ID to summarize or inspect
        #[arg(long, required_unless_present = "id")]
        session: Option<String>,
        /// Restrict a session diff to one tool call
        #[arg(long, requires = "session")]
        tool_use_id: Option<String>,
        /// Maximum number of chains in a session overview
        #[arg(
            short,
            long,
            default_value_t = DEFAULT_DIFF_LIMIT,
            value_parser = parse_positive_usize,
            conflicts_with_all = ["id", "tool_use_id"]
        )]
        limit: usize,
        /// Session overview ordering
        #[arg(long, value_enum, conflicts_with_all = ["id", "tool_use_id"])]
        sort: Option<DiffSortArg>,
        /// Unchanged lines around each content change
        #[arg(short = 'U', long, default_value_t = 3)]
        context: usize,
        /// Disable ANSI colors even when stdout is a terminal
        #[arg(long)]
        no_color: bool,
        /// Output machine-readable JSON for the selected report
        ///
        /// Session overviews omit the `diff` object. Record and tool-use reports can
        /// include hunks when source content is available.
        #[arg(long)]
        json: bool,
    },
    /// Prune old statistics rows or stored text payloads
    Prune {
        /// Delete records older than this many days (or clear text when --trim-text is set)
        #[arg(long, value_name = "DAYS", value_parser = parse_positive_u32)]
        older_than: Option<u32>,
        /// Clear old before/after text payloads while keeping numeric metrics and summaries
        #[arg(long)]
        trim_text: bool,
        /// Reclaim freed database space (VACUUM + WAL checkpoint) after pruning
        #[arg(long)]
        compact: bool,
        /// Output machine-readable JSON
        #[arg(long)]
        json: bool,
    },
    /// Reclaim freed database space and truncate the WAL file
    Compact {
        /// Output machine-readable JSON
        #[arg(long)]
        json: bool,
    },
    /// Clear all statistics
    Clear {
        #[arg(long)]
        yes: bool,
    },
    /// Show stats recording status
    Status,
    /// Enable stats recording
    Enable,
    /// Disable stats recording
    Disable,
}

/// Boolean switch from the environment: `1`, `true`, or `yes` (case-insensitive)
/// enable it; any other non-empty value disables it; unset or empty keeps
/// `default`.
// Empty counts as unset so that the recording toggles in `tokenless-stats`
// and these switches follow one rule.
fn env_flag(name: &str, default: bool) -> bool {
    std::env::var(name)
        .ok()
        .filter(|value| !value.is_empty())
        .map_or(default, |value| {
            value == "1" || value.eq_ignore_ascii_case("true") || value.eq_ignore_ascii_case("yes")
        })
}

fn parse_positive_usize(value: &str) -> Result<usize, String> {
    let parsed = value
        .parse::<usize>()
        .map_err(|_| format!("invalid positive integer: {value}"))?;
    if parsed == 0 {
        return Err("value must be greater than zero".to_string());
    }
    Ok(parsed)
}

fn parse_positive_u32(value: &str) -> Result<u32, String> {
    let parsed = value
        .parse::<u32>()
        .map_err(|_| format!("invalid positive integer: {value}"))?;
    if parsed == 0 {
        return Err("value must be greater than zero".to_string());
    }
    Ok(parsed)
}

fn read_input(file: &Option<String>) -> Result<String, String> {
    // Cap stream reads at MAX_INPUT_BYTES + 1 via Read::take so a hostile
    // input cannot allocate gigabytes before the size check fires. The
    // post-read length comparison catches the truncated-at-limit case so
    // we still reject (rather than silently process a partial buffer).
    let limit = MAX_INPUT_BYTES as u64 + 1;
    let too_large = || {
        format!(
            "Input exceeds {} MiB limit",
            MAX_INPUT_BYTES / (1024 * 1024)
        )
    };
    match file {
        Some(path) => {
            let mut content = String::new();
            fs::File::open(path)
                .map_err(|e| format!("Failed to open file '{path}': {e}"))?
                .take(limit)
                .read_to_string(&mut content)
                .map_err(|e| format!("Failed to read file '{path}': {e}"))?;
            if content.len() > MAX_INPUT_BYTES {
                return Err(too_large());
            }
            Ok(content)
        }
        None => {
            use std::io::IsTerminal as _;
            if io::stdin().is_terminal() {
                return Err("No input provided. Use --file <path> or pipe via stdin: echo '{...}' | tokenless <command>".to_string());
            }
            let mut buf = String::new();
            io::stdin()
                .lock()
                .take(limit)
                .read_to_string(&mut buf)
                .map_err(|e| format!("Failed to read stdin: {e}"))?;
            if buf.len() > MAX_INPUT_BYTES {
                return Err(too_large());
            }
            if buf.trim().is_empty() {
                return Err("No input received on stdin".to_string());
            }
            Ok(buf)
        }
    }
}

/// Resolve the current user's home directory.
///
/// Re-exports `tokenless_stats::get_home_dir` so both the CLI binary and
/// shared stats/config code agree on a single passwd-rooted source of
/// truth (see `tokenless_stats::home`).
pub fn get_home_dir() -> String {
    tokenless_stats::get_home_dir()
}

/// Read a state override, including its DSH-managed shell alias.
fn state_path_override(primary: &str, dsh_managed: &str) -> Option<String> {
    std::env::var(primary)
        .ok()
        .filter(|path| !path.is_empty())
        .or_else(|| {
            if std::env::var("DSH_SHELL").as_deref() == Ok("1") {
                std::env::var(dsh_managed)
                    .ok()
                    .filter(|path| !path.is_empty())
            } else {
                None
            }
        })
}

/// Resolve the directory containing tokenless SQLite databases.
///
/// `TOKENLESS_DATA_DIR` affects statistics, stash and RTK receipts and may be an
/// absolute directory outside the real home. DSH's managed shell supplies the
/// same path through `DSH_TOKENLESS_DATA_DIR` because it removes inherited
/// `TOKENLESS_*` variables. An invalid explicit override is returned as an
/// error so state never silently moves back to the default.
fn get_data_dir(home: &str) -> Result<PathBuf, String> {
    let override_path = state_path_override("TOKENLESS_DATA_DIR", "DSH_TOKENLESS_DATA_DIR");
    let home = (!home.is_empty()).then(|| Path::new(home));
    resolve_data_dir(home, override_path.as_deref()).map_err(|error| error.to_string())
}

// Lazily snapshot path inputs for one command so stats and stash share the
// same passwd lookup and data-directory validation without global caching.
#[derive(Default)]
struct DatabasePathResolver {
    home: std::sync::OnceLock<String>,
    data_dir: std::sync::OnceLock<Result<PathBuf, String>>,
}

impl DatabasePathResolver {
    fn home(&self) -> &str {
        self.home.get_or_init(get_home_dir)
    }

    fn data_dir(&self) -> Result<&Path, &str> {
        self.data_dir
            .get_or_init(|| get_data_dir(self.home()))
            .as_ref()
            .map(PathBuf::as_path)
            .map_err(String::as_str)
    }
}

/// Resolve the database path. When `TOKENLESS_STATS_DB` is set, the path
/// is validated against the user's home and selected data directory;
/// otherwise `TOKENLESS_DATA_DIR` and then the default data directory are
/// used.
fn get_db_path_with(
    paths: &DatabasePathResolver,
    warn_on_rejected_override: bool,
) -> Result<PathBuf, String> {
    let home = paths.home();
    let data_dir = paths.data_dir();
    if let Some(env_path) = state_path_override("TOKENLESS_STATS_DB", "DSH_TOKENLESS_STATS_DB") {
        match validate_db_path(Path::new(&env_path), home, data_dir.ok()) {
            Ok(path) => return Ok(path),
            Err(reason) if warn_on_rejected_override => warn_soft(&format!(
                "[tokenless] ignoring TOKENLESS_STATS_DB: {reason}"
            )),
            Err(_) => {}
        }
    }
    let data_dir = data_dir.map_err(str::to_string)?;
    let path = data_dir.join("stats.db");
    validate_db_path(&path, home, Some(data_dir))
}

/// Validate a file-level override against the real home and selected data dir.
fn validate_db_path(path: &Path, home: &str, data_dir: Option<&Path>) -> Result<PathBuf, String> {
    let mut roots = Vec::with_capacity(2);
    if !home.is_empty() {
        roots.push(Path::new(home));
    }
    if let Some(data_dir) = data_dir {
        roots.push(data_dir);
    }
    validate_database_path(path, &roots).map_err(|error| error.to_string())
}

fn ensure_db_dir(db_path: &Path) -> Result<(), (String, i32)> {
    if let Some(parent) = db_path.parent() {
        ensure_state_dir(parent)
            .map_err(|e| (format!("Failed to create database directory: {e}"), 1))?;
    }
    Ok(())
}

fn open_recorder() -> Result<StatsRecorder, (String, i32)> {
    open_recorder_with(&DatabasePathResolver::default(), true)
}

fn open_recorder_with(
    paths: &DatabasePathResolver,
    warn_on_rejected_override: bool,
) -> Result<StatsRecorder, (String, i32)> {
    let db_path = get_db_path_with(paths, warn_on_rejected_override)
        .map_err(|error| (format!("Stats database unavailable: {error}"), 1))?;
    ensure_db_dir(&db_path)?;
    StatsRecorder::new(db_path).map_err(|e| (format!("Failed to open database: {e}"), 1))
}

fn open_recorder_with_retention(
    paths: &DatabasePathResolver,
    warn_on_rejected_override: bool,
    retention: RetentionPolicy,
) -> Result<StatsRecorder, (String, i32)> {
    let db_path = get_db_path_with(paths, warn_on_rejected_override)
        .map_err(|error| (format!("Stats database unavailable: {error}"), 1))?;
    ensure_db_dir(&db_path)?;
    StatsRecorder::with_retention(db_path, retention)
        .map_err(|e| (format!("Failed to open database: {e}"), 1))
}

fn try_open_recorder(paths: &DatabasePathResolver) -> Option<StatsRecorder> {
    try_open_recorder_with_retention(paths, RetentionPolicy::default())
}

fn try_open_recorder_with_retention(
    paths: &DatabasePathResolver,
    retention: RetentionPolicy,
) -> Option<StatsRecorder> {
    match open_recorder_with_retention(paths, true, retention) {
        Ok(recorder) => Some(recorder),
        Err((message, _)) => {
            warn_soft(&format!(
                "[tokenless-stats] WARNING: failed to open stats recorder: {message}"
            ));
            None
        }
    }
}

/// Best-effort stderr notice whose own write failure cannot fail the
/// command. `eprintln!` panics when writing to stderr fails (a full
/// filesystem behind redirected logs, a closed or EPIPE'd descriptor),
/// which turned every fail-soft notice into exit 101 while the command's
/// own output was fine: the stats warnings, the rejected-path and
/// stash-disabled fallbacks, and the no-savings, passthrough, dry-run and
/// mode-mismatch notices all sit on paths that otherwise succeed.
/// Write errors are discarded: there is no fallback channel, and
/// failing the command here is the regression to avoid. `main`'s fatal
/// `Error:` printer goes through [`report_fatal`] instead — it is on
/// the failure path, where the exit code itself is the contract.
fn warn_soft(message: &str) {
    use std::io::Write;
    let mut stderr = std::io::stderr();
    let _ = stderr.write_all(message.as_bytes());
    let _ = stderr.write_all(b"\n");
    let _ = stderr.flush();
}

/// Write one line of success-path output to stdout without panicking when the
/// write fails.
///
/// `println!` panics on a write error, so a command whose work was already
/// done answered 101 with a panic message on stderr instead of the status it
/// had earned - a full filesystem behind a redirect, or a consumer that
/// stopped reading. ktuner settled this shape under the same name: a broken
/// pipe means the consumer left while the work was finished, so the command
/// ends gracefully and keeps its exit code; any other write error fails it
/// through the operation-failure code the CLI already reports for a failed
/// write. The bytes are what `println!` wrote: the payload plus one LF.
fn write_stdout(payload: &str) -> Result<(), (String, i32)> {
    let mut stdout = io::stdout().lock();
    stdout_result(
        stdout
            .write_all(payload.as_bytes())
            .and_then(|()| stdout.write_all(b"\n"))
            .and_then(|()| stdout.flush()),
    )
}

/// `write_stdout` without the trailing LF, for a payload the caller has
/// already shaped. Flushed before returning so the bytes reach the consumer
/// while the command is still in the write - `retrieve` / `compress-toon` must
/// reproduce their payload byte-for-byte because the documented detection
/// contract compares that stdout against the input. Same broken-pipe policy,
/// same operation-error shape.
///
/// A confirmation prompt must not go through here - see `write_prompt_raw`.
fn write_stdout_raw(payload: &str) -> Result<(), (String, i32)> {
    let mut stdout = io::stdout().lock();
    stdout_result(
        stdout
            .write_all(payload.as_bytes())
            .and_then(|()| stdout.flush()),
    )
}

/// `write_stdout_raw` for a prompt that gates a destructive action: same bytes,
/// same flush ahead of the stdin read that follows it, but a write that did not
/// land fails the command instead of ending it gracefully.
///
/// The broken-pipe policy exists because the output it covers was already
/// earned: the consumer left once the work was done. A confirmation prompt is
/// the inverse shape - the destructive work has not happened yet, and happens
/// only if the user answers a question they must actually have seen. Answering
/// EPIPE with `Ok(())` reported an undelivered prompt as delivered, so
/// `stats clear` went on to block on stdin and, once something typed `y`,
/// cleared every record and exited 0 with an empty stderr. Every prompt write
/// failure - a closed pipe as much as a full device - therefore fails the
/// command before it waits for an answer it cannot act on.
fn write_prompt_raw(payload: &str) -> Result<(), (String, i32)> {
    let mut stdout = io::stdout().lock();
    stdout
        .write_all(payload.as_bytes())
        .and_then(|()| stdout.flush())
        .map_err(stdout_write_error)
}

/// Map a stdout write result onto the CLI's error contract: a broken pipe is a
/// pipeline condition and ends the command gracefully, any other failure is an
/// operation error.
fn stdout_result(result: io::Result<()>) -> Result<(), (String, i32)> {
    match result {
        Ok(()) => Ok(()),
        Err(error) if error.kind() == io::ErrorKind::BrokenPipe => Ok(()),
        Err(error) => Err(stdout_write_error(error)),
    }
}

/// The single body and code the CLI reports for a stdout write that failed.
fn stdout_write_error(error: io::Error) -> (String, i32) {
    (format!("Failed to write output: {error}"), 1)
}

/// Resolve the stash database path under a trusted state root.
///
/// File-level overrides may reside beneath the passwd-backed home or the
/// selected data directory. Callers fail open when no valid data directory is
/// available rather than writing state to an unintended fallback location.
fn get_stash_db_path_with(
    paths: &DatabasePathResolver,
    override_path: Option<&str>,
) -> Result<PathBuf, String> {
    let home = paths.home();
    let data_dir = paths.data_dir();
    // An explicit --stash-db override is validated the same way as the
    // TOKENLESS_STASH_DB env var: on rejection we warn AND fall back to the
    // selected data directory, so a bad file override does not silently drop
    // recoverability. An invalid data-directory override still fails closed.
    if let Some(p) = override_path.filter(|s| !s.is_empty()) {
        match validate_db_path(Path::new(p), home, data_dir.ok()) {
            Ok(valid) => return Ok(valid),
            Err(reason) => warn_soft(&format!("[tokenless] rejecting --stash-db {p}: {reason}")),
        }
    }
    if let Some(env_path) = state_path_override("TOKENLESS_STASH_DB", "DSH_TOKENLESS_STASH_DB") {
        match validate_db_path(Path::new(&env_path), home, data_dir.ok()) {
            Ok(path) => return Ok(path),
            Err(reason) => warn_soft(&format!(
                "[tokenless] ignoring TOKENLESS_STASH_DB: {reason}"
            )),
        }
    }
    let data_dir = data_dir.map_err(str::to_string)?;
    let path = data_dir.join("stash.db");
    validate_db_path(&path, home, Some(data_dir))
}

/// Open an existing stash for retrieval without creating state.
fn open_stash_reader(
    paths: &DatabasePathResolver,
    override_path: Option<&str>,
) -> Result<Arc<dyn StashStore>, String> {
    let path = get_stash_db_path_with(paths, override_path)?;
    if matches!(path.try_exists(), Ok(false)) {
        return Err(format!("stash database not found at {}", path.display()));
    }
    SqliteStore::open_read_only(&path)
        .map(|store| Arc::new(store) as Arc<dyn StashStore>)
        .map_err(|e| format!("cannot open stash db at {}: {e}", path.display()))
}

#[cfg(test)]
fn open_stash_store_or_err(override_path: Option<&str>) -> Result<Arc<dyn StashStore>, String> {
    open_stash_store_or_err_with(&DatabasePathResolver::default(), override_path)
}

fn open_stash_store_or_err_with(
    paths: &DatabasePathResolver,
    override_path: Option<&str>,
) -> Result<Arc<dyn StashStore>, String> {
    let path = get_stash_db_path_with(paths, override_path)?;
    ensure_db_dir(&path).map_err(|(message, _)| message)?;
    SqliteStore::new(&path)
        .map_err(|e| format!("cannot open stash db at {}: {}", path.display(), e))
        .map(|s| Arc::new(s) as Arc<dyn StashStore>)
}

/// Open the stash store or warn and return `None` so the caller can
/// fall back to lossless output.
fn open_stash_store_with(
    paths: &DatabasePathResolver,
    override_path: Option<&str>,
) -> Option<Arc<dyn StashStore>> {
    match open_stash_store_or_err_with(paths, override_path) {
        Ok(store) => Some(store),
        Err(e) => {
            warn_soft(&format!("[tokenless] stash disabled: {e}"));
            None
        }
    }
}

fn run() -> Result<(), (String, i32)> {
    let cli = Cli::parse();
    run_command(cli.command)
}

fn run_command(command: Commands) -> Result<(), (String, i32)> {
    match command {
        Commands::Compress {
            file,
            stash_db,
            rewrite_child,
        } => {
            let input = read_input(&file).map_err(|e| (e, 2))?;
            // Undecodable or version-mismatched requests carry no content to
            // echo, so no fail-open response can be built: exit 2.
            let request = RequestEnvelope::from_json(&input).map_err(|e| (e.to_string(), 2))?;
            let pre_tool = matches!(request.request, Request::PreTool(_));
            let start_deadline = || {
                rewrite_deadline::start()
                    .map_err(|error| (format!("cannot bound the RTK rewrite: {error}"), 1))
            };
            #[cfg(unix)]
            if !rewrite_child && pre_tool {
                // The child reports its own errors; its status becomes this one's.
                match rewrite_deadline::run_in_child(&input).map_err(|error| (error, 1))? {
                    0 => return Ok(()),
                    code => process::exit(code),
                }
            }
            // A Windows job holds only this process and what it starts, never
            // the caller's other processes, so the rewrite stays in this process.
            #[cfg(not(unix))]
            let _ = rewrite_child;
            // Here a Unix PreTool runs in the rewrite child, which leads a group
            // that the caller's cleanup never reaches. Its deadline therefore
            // covers all it does: started before the configuration and stores
            // are opened, and declared first so that it drops after they close.
            // A response that the timeout cuts short is never relayed, as
            // `compress` relays only a child that exits 0.
            let _child_deadline = (cfg!(unix) && pre_tool).then(start_deadline).transpose()?;

            // PostTool dry-runs still open the configured store to verify that
            // recovery is available. The pipeline substitutes an in-memory
            // store for candidate generation, so the persistent store receives
            // no Stash entries while the original result is emitted.
            let config = match &request.request {
                Request::PreTool(_) => TokenlessConfig::load_with_policy(),
                Request::PostTool(_) => TokenlessConfig::load_for_post_tool(),
                Request::BeforeModel(_) | Request::Retrieve(_) => TokenlessConfig::load(),
            };
            let database_paths = DatabasePathResolver::default();
            let compression_on = config.is_compression_enabled();
            let needs_stash = match &request.request {
                Request::BeforeModel(value) => {
                    compression_on
                        && matches!(
                            value.capabilities.recovery,
                            tokenless_protocol::RecoveryMethod::Tool { .. }
                        )
                }
                Request::PostTool(value) => {
                    value.capabilities.recovery.is_available()
                        && !tokenless_runtime::post_tool_command_is_excluded(
                            value,
                            &config.exclude_commands,
                        )
                }
                Request::Retrieve(_) => true,
                Request::PreTool(_) => false,
            };
            let stash = needs_stash
                .then(|| open_stash_store_or_err_with(&database_paths, stash_db.as_deref()))
                .transpose()
                .map_err(|error| (error, 1))?;
            let recorder = if config.is_stats_enabled() {
                try_open_recorder_with_retention(&database_paths, config.retention_policy())
            } else {
                None
            };
            // The rewritten command runs later from the agent's working directory,
            // so it names this executable by absolute path.
            let rtk_launcher = match &request.request {
                Request::PreTool(_) => Some(
                    std::env::current_exe()
                        .and_then(std::path::absolute)
                        .map_err(|error| {
                            (
                                format!(
                                    "cannot locate the tokenless executable for RTK commands: {error}"
                                ),
                                1,
                            )
                        })?,
                ),
                _ => None,
            };
            let rtk_data_dir = match &request.request {
                Request::PreTool(_) => Some(
                    database_paths
                        .data_dir()
                        .map_err(|error| (error.to_owned(), 1))?
                        .to_path_buf(),
                ),
                Request::PostTool(value)
                    if value.output_optimization == tokenless_protocol::OutputOptimization::Rtk =>
                {
                    match database_paths.data_dir() {
                        Ok(path) => Some(path.to_path_buf()),
                        Err(error) => {
                            warn_soft(&format!(
                                "tokenless: RTK receipt state unavailable: {error}; retaining RTK output ownership"
                            ));
                            None
                        }
                    }
                }
                _ => None,
            };
            // In this process the deadline covers only the rewrite, so a
            // response being written is never cut short. A caller that ends
            // this process when anything else stalls also ends what RTK
            // started, as the job ends with this process.
            let deadline = (!cfg!(unix) && pre_tool).then(start_deadline).transpose()?;
            let outcome = dispatch_with_store(
                &request,
                &EntryOptions {
                    compression_enabled: compression_on,
                    search_path_sharing_enabled: env_flag(
                        "TOKENLESS_SEARCH_PATH_SHARING_ENABLED",
                        true,
                    ),
                    diff_compression_enabled: env_flag("TOKENLESS_DIFF_COMPRESSION_ENABLED", true),
                    vcs_status_enabled: env_flag("TOKENLESS_VCS_STATUS_ENABLED", true),
                    html_extraction_enabled: env_flag("TOKENLESS_HTML_EXTRACTION_ENABLED", true),
                    browser_snapshot_enabled: env_flag("TOKENLESS_BROWSER_SNAPSHOT_ENABLED", true),
                    mixed_content_enabled: env_flag("TOKENLESS_MIXED_CONTENT_ENABLED", false),
                    stash_enabled: true,
                    rtk_launcher,
                    rtk_data_dir,
                    rtk_rollout: config.rtk_rollout.clone(),
                    exclude_commands: config.exclude_commands.clone(),
                },
                stash.as_ref(),
                recorder.as_ref(),
            );
            drop(deadline);
            let outcome = outcome.map_err(|error| (error.to_string(), 1))?;
            if let Response::PostTool(response) = &outcome.response.response
                && response.disposition == Disposition::NoSavings
            {
                warn_soft("tokenless: compression did not reduce size, outputting original");
            }

            let response_json = outcome.response.to_json().map_err(|e| (e.to_string(), 1))?;
            write_stdout(&response_json)?;

            record_compression(
                &request.attribution,
                &outcome,
                recorder.as_ref(),
                config.is_sls_enabled(),
            );
        }
        Commands::CompressSchema {
            file,
            batch,
            agent_id,
            session_id,
            tool_use_id,
            no_stash,
            stash_db,
        } => {
            let input = read_input(&file).map_err(|e| (e, 2))?;
            let value: serde_json::Value =
                serde_json::from_str(&input).map_err(|e| (format!("JSON parse error: {e}"), 2))?;

            // Load config before deciding on the stash so we can skip it
            // entirely when compression is disabled (dry-run). Attaching the
            // stash in dry-run would write entries whose `<<tokenless:KEY>>`
            // markers never reach the LLM (the original input is emitted),
            // orphaning them.
            let config = TokenlessConfig::load();
            let database_paths = DatabasePathResolver::default();
            let compression_on = config.is_compression_enabled();
            let expect_stash = compression_on && !no_stash;
            let stash = expect_stash
                .then(|| open_stash_store_with(&database_paths, stash_db.as_deref()))
                .flatten();
            let mut compressor = SchemaCompressor::new();
            if let Some(ref store) = stash {
                compressor = compressor.with_stash_store(store.clone());
            }

            if batch && !value.is_array() {
                return Err(("Expected a JSON array for --batch mode".to_string(), 1));
            }
            let after_compact = if expect_stash && stash.is_none() {
                compact_schema_json(&input)
            } else {
                let result = match &value {
                    serde_json::Value::Array(items) => serde_json::Value::Array(
                        items.iter().map(|item| compressor.compress(item)).collect(),
                    ),
                    _ => compressor.compress(&value),
                };
                if expect_stash && compressor.stash_errors() > 0 {
                    // The batch leaves stdout together. Discard every tentative
                    // schema and remove the stash keys this invocation owns.
                    compressor.rollback_stash_writes();
                    compact_schema_json(&input)
                } else {
                    serde_json::to_string(&result).unwrap_or_default()
                }
            };

            let before_tokens = estimate_tokens(&input);
            let after_tokens = estimate_tokens(&after_compact);
            let output_text = if after_tokens >= before_tokens {
                warn_soft(&format!(
                    "tokenless: schema compression did not reduce size ({before_tokens} -> {after_tokens} est. tokens), outputting original"
                ));
                // Discarded compressed output never reaches the LLM, so roll
                // back stash keys created during this compress — otherwise
                // markers live only in `after_compact` and orphan stash rows.
                compressor.rollback_stash_writes();
                input.clone()
            } else {
                after_compact.clone()
            };

            let stash_writes = stash.as_ref().map(|_| compressor.stash_writes());
            let stash_errors = stash.as_ref().map(|_| compressor.stash_errors());
            let stash_size = stash.as_ref().map(|s| s.len());
            if matches!(stash_errors, Some(e) if e > 0) {
                warn_soft(&format!(
                    "[tokenless] stash: {} stash operation(s) failed (check stash db health)",
                    stash_errors.expect("checked Some above")
                ));
            }

            let mode = resolve_mode(compression_on, before_tokens, after_tokens);
            let emit_text = if compression_on {
                output_text.clone()
            } else {
                input.clone()
            };
            // Byte-exact stdout, the contract `compress-toon` and `retrieve`
            // already enforce: emit the payload verbatim so a dry-run or
            // no-savings run reproduces the input byte-for-byte (the documented
            // detection pattern compares stdout with the input) and a candidate
            // that already ends in LF is not doubled. `println!` appended one,
            // desyncing stdout from the recorded `after` text. That text equals
            // the emitted bytes in active mode only: in dry-run `emit_text` is
            // the original input while `output_text` below keeps the smaller
            // predicted candidate, so the recorded `after_chars` is a prediction
            // rather than a byte count of stdout. `write_stdout` would append
            // that LF again, so this goes through the raw variant, which keeps
            // the shared broken-pipe policy.
            write_stdout_raw(&emit_text)?;

            record_compression_stats(
                &config,
                &database_paths,
                OperationType::CompressSchema,
                agent_id,
                session_id,
                tool_use_id,
                input,
                output_text,
                mode,
                stash_writes,
                stash_errors,
                stash_size,
            );
        }
        Commands::CompressResponse {
            file,
            agent_id,
            session_id,
            tool_use_id,
            truncate_strings_at,
            truncate_arrays_at,
            array_tail_preserve,
            max_depth,
            no_stash,
            stash_db,
        } => {
            let input = read_input(&file).map_err(|e| (e, 2))?;
            // Load config before deciding on the stash so we can skip it
            // entirely when compression is disabled (dry-run). Attaching the
            // stash in dry-run would write entries whose `<<tokenless:KEY>>`
            // markers never reach the LLM (the original input is emitted),
            // orphaning them.
            let config = TokenlessConfig::load();
            let database_paths = DatabasePathResolver::default();
            let compression_on = config.is_compression_enabled();
            let stash = if no_stash || !compression_on {
                None
            } else {
                open_stash_store_with(&database_paths, stash_db.as_deref())
            };
            let result = compress_response_with_store(
                &input,
                &CompressOptions {
                    truncate_strings_at,
                    truncate_arrays_at,
                    array_tail_preserve,
                    max_depth,
                    stash_enabled: !no_stash,
                    require_reversible: !no_stash,
                },
                compression_on,
                stash.as_ref(),
            )
            .map_err(|error| {
                let code = if matches!(
                    error,
                    tokenless_runtime::RuntimeError::InvalidJson(_)
                        | tokenless_runtime::RuntimeError::InputTooLarge { .. }
                ) {
                    2
                } else {
                    1
                };
                (error.to_string(), code)
            })?;
            // Surface persistent stash backend failures (disk full, locked DB,
            // I/O, rollback delete) so they aren't invisible. `stash_errors`
            // counts both compress-time stash writes and no-savings rollback
            // deletes. Keep the diagnostic when reversibility rejects the
            // truncated candidate.
            if matches!(result.stash_errors, Some(errors) if errors > 0) {
                warn_soft(&format!(
                    "[tokenless] stash: {} stash operation(s) failed (check stash db health)",
                    result.stash_errors.expect("checked Some above")
                ));
            }
            if result.disposition == Disposition::NoSavings {
                warn_soft(&format!(
                    "tokenless: response compression did not reduce size ({} -> {} est. tokens), outputting original",
                    result.before_tokens, result.after_tokens
                ));
            }

            let mode = resolve_mode(compression_on, result.before_tokens, result.after_tokens);
            let output_text = stats_after_text(&result, &input);
            // Byte-exact stdout, the contract `compress-toon` and `retrieve`
            // already enforce: emit the payload verbatim so a dry-run or
            // no-savings run reproduces the input byte-for-byte (the documented
            // detection pattern compares stdout with the input) and a compressed
            // candidate that already ends in LF is not doubled. `println!`
            // appended one, desyncing stdout from the recorded `after_text`.
            // That text equals the emitted bytes in active mode only: in dry-run
            // `result.output` is the original input while `stats_after_text`
            // below returns `result.compressed_output` for
            // `Disposition::DryRun`, so the recorded `after_chars` is a
            // prediction rather than a byte count of stdout. `write_stdout`
            // would append that LF again, so this goes through the raw variant,
            // which keeps the shared broken-pipe policy.
            write_stdout_raw(&result.output)?;

            record_compression_stats(
                &config,
                &database_paths,
                OperationType::CompressResponse,
                agent_id,
                session_id,
                tool_use_id,
                input,
                output_text,
                mode,
                result.stash_writes,
                result.stash_errors,
                result.stash_size,
            );
        }
        Commands::Retrieve { hash, stash_db } => {
            let hash = normalize_hash(&hash).map_err(|error| (error.to_string(), 1))?;
            let paths = DatabasePathResolver::default();
            let store = open_stash_reader(&paths, stash_db.as_deref())
                .map_err(|error| (format!("stash unavailable: {error}"), 1))?;
            // Keep interactive diagnostics without adding stats setup warnings
            // to the output of a model's recovery tool.
            let recorder = if !TokenlessConfig::load().is_stats_enabled() {
                None
            } else if io::stderr().is_terminal() {
                try_open_recorder(&paths)
            } else {
                open_recorder_with(&paths, false).ok()
            };
            let payload = retrieve_recorded(store.as_ref(), &hash, recorder.as_ref(), "cli")
                .map_err(|error| (error.to_string(), 1))?;
            // Byte-exact restore: do not append a trailing newline.
            write_stdout_raw(&payload)?;
        }
        Commands::Stats(stats_cmd) => {
            match stats_cmd {
                StatsCommands::Serve {
                    data_dir,
                    credential_file,
                    listen,
                } => {
                    let dir = tokenless_stats::validate_data_dir(&data_dir)
                        .map_err(|error| (error.to_string(), 1))?;
                    let db =
                        tokenless_stats::validate_database_path(&dir.join("stats.db"), &[&dir])
                            .map_err(|error| (error.to_string(), 1))?;
                    tokenless_stats::http::serve(db, listen, &credential_file)
                        .map_err(|error| (error.to_string(), 1))?;
                }
                StatsCommands::Summary {
                    limit,
                    json,
                    compare,
                } => {
                    let recorder = open_recorder()?;
                    if let Some(sessions) = compare {
                        let baseline_sid = sessions[0].as_str();
                        let tokenless_sid = sessions[1].as_str();
                        let baseline = recorder
                            .records_by_session(baseline_sid, limit)
                            .map_err(|e| (format!("Failed to query baseline: {e}"), 1))?;
                        let tokenless = recorder
                            .records_by_session(tokenless_sid, limit)
                            .map_err(|e| (format!("Failed to query tokenless: {e}"), 1))?;
                        if let Some(message) = missing_compare_sessions(
                            baseline_sid,
                            tokenless_sid,
                            &baseline,
                            &tokenless,
                        ) {
                            return Err((message, 1));
                        }
                        // Warn if a session's records do not match the expected mode,
                        // i.e. the baseline run was not recorded as dry-run.
                        warn_mode_mismatch("baseline", &baseline, CompressionMode::DryRun);
                        warn_mode_mismatch("tokenless", &tokenless, CompressionMode::Active);
                        if json {
                            write_stdout(&format_compare_json(&baseline, &tokenless))?;
                        } else {
                            write_stdout(&format_compare(&baseline, &tokenless))?;
                        }
                        return Ok(());
                    }
                    let window = recorder
                        .summary_window(limit)
                        .map_err(|e| (format!("Failed to query records: {e}"), 1))?;
                    window
                        .retrieve_totals
                        .as_ref()
                        .map_err(|e| (format!("Failed to query retrieve events: {e}"), 1))?;
                    if json {
                        write_stdout(&tokenless_stats::format_summary_window_json(&window))?;
                    } else {
                        write_stdout(&format_summary_window(
                            &window,
                            Some("Tokenless Statistics Summary"),
                        ))?;
                    }
                }
                StatsCommands::List { limit } => {
                    let recorder = open_recorder()?;
                    let records = recorder
                        .all_records(Some(limit))
                        .map_err(|e| (format!("Failed to query records: {e}"), 1))?;
                    write_stdout(&format_list(&records, limit))?;
                }
                StatsCommands::Show { id } => {
                    let recorder = open_recorder()?;
                    let record = recorder
                        .record_by_id(id)
                        .map_err(|e| (format!("Failed to query record: {e}"), 1))?
                        .ok_or_else(|| (format!("Record not found: {id}"), 1))?;
                    write_stdout(&format_show(&record))?;
                }
                StatsCommands::Diff {
                    id,
                    session,
                    tool_use_id,
                    limit,
                    sort,
                    context,
                    no_color,
                    json,
                } => {
                    let recorder = open_recorder()?;
                    let report = match (id, session) {
                        (Some(id), None) => {
                            let record = recorder
                                .record_by_id(id)
                                .map_err(|e| (format!("Failed to query record: {e}"), 1))?
                                .ok_or_else(|| (format!("Record not found: {id}"), 1))?;
                            record_report(&record, context)
                        }
                        (None, Some(session_id)) => {
                            let records = recorder
                                .records_for_diff(&session_id, tool_use_id.as_deref())
                                .map_err(|e| (format!("Failed to query diff records: {e}"), 1))?;
                            if records.is_empty() {
                                let scope = tool_use_id.as_deref().map_or_else(
                                    || format!("session {session_id:?}"),
                                    |tool| format!("tool use {tool:?} in session {session_id:?}"),
                                );
                                return Err((format!("No records found for {scope}"), 1));
                            }
                            if let Some(tool_use_id) = tool_use_id {
                                tool_use_report(&records, &session_id, &tool_use_id, context)
                            } else {
                                session_report(
                                    &records,
                                    &session_id,
                                    limit,
                                    sort.map(DiffSort::from).unwrap_or_default(),
                                )
                            }
                        }
                        _ => {
                            return Err((
                                "Specify exactly one of RECORD_ID or --session".to_string(),
                                2,
                            ));
                        }
                    };
                    if json {
                        let output = serde_json::to_string_pretty(&report)
                            .map_err(|e| (format!("Failed to serialize diff report: {e}"), 1))?;
                        write_stdout(&output)?;
                    } else {
                        let color = !no_color
                            && std::env::var_os("NO_COLOR").is_none()
                            && io::stdout().is_terminal();
                        write_stdout(&format_diff_report(&report, color))?;
                    }
                }
                StatsCommands::Prune {
                    older_than,
                    trim_text,
                    compact,
                    json,
                } => {
                    enum PruneAction {
                        Rows(u32),
                        TrimText(u32),
                        Policy(RetentionPolicy),
                    }
                    let action = match (older_than, trim_text) {
                        (Some(days), false) => PruneAction::Rows(days),
                        (Some(days), true) => PruneAction::TrimText(days),
                        (None, false) => {
                            let policy = TokenlessConfig::load().retention_policy();
                            if !policy.is_enabled() {
                                return Err((
                                    "Specify --older-than <DAYS>, or configure stats_retention_days / stats_text_retention_days."
                                        .to_string(),
                                    2,
                                ));
                            }
                            PruneAction::Policy(policy)
                        }
                        (None, true) => {
                            let Some(days) = TokenlessConfig::load().stats_text_retention_days()
                            else {
                                return Err((
                                    "Specify --older-than <DAYS> with --trim-text, or configure stats_text_retention_days."
                                        .to_string(),
                                    2,
                                ));
                            };
                            PruneAction::TrimText(days)
                        }
                    };
                    let recorder = open_recorder()?;
                    let report = match action {
                        PruneAction::Rows(days) => recorder.prune_older_than(days),
                        PruneAction::TrimText(days) => recorder.trim_text_older_than(days),
                        PruneAction::Policy(policy) => recorder.apply_retention(policy),
                    }
                    .map_err(|e| (format!("Failed to prune statistics: {e}"), 1))?;
                    let reclaim = compact
                        .then(|| {
                            recorder.compact().map_err(|e| {
                                (format!("Failed to compact statistics database: {e}"), 1)
                            })
                        })
                        .transpose()?;
                    write_prune_output(&report, reclaim.as_ref(), json)?;
                }
                StatsCommands::Compact { json } => {
                    let recorder = open_recorder()?;
                    let reclaim = recorder
                        .compact()
                        .map_err(|e| (format!("Failed to compact statistics database: {e}"), 1))?;
                    write_compact_output(&reclaim, json)?;
                }
                StatsCommands::Clear { yes } => {
                    let recorder = open_recorder()?;
                    if !yes {
                        // The prompt gates the destructive clear below, so an
                        // undelivered one fails here instead of waiting on stdin.
                        write_prompt_raw("Are you sure you want to clear all statistics? [y/N] ")?;
                        // A successful write can still have gone to a sink such as /dev/null.
                        if !io::stdin().is_terminal() || !io::stdout().is_terminal() {
                            return Err((
                                "Interactive confirmation requires terminal stdin and stdout; use --yes for automation."
                                    .to_string(),
                                1,
                            ));
                        }
                        let mut input = String::new();
                        if io::stdin().read_line(&mut input).unwrap_or(0) == 0 {
                            write_stdout("Cancelled.")?;
                            return Ok(());
                        }
                        if !input.trim().eq_ignore_ascii_case("y") {
                            write_stdout("Cancelled.")?;
                            return Ok(());
                        }
                    }
                    recorder
                        .clear()
                        .map_err(|e| (format!("Failed to clear: {e}"), 1))?;
                    write_stdout("Statistics cleared.")?;
                }
                StatsCommands::Status => {
                    let stats_env_set = std::env::var("TOKENLESS_STATS_ENABLED")
                        .ok()
                        .filter(|v| !v.is_empty());
                    let sls_env_set = std::env::var("TOKENLESS_SLS_ENABLED")
                        .ok()
                        .filter(|v| !v.is_empty());
                    let retention_env_raw = std::env::var("TOKENLESS_STATS_RETENTION_DAYS").ok();
                    let text_retention_env_raw =
                        std::env::var("TOKENLESS_STATS_TEXT_RETENTION_DAYS").ok();
                    let retention_env_set =
                        parse_retention_env_override(retention_env_raw.as_deref());
                    let text_retention_env_set =
                        parse_retention_env_override(text_retention_env_raw.as_deref());
                    let config = TokenlessConfig::load();
                    let file_exists = TokenlessConfig::config_file_exists();
                    let (file_has_retention, file_has_text_retention) =
                        TokenlessConfig::file_retention_keys_present();

                    let stats_state = if config.is_stats_enabled() {
                        "ENABLED"
                    } else {
                        "DISABLED"
                    };
                    let stats_source = if stats_env_set.is_some() {
                        "env override"
                    } else if file_exists {
                        "config file"
                    } else {
                        "default"
                    };
                    write_stdout(&format!(
                        "Stats recording: {stats_state} (via {stats_source})"
                    ))?;

                    let sls_state = if config.is_sls_enabled() {
                        "ENABLED"
                    } else {
                        "DISABLED"
                    };
                    let sls_source = if sls_env_set.is_some() {
                        "env override"
                    } else if file_exists {
                        "config file"
                    } else {
                        "default"
                    };
                    write_stdout(&format!("SLS recording:   {sls_state} (via {sls_source})"))?;

                    let stats_retention_state =
                        format_retention_days(config.stats_retention_days());
                    let stats_retention_source =
                        retention_source(retention_env_set, file_has_retention);
                    write_stdout(&format!(
                        "Stats retention: {stats_retention_state} (via {stats_retention_source})"
                    ))?;

                    let text_retention_state =
                        format_retention_days(config.stats_text_retention_days());
                    let text_retention_source =
                        retention_source(text_retention_env_set, file_has_text_retention);
                    write_stdout(&format!(
                        "Text retention:  {text_retention_state} (via {text_retention_source})"
                    ))?;
                }
                StatsCommands::Enable => {
                    persist_stats_enabled(true)?;
                    write_stdout("Stats recording enabled.")?;
                }
                StatsCommands::Disable => {
                    persist_stats_enabled(false)?;
                    write_stdout("Stats recording disabled.")?;
                }
            }
        }
        Commands::CompressToon {
            file,
            agent_id,
            session_id,
            tool_use_id,
            min_toon_chars,
        } => {
            let input = read_input(&file).map_err(|e| (e, 2))?;
            let config = TokenlessConfig::load();
            let compression_on = config.is_compression_enabled();
            // Share runtime scoring so CLI dry-run predictions match
            // `stats summary` and the Python/SDK compress_toon path. The
            // previous bytes/4 heuristic under-counted CJK. The shared
            // minimum-length gate keeps the CLI aligned with the adapter
            // hooks, which skip payloads under the same threshold.
            let result =
                compress_toon(&input, compression_on, min_toon_chars).map_err(|error| {
                    // JSON parse, oversized input, and TOON encode keep the
                    // documented compress-command exit code 2.
                    let code = if matches!(
                        error,
                        tokenless_runtime::RuntimeError::InvalidJson(_)
                            | tokenless_runtime::RuntimeError::InputTooLarge { .. }
                            | tokenless_runtime::RuntimeError::ToonEncode(_)
                    ) {
                        2
                    } else {
                        1
                    };
                    (error.to_string(), code)
                })?;
            // Byte-exact stdout: the documented detection contract compares
            // stdout with the input payload, so passthrough and no-savings
            // runs must reproduce the input verbatim. `println!` would append
            // a LF (added for inputs without one, doubled for inputs with
            // one) and break that comparison.
            write_stdout_raw(&result.output)?;

            // Every advisory note is emitted only after the payload is on
            // stdout and only through `warn_soft`, so a caller that redirects
            // stderr somewhere unwritable — `/dev/full`, a full log
            // filesystem — still gets the original JSON and exit code 0.
            // Documented contract: the note is informational only.
            let mode = resolve_mode(compression_on, result.before_tokens, result.after_tokens);
            match result.disposition {
                Disposition::Passthrough => {
                    // The Runtime reports one disposition for both reasons it
                    // declines to encode. Length is the only other gate that
                    // can fire here, so it also tells the two apart.
                    if input.chars().count() < min_toon_chars {
                        warn_soft(&format!(
                            "tokenless: payload under the {min_toon_chars}-character TOON minimum ({} chars), skipping encoding and outputting original JSON",
                            input.chars().count()
                        ));
                    } else {
                        warn_soft(
                            "tokenless: TOON cannot retain this payload's numbers exactly, skipping encoding and outputting original JSON",
                        );
                    }
                }
                Disposition::NoSavings => warn_soft(&format!(
                    "tokenless: TOON encoding did not reduce size ({} -> {} est. tokens), outputting original JSON",
                    result.before_tokens, result.after_tokens
                )),
                _ => {}
            }

            // Recorded `after` = the predicted TOON result (or original when
            // TOON did not reduce size), so dry-run captures the prediction.
            let record_after = stats_after_text(&result, &input);
            let database_paths = DatabasePathResolver::default();
            record_compression_stats(
                &config,
                &database_paths,
                OperationType::CompressToon,
                agent_id,
                session_id,
                tool_use_id,
                input,
                record_after,
                mode,
                None,
                None,
                None,
            );
        }
        Commands::DecompressToon { file } => {
            let input = read_input(&file).map_err(|e| (e, 2))?;
            let value: serde_json::Value = toon_format::decode_default(&input)
                .map_err(|e| (format!("toon decode failed: {e}"), 2))?;
            let output = serde_json::to_string_pretty(&value)
                .map_err(|e| (format!("Serialization error: {e}"), 2))?;
            let output = output.trim_end().to_string();
            if !output.is_empty() {
                write_stdout(&output)?;
            }
        }
        Commands::EnvCheck {
            tool,
            all,
            fix,
            checklist,
            json,
        } => {
            env_check::run(tool.as_deref(), all, fix, checklist, json)?;
        }
        Commands::Init {
            framework,
            all,
            list,
        } => {
            init::run(framework, all, list)?;
        }
        // Defensive: main() hands `rtk` to RTK before the Tokenless parser
        // sees it, so this arm normally does not run.
        Commands::Rtk { args } => process::exit(run_rtk_subcommand(args)),
    }

    Ok(())
}

/// Strip formatting whitespace from an already validated schema without
/// reserializing its strings or rounding number literals.
fn compact_schema_json(input: &str) -> String {
    let mut compact = String::with_capacity(input.len());
    let mut in_string = false;
    let mut escaped = false;
    for character in input.chars() {
        if in_string {
            if escaped {
                escaped = false;
            } else if character == '\\' {
                escaped = true;
            } else if character == '"' {
                in_string = false;
            }
        } else if character == '"' {
            in_string = true;
        } else if matches!(character, ' ' | '\t' | '\r' | '\n') {
            continue;
        }
        compact.push(character);
    }
    compact
}

/// Text recorded as the statistics "after" side for one compression result.
///
/// Only `Applied` and `DryRun` measure the candidate. Every other
/// disposition (no-savings, timeout, passthrough, recoverability, tool error)
/// emitted the original, so recording the discarded candidate would book
/// savings that never reached the model. Mirrors the Runtime's
/// `record_stats` selection; `record_compression_stats` then skips records
/// whose after side is not smaller.
fn stats_after_text(result: &CompressResult, input: &str) -> String {
    match result.disposition {
        Disposition::Applied | Disposition::DryRun => result.compressed_output.clone(),
        _ => input.to_string(),
    }
}

/// Resolve the recording mode from the compression toggle.
///
/// When compression is disabled (dry-run), the original input is emitted so
/// the LLM context stays uncompressed, but the predicted savings are still
/// recorded — enabling A/B comparison of the same task with/without
/// compression.
fn resolve_mode(
    compression_on: bool,
    before_tokens: usize,
    after_tokens: usize,
) -> CompressionMode {
    if compression_on {
        CompressionMode::Active
    } else {
        warn_soft(&format!(
            "tokenless: dry-run mode (compression disabled) — emitted original, predicted {before_tokens} -> {after_tokens} est. tokens"
        ));
        CompressionMode::DryRun
    }
}

/// Error text when a `--compare` side has no recorded stats.
///
/// An empty side used to format as a successful 0% report, which hid typos
/// and made A/B scripts look like "no savings". Fail closed like
/// `stats diff --session` and the Python `TokenlessStats.compare` client.
fn missing_compare_sessions(
    baseline_sid: &str,
    tokenless_sid: &str,
    baseline: &[StatsRecord],
    tokenless: &[StatsRecord],
) -> Option<String> {
    let mut missing = Vec::new();
    if baseline.is_empty() {
        missing.push(format!("baseline session {baseline_sid:?}"));
    }
    if tokenless.is_empty() {
        missing.push(format!("tokenless session {tokenless_sid:?}"));
    }
    (!missing.is_empty()).then(|| format!("No records found for {}", missing.join(" and ")))
}

/// Warn (to stderr) when a session's records were not recorded in the expected
/// mode, e.g. a "baseline" session that was not run with compression disabled.
/// A non-blocking sanity hint — comparison still proceeds.
fn warn_mode_mismatch(label: &str, records: &[StatsRecord], expected: CompressionMode) {
    if records.is_empty() {
        return;
    }
    let mismatched = records.iter().filter(|r| r.mode != expected).count();
    if mismatched > 0 {
        warn_soft(&format!(
            "tokenless: warning — {} session has {} record(s) not in {} mode (comparison may be inaccurate)",
            label,
            mismatched,
            expected.as_str()
        ));
    }
}

/// Persist only the stats recording toggle to `config.json`.
///
/// Starts from the on-disk file rather than [`TokenlessConfig::load`], so a
/// session `TOKENLESS_COMPRESSION_ENABLED` / `TOKENLESS_SLS_ENABLED` override
/// is not copied into durable config. Runtime `stats status` still uses
/// [`TokenlessConfig::load`] and therefore still honors those env vars.
fn persist_stats_enabled(enabled: bool) -> Result<(), (String, i32)> {
    let config = stats_persist_snapshot(TokenlessConfig::load_from_file(), enabled);
    config
        .save()
        .map_err(|e| (format!("Failed to save config: {e}"), 1))?;
    Ok(())
}

/// Snapshot written by `stats enable` / `stats disable`.
///
/// `file_config` is the on-disk document with no process-env merge. Only
/// `stats_enabled` changes; compression and SLS stay as stored.
fn stats_persist_snapshot(file_config: TokenlessConfig, enabled: bool) -> TokenlessConfig {
    let mut config = file_config;
    config.stats_enabled = enabled;
    config
}

fn format_retention_days(days: Option<u32>) -> String {
    match days {
        Some(1) => "1 day".to_string(),
        Some(n) => format!("{n} days"),
        None => "unlimited".to_string(),
    }
}

fn retention_source(env_override: Option<Option<u32>>, in_file: bool) -> &'static str {
    if env_override.is_some() {
        "env override"
    } else if in_file {
        "config file"
    } else {
        "default"
    }
}

fn format_reclaim_line(reclaim: &ReclaimReport) -> String {
    if reclaim.vacuum_completed {
        format!(
            "Compacted statistics database: {} -> {} bytes.",
            reclaim.bytes_before, reclaim.bytes_after
        )
    } else {
        format!(
            "Compaction deferred (database busy): {} -> {} bytes.",
            reclaim.bytes_before, reclaim.bytes_after
        )
    }
}

fn write_prune_output(
    report: &PruneReport,
    reclaim: Option<&ReclaimReport>,
    json: bool,
) -> Result<(), (String, i32)> {
    if json {
        let mut payload = serde_json::json!({
            "schema_version": "1.0",
            "stats_rows_deleted": report.stats_rows_deleted,
            "text_rows_trimmed": report.text_rows_trimmed,
            "artifacts_deleted": report.artifacts_deleted,
            "retrieve_events_deleted": report.retrieve_events_deleted,
            "compacted": reclaim.is_some_and(|r| r.vacuum_completed),
        });
        if let Some(reclaim) = reclaim
            && let Some(obj) = payload.as_object_mut()
        {
            obj.insert(
                "reclaim".to_string(),
                serde_json::to_value(reclaim).unwrap_or_default(),
            );
        }
        let formatted = serde_json::to_string_pretty(&payload)
            .map_err(|e| (format!("Failed to serialize prune report: {e}"), 1))?;
        return write_stdout(&formatted);
    }
    let mut lines = vec![format!(
        "Pruned statistics: {} row(s) deleted, {} row(s) text-trimmed, {} orphaned artifact(s) deleted, {} retrieve event(s) deleted.",
        report.stats_rows_deleted,
        report.text_rows_trimmed,
        report.artifacts_deleted,
        report.retrieve_events_deleted
    )];
    if let Some(reclaim) = reclaim {
        lines.push(format_reclaim_line(reclaim));
    }
    write_stdout(&lines.join("\n"))
}

fn write_compact_output(reclaim: &ReclaimReport, json: bool) -> Result<(), (String, i32)> {
    if json {
        let mut payload = serde_json::to_value(reclaim)
            .map_err(|e| (format!("Failed to serialize compact report: {e}"), 1))?;
        if let Some(obj) = payload.as_object_mut() {
            obj.insert("schema_version".to_string(), serde_json::json!("1.0"));
        }
        let formatted = serde_json::to_string_pretty(&payload)
            .map_err(|e| (format!("Failed to serialize compact report: {e}"), 1))?;
        return write_stdout(&formatted);
    }
    write_stdout(&format_reclaim_line(reclaim))
}

/// Record compression stats — best-effort so compression output
/// is never blocked by database errors.
///
/// All metrics (chars, tokens) are derived from actual text content,
/// never from caller-supplied estimates.
#[allow(clippy::too_many_arguments)]
fn record_compression_stats(
    config: &TokenlessConfig,
    database_paths: &DatabasePathResolver,
    op: OperationType,
    agent_id: Option<String>,
    session_id: Option<String>,
    tool_use_id: Option<String>,
    before_text: String,
    after_text: String,
    mode: CompressionMode,
    stash_writes: Option<usize>,
    stash_errors: Option<usize>,
    stash_size: Option<usize>,
) {
    // Short-circuit only if both stats and SLS are disabled.
    if !config.is_stats_enabled() && !config.is_sls_enabled() {
        return;
    }

    let before_bytes = before_text.len();
    let after_bytes = after_text.len();

    // Skip recording if there was no actual token savings
    let before_tokens = estimate_tokens(&before_text);
    let after_tokens = estimate_tokens(&after_text);
    if after_tokens >= before_tokens {
        return;
    }

    let pid = std::process::id();
    let agent = agent_id
        .as_deref()
        .map(|a| a.to_string())
        .unwrap_or_else(|| "cli".to_string());
    let mut record = StatsRecord::new(
        op,
        agent,
        before_bytes,
        before_tokens,
        after_bytes,
        after_tokens,
    )
    .with_before_text(before_text)
    .with_after_text(after_text);
    if let Some(sid) = session_id {
        record = record.with_session_id(sid);
    }
    if let Some(tuid) = tool_use_id {
        record = record.with_tool_use_id(tuid);
    }
    record = record
        .with_source_pid(pid as i64)
        .with_mode(mode)
        .with_stash(stash_writes, stash_errors, stash_size);

    // SQLite stats recording — gated by stats_enabled. The warning is
    // best-effort: a failed stderr write (full filesystem behind
    // redirected logs) must not turn a fail-soft stats miss into a
    // failed compression command.
    if config.is_stats_enabled()
        && let Some(recorder) =
            try_open_recorder_with_retention(database_paths, config.retention_policy())
        && let Err(e) = recorder.record(&record)
    {
        warn_soft(&format!(
            "[tokenless-stats] WARNING: failed to record stats entry: {e}"
        ));
    }

    // SLS recording — fail-silent, independent of SQLite
    if config.is_sls_enabled() {
        let writer = tokenless_stats::SlsWriter::new();
        writer.write(&record);
    }
}

/// Print a fatal error without letting the print replace the exit status.
///
/// `eprintln!` panics when writing to stderr fails (a full filesystem
/// behind redirected logs, a closed descriptor), and a panic on this path
/// would trade the code `run()` chose - 2 for rejected input, 1 for an
/// operation failure - for 101. The status is the machine-readable verdict
/// a caller reads and the message is only its detail, so the write error is
/// discarded: there is no fallback channel. The bytes are unchanged
/// whenever stderr accepts them.
fn report_fatal(message: &str) {
    let mut stderr = io::stderr();
    let _ = writeln!(stderr, "Error: {message}");
    let _ = stderr.flush();
}

struct PostRtkRetentionContext {
    db_path: PathBuf,
    policy: RetentionPolicy,
    before_snapshot: tokenless_stats::RetentionSnapshot,
}

fn prepare_post_rtk_retention() -> Option<PostRtkRetentionContext> {
    let config = TokenlessConfig::load();
    if !config.is_stats_enabled() {
        return None;
    }
    let policy = config.retention_policy();
    if !policy.is_enabled() {
        return None;
    }
    let resolver = DatabasePathResolver::default();
    let db_path = get_db_path_with(&resolver, false).ok()?;
    let before_snapshot = StatsRecorder::read_retention_snapshot(&db_path).ok()?;
    Some(PostRtkRetentionContext {
        db_path,
        policy,
        before_snapshot,
    })
}

fn run_rtk_subcommand(args: impl IntoIterator<Item = OsString>) -> i32 {
    let retention_ctx = prepare_post_rtk_retention();
    let status = rtk::run(RTK_PROGRAM, rtk_args(args));
    if let Some(ctx) = retention_ctx {
        let _ = StatsRecorder::maybe_run_periodic_retention(
            &ctx.db_path,
            ctx.policy,
            ctx.before_snapshot,
            i64::from(std::process::id()),
        );
    }
    status
}

fn main() {
    // RTK parses its own arguments, including help flags, so they bypass the
    // Tokenless parser. The end-of-options marker before the command is
    // consumed first: RTK would run it as a program instead of treating it as
    // a delimiter.
    let mut args = std::env::args_os().skip(1);
    if args.next().is_some_and(|arg| arg == RTK_SUBCOMMAND) {
        process::exit(run_rtk_subcommand(args));
    }
    if let Err((msg, code)) = run() {
        report_fatal(&msg);
        process::exit(code);
    }
}

#[cfg(test)]
mod tests;
