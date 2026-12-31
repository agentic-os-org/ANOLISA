//! Compatibility command for sending code scans to the daemon.

use std::io::Read as _;
use std::path::PathBuf;

use asc_daemon_protocol::{CodeScanParams, DaemonRequest, method};
use clap::Args;

use crate::InputError;

/// Every engine mode the daemon serves; the CLI rejects anything else locally,
/// so an unknown or empty `--mode` is a usage error rather than a silent run
/// of the regex engine.
const SUPPORTED_MODES: [&str; 2] = ["regex", "llm"];

/// Scans one Bash or Python snippet through `asc-daemon`.
///
/// `--code` is the V1 argv channel and inherits the platform's single-argument
/// limit (`MAX_ARG_STRLEN`, 128 KiB on Linux), so larger sources must use
/// `--code-file` or `--stdin`; both are bounded by the daemon's 4 MiB business
/// frame. At most one source may be supplied. A repeated option keeps its last
/// value, as V1's Click parser does.
#[derive(Debug, Args)]
#[command(args_override_self = true)]
pub(crate) struct ScanCodeCommand {
    /// Source code to scan. Bounded by the platform argv limit (~128 KiB); use --code-file or --stdin for larger sources.
    #[arg(long, default_value = "", allow_hyphen_values = true)]
    code: String,
    /// Read the source code from a UTF-8 file instead of argv; the path is never sent to the daemon.
    #[arg(long)]
    code_file: Option<PathBuf>,
    /// Read the source code from stdin instead of argv.
    #[arg(long, alias = "code-stdin")]
    stdin: bool,
    /// Language: bash or python.
    #[arg(long, default_value = "bash")]
    language: String,
    /// Engine mode: regex or llm.
    #[arg(long, default_value = "regex")]
    mode: String,
}

impl ScanCodeCommand {
    /// Whether this invocation uses Code Scanner's local-model engine.
    pub(crate) fn is_llm_mode(&self) -> bool {
        self.mode == "llm"
    }

    /// Builds the request sent to the code-scan Action handler.
    pub(crate) fn request(&self) -> Result<DaemonRequest, InputError> {
        if !SUPPORTED_MODES.contains(&self.mode.as_str()) {
            return Err(InputError::InvalidCodeMode(self.mode.clone()));
        }
        let code = self.source()?;
        if code.trim().is_empty() {
            return Err(InputError::EmptyCode);
        }
        let request = DaemonRequest {
            trace_context: None,
            compatibility: None,
            method: method::ACTION_CODE_SCAN.to_owned(),
            params: serde_json::to_value(CodeScanParams {
                code,
                language: self.language.clone(),
                rules: None,
                mode: Some(self.mode.clone()),
            })?,
        };
        if !fits_business_frame(&request)? {
            return Err(InputError::CodeTooLarge);
        }
        Ok(request)
    }

    /// Resolves the source from exactly one channel, reading a file or stdin
    /// before any daemon traffic so an oversized source fails locally with a
    /// clear message rather than at the transport.
    fn source(&self) -> Result<String, InputError> {
        if self.stdin {
            if self.code_file.is_some() || !self.code.is_empty() {
                return Err(InputError::CodeSourceConflict);
            }
            return read_source(std::io::stdin().lock());
        }
        if let Some(path) = &self.code_file {
            if !self.code.is_empty() {
                return Err(InputError::CodeSourceConflict);
            }
            let file = std::fs::File::open(path).map_err(InputError::CodeRead)?;
            return read_source(file);
        }
        Ok(self.code.clone())
    }
}

/// Reads a whole source over a file or stdin, stopping at the raw frame size.
///
/// JSON encoding never shrinks a source, so anything longer than the 4 MiB
/// business frame can never be delivered and is rejected without reading
/// further, naming the actual limit instead of surfacing a transport failure.
/// Sources within that bound still may not fit once encoded; the exact
/// check runs in [`ScanCodeCommand::request`]. Non-UTF-8 bytes are reported,
/// never lossily repaired, matching the other source-carrying commands.
fn read_source(reader: impl std::io::Read) -> Result<String, InputError> {
    let limit = asc_daemon_client::MAX_FRAME_BYTES;
    let mut bytes = Vec::new();
    reader
        .take(u64::try_from(limit).unwrap_or(u64::MAX).saturating_add(1))
        .read_to_end(&mut bytes)
        .map_err(InputError::CodeRead)?;
    if bytes.len() > limit {
        return Err(InputError::CodeTooLarge);
    }
    String::from_utf8(bytes).map_err(|_| InputError::CodeUtf8)
}

/// Whether the encoded request fits the daemon's business frame.
///
/// The transport admits a request by its serialized size, and JSON escaping
/// can grow a source well past its raw length, so this measures the same
/// bytes with the protocol's own budget rule. Propagation members that the
/// client attaches later are charged to their separate allowance and never
/// reduce the business budget, so they are deliberately absent here.
fn fits_business_frame(request: &DaemonRequest) -> Result<bool, serde_json::Error> {
    let mut payload = serde_json::to_vec(request)?;
    payload.push(b'\n');
    asc_daemon_protocol::request_fits_budget(&payload)
}
