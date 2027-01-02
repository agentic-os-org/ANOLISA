use serde::Serialize;
use tokio::time::Instant;

use super::{output, Cancellation, MAX_OUTPUT_BYTES};

// One record fits in a nonblocking atomic pipe write on supported systems.
const MAX_RECORD_BYTES: usize = if nix::libc::PIPE_BUF < output::WRITE_CHUNK_BYTES {
    nix::libc::PIPE_BUF
} else {
    output::WRITE_CHUNK_BYTES
};

#[derive(Serialize)]
struct Record<'a> {
    schema_version: u32,
    #[serde(flatten)]
    event: Event<'a>,
}

#[derive(Serialize)]
#[serde(tag = "type", rename_all = "snake_case")]
pub(crate) enum Event<'a> {
    AssistantDelta {
        text: &'a str,
    },
    ToolStarted {
        call_id: u32,
        name: &'a str,
        #[serde(skip_serializing_if = "Option::is_none")]
        mcp_server: Option<&'a str>,
    },
    ToolFinished {
        call_id: u32,
        name: &'a str,
        #[serde(skip_serializing_if = "Option::is_none")]
        mcp_server: Option<&'a str>,
        is_error: bool,
    },
    Result {
        status: &'static str,
        error_code: Option<&'static str>,
    },
    /// The provider answered a transient failure and the turn is waiting
    /// `delay_ms` before attempt `attempt` (the first attempt is 1).
    ProviderRetry {
        attempt: u32,
        delay_ms: u64,
    },
}

fn encode(event: Event<'_>) -> std::io::Result<Vec<u8>> {
    let mut bytes = serde_json::to_vec(&Record {
        schema_version: 1,
        event,
    })?;
    bytes.push(b'\n');
    Ok(bytes)
}

pub(crate) struct Progress {
    deadline: Instant,
    remaining: usize,
    partial_record: bool,
    failure: Option<&'static str>,
}

impl Progress {
    pub(super) fn new(deadline: Instant) -> Self {
        Self {
            deadline,
            remaining: MAX_OUTPUT_BYTES,
            partial_record: false,
            failure: None,
        }
    }

    pub(crate) fn writable(&self) -> bool {
        !self.partial_record
    }

    /// Code of the first record this sink failed to write, if any.
    pub(crate) fn failure(&self) -> Option<&'static str> {
        self.failure
    }

    pub(crate) async fn text(&mut self, mut text: &str) -> Result<(), &'static str> {
        while !text.is_empty() {
            let mut end = text.len().min(MAX_RECORD_BYTES);
            let bytes = loop {
                while !text.is_char_boundary(end) {
                    end -= 1;
                }
                let bytes = encode(Event::AssistantDelta { text: &text[..end] })
                    .map_err(|_| "output_unavailable")?;
                if bytes.len() <= MAX_RECORD_BYTES {
                    break bytes;
                }
                end /= 2;
            };
            self.write_record(&bytes).await?;
            text = &text[end..];
        }
        Ok(())
    }

    pub(crate) async fn emit(&mut self, event: Event<'_>) -> Result<(), &'static str> {
        let bytes = encode(event).map_err(|_| "output_unavailable")?;
        self.write_record(&bytes).await
    }

    async fn write_record(&mut self, bytes: &[u8]) -> Result<(), &'static str> {
        self.write(bytes)
            .await
            .inspect_err(|&code| self.failure = Some(code))
    }

    async fn write(&mut self, bytes: &[u8]) -> Result<(), &'static str> {
        if bytes.len() > MAX_RECORD_BYTES {
            return Err("output_limit");
        }
        self.remaining = self
            .remaining
            .checked_sub(bytes.len())
            .ok_or("output_limit")?;
        output::write_tracked(
            std::io::stdout(),
            bytes,
            self.deadline,
            &mut Cancellation::default(),
            &mut self.partial_record,
        )
        .await
        .map_err(|error| match error.kind() {
            std::io::ErrorKind::TimedOut => "timeout",
            _ => "output_unavailable",
        })
    }
}

pub(super) async fn emit_result(
    error_code: Option<&'static str>,
    exit_code: i32,
    deadline: Instant,
    cancellation: &mut Cancellation,
) -> i32 {
    let status = if error_code.is_some() {
        "failed"
    } else {
        "completed"
    };
    let Ok(bytes) = encode(Event::Result { status, error_code }) else {
        return 1;
    };
    match output::write(std::io::stdout(), &bytes, deadline, cancellation).await {
        Ok(()) => exit_code,
        Err(_) => 1,
    }
}
