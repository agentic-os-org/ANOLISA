//! Read-only verification. Active policy data never goes to a model.

use super::{IntentFailure, SPEC_FILE_BYTES, read_bounded_source, render};
use asc_intent::requirements::Requirements;
use asc_intent::verify::{VerificationError, check_symbolic, verify};
use clap::{Args, ValueEnum};
mod display;
use serde_json::{Value, json};
use std::{
    io::{self, IsTerminal, Write},
    path::Path,
    sync::atomic::AtomicBool,
    time::Duration,
};

#[derive(Debug, Clone, Copy, ValueEnum)]
enum Output {
    Text,
    Json,
}

#[derive(Debug, Args)]
pub(crate) struct Verify {
    /// Independent JSON requirements or a complete guided JSON preview.
    #[arg(long, value_name = "FILE")]
    requirements: String,
    /// Candidate Cedar to check as supplied, without normalization.
    #[arg(long, value_name = "FILE")]
    policy: String,
    /// Check the additive Sandbox view from the local daemon (policy administrator).
    #[arg(long)]
    active: bool,
    /// Also check candidate Cedar decision equivalence using `SymCC` and local cvc5.
    #[arg(long)]
    symcc: bool,
    /// Defaults to text in a terminal and JSON when redirected.
    #[arg(long, value_enum)]
    format: Option<Output>,
}

pub(super) fn read(path: &str, limit: usize) -> Result<String, IntentFailure> {
    let result = read_bounded_source(path, limit)
        .map_err(|e| IntentFailure::Spec(render::escape(&format!("{path}: {e}"))))?;
    if result.len() > limit {
        return Err(IntentFailure::Limit);
    }
    Ok(result)
}

impl Verify {
    pub(super) fn run(
        &self,
        socket: &Path,
        timeout: Duration,
        flag: &AtomicBool,
    ) -> Result<u8, IntentFailure> {
        let data = read(
            &self.requirements,
            asc_daemon_protocol::intent::INTENT_RESULT_BYTES,
        )?;
        let spec: Requirements = if let Ok(spec) = serde_json::from_str(&data) {
            spec
        } else {
            #[derive(serde::Deserialize)]
            struct Guided {
                format_version: String,
                requirements: Requirements,
            }
            let guided: Guided = serde_json::from_str(&data).map_err(|_| {
                IntentFailure::Input("expected requirements or guided preview JSON")
            })?;
            if guided.format_version != super::guided::VERSION {
                return Err(IntentFailure::Input("unsupported preview version"));
            }
            guided.requirements
        };
        let policy = read(&self.policy, SPEC_FILE_BYTES)?;
        let snapshot = if self.active {
            Some(super::request(
                socket,
                timeout,
                flag,
                asc_daemon_protocol::method::INTENT_SNAPSHOT,
                json!({}),
            )?)
        } else {
            None
        };
        let result = verify(&spec, &policy, snapshot);
        let (mut status, mut code, report) = match &result {
            Ok(r) => {
                let (name, code) = if r.violations.is_empty() {
                    ("passed", 0)
                } else {
                    ("violated", 3)
                };
                (name, code, json!(r))
            }
            Err(VerificationError::Invalid(e)) => {
                return Err(IntentFailure::Spec(render::escape(e)));
            }
            Err(e) => ("inconclusive", 4, json!({"reason":e.to_string()})),
        };
        let mut solver = Value::Null;
        let mut symbolic = None;
        if self.symcc {
            let rt = tokio::runtime::Builder::new_current_thread()
                .enable_all()
                .build()?;
            let check = rt.block_on(check_symbolic(&spec, &policy));
            match &check {
                Ok(None) => solver = json!({"candidate_decisions":"equivalent"}),
                Ok(Some(witness)) => {
                    solver = json!({"candidate_decisions":"different","counterexample":witness});
                    status = "violated";
                    code = 3;
                }
                Err(e) => {
                    solver = json!({"candidate_decisions":"unknown","reason":e.to_string()});
                    if code == 0 {
                        status = "inconclusive";
                        code = 4;
                    }
                }
            }
            symbolic = Some(check);
        }
        super::check_interrupt(flag)?;
        if matches!(self.format, Some(Output::Text))
            || self.format.is_none() && io::stdout().is_terminal()
        {
            display::summary(
                &mut io::stdout().lock(),
                code,
                self.active,
                &result,
                symbolic.as_ref(),
            )?;
            return Ok(code);
        }
        let scope = if self.active {
            "candidate_and_additive_sandbox"
        } else {
            "candidate_only"
        };
        let output = json!({
            "status": status,
            "scope": scope,
            "domain": "file.read, file.exec, file.write and network.use; Sandbox writes are ordinary writes only; no execution or approval proof",
            "report": report,
            "symcc": solver
        });
        writeln!(io::stdout().lock(), "{}", render::terminal_json(&output)?)?;
        Ok(code)
    }
}
