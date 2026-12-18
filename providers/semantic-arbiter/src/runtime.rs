//! Neutral runtime-observation evidence source for the Diagnosis scenario.
//!
//! The arbiter is a neutral decision component: it does NOT observe runtime state
//! itself. It consumes runtime interruptions observed by an external observability
//! source (e.g. AgentSight) and delivered as facts.
//!
//! TEMPORARY direct coupling: AW has no uniform delivery channel for these facts
//! yet, so this module fetches them directly from the observability source's HTTP
//! API (sight -> arbiter). Once AW delivers runtime observations uniformly, this
//! direct fetch must be replaced by AW-delivered evidence (sight -> AW -> arbiter).
//! Every direct-fetch site is marked `TEMPORARY direct fetch`.

use std::future::Future;
use std::pin::Pin;

use semantic_arbiter::contract::{
    EvidenceFact, InterruptionSeverity, Provenance, RuntimeInterruptionKind, Scenario,
};
use semantic_arbiter::deadline::Ingress;
use semantic_arbiter::evidence::{
    EvidenceSource, EvidenceSourceDescriptor, EvidenceSourceError, EvidenceSourceOutput,
    SourceEvidence,
};
use serde_json::json;
use tokio::time::Instant;

/// Neutral registry identity; named for the facts, not bound to any observer.
pub(crate) const SOURCE_ID: &str = "runtime-observation";
const VALID_FOR_MS: u64 = 30_000;
const TIMEOUT_MS: u64 = 5_000;
const MAX_ITEMS: usize = 8;
const MAX_BYTES: usize = 8 * 1_024;
const IDENTITY_DOMAIN: &str = "runtime-observation-evidence";

/// Packages delivered runtime-interruption facts as Diagnosis evidence. The fetch
/// happens in `fetch_interruptions`; this source only binds facts to identities,
/// timestamps and provenance.
pub(crate) struct RuntimeObservationSource {
    descriptor: EvidenceSourceDescriptor,
    facts: Vec<EvidenceFact>,
    ingress: Ingress,
}

impl RuntimeObservationSource {
    pub(crate) fn new(facts: Vec<EvidenceFact>, ingress: Ingress) -> Self {
        Self {
            descriptor: EvidenceSourceDescriptor {
                source_id: SOURCE_ID.into(),
                // Observation reported by an external source, not a local proof.
                provenance: Provenance::SourceReported,
                supported_scenarios: vec![Scenario::Diagnosis],
                max_evidence_items: MAX_ITEMS,
                max_evidence_bytes: MAX_BYTES,
                max_age_ms: VALID_FOR_MS,
                timeout_ms: TIMEOUT_MS,
            },
            facts,
            ingress,
        }
    }
}

impl EvidenceSource for RuntimeObservationSource {
    fn descriptor(&self) -> EvidenceSourceDescriptor {
        self.descriptor.clone()
    }

    fn collect<'a>(
        &'a self,
        request: semantic_arbiter::evidence::EvidenceRequest<'a>,
        _deadline: Instant,
    ) -> Pin<Box<dyn Future<Output = Result<EvidenceSourceOutput, EvidenceSourceError>> + Send + 'a>>
    {
        Box::pin(async move {
            if !request.scenarios.contains(&Scenario::Diagnosis) {
                return Ok(EvidenceSourceOutput {
                    evidence: vec![],
                    gaps: vec![],
                });
            }
            let captured_at_ms = self.ingress.now_ms();
            let mut evidence = Vec::new();
            for (idx, fact) in self.facts.iter().enumerate() {
                let id =
                    crate::mapping::identity(IDENTITY_DOMAIN, &json!([idx, format!("{fact:?}")]))
                        .map_err(|_| EvidenceSourceError::Unavailable)?;
                evidence.push(SourceEvidence {
                    id,
                    captured_at_ms,
                    valid_until_ms: captured_at_ms.saturating_add(VALID_FOR_MS),
                    fact: fact.clone(),
                });
            }
            let gaps = if self.facts.is_empty() {
                vec![Scenario::Diagnosis]
            } else {
                vec![]
            };
            Ok(EvidenceSourceOutput { evidence, gaps })
        })
    }
}

/// Map an observability source's interruption type string to a neutral kind.
/// Categories without a deterministic diagnosis mapping are retained as
/// Unclassified so a real interruption cannot be silently discarded as healthy.
fn map_kind(s: &str) -> RuntimeInterruptionKind {
    match s {
        "dead_loop" => RuntimeInterruptionKind::DeadLoop,
        "agent_crash" => RuntimeInterruptionKind::AgentCrash,
        "llm_error" => RuntimeInterruptionKind::ModelError,
        "context_overflow" => RuntimeInterruptionKind::ContextOverflow,
        "token_limit" => RuntimeInterruptionKind::TokenLimit,
        "sse_truncated" => RuntimeInterruptionKind::StreamTruncated,
        _ => RuntimeInterruptionKind::Unclassified,
    }
}

fn map_severity(s: &str) -> InterruptionSeverity {
    match s {
        "critical" => InterruptionSeverity::Critical,
        "high" => InterruptionSeverity::High,
        "medium" => InterruptionSeverity::Medium,
        _ => InterruptionSeverity::Low,
    }
}

fn encode_path_segment(segment: &str) -> String {
    let mut encoded = String::new();
    for byte in segment.bytes() {
        match byte {
            b'A'..=b'Z' | b'a'..=b'z' | b'0'..=b'9' | b'-' | b'.' | b'_' | b'~' => {
                encoded.push(byte as char);
            }
            _ => encoded.push_str(&format!("%{byte:02X}")),
        }
    }
    encoded
}

/// Fetch runtime interruptions for one native session from the observability source.
///
/// TEMPORARY direct fetch: GET {base}/api/sessions/{session_id}/interruptions and
/// aggregate unresolved occurrences per kind. Returns `Ok(facts)` when the source
/// is reachable (a zero-count DeadLoop fact marks a completed observation with no
/// unresolved interruption in this session); `Err(())` when the source is
/// unreachable or the session identity is unusable, so diagnosis stays
/// Undetermined rather than guessing healthy or inheriting another session.
pub(crate) async fn fetch_interruptions(
    base_url: &str,
    session_id: &str,
) -> Result<Vec<EvidenceFact>, ()> {
    if session_id.trim().is_empty() {
        return Err(());
    }
    let url = format!(
        "{}/api/sessions/{}/interruptions",
        base_url.trim_end_matches('/'),
        encode_path_segment(session_id)
    );
    let value = http_get_json(&url).await.ok_or(())?;
    let items = value.as_array().ok_or(())?;
    // Count unresolved occurrences per kind, retaining the max severity seen.
    let mut counts: std::collections::BTreeMap<
        RuntimeInterruptionKind,
        (u32, InterruptionSeverity),
    > = std::collections::BTreeMap::new();
    for item in items {
        if item
            .get("resolved")
            .and_then(|v| v.as_bool())
            .unwrap_or(false)
        {
            continue;
        }
        let kind = item
            .get("interruption_type")
            .and_then(|v| v.as_str())
            .map(map_kind)
            .unwrap_or(RuntimeInterruptionKind::Unclassified);
        let severity = item
            .get("severity")
            .and_then(|v| v.as_str())
            .map(map_severity)
            .unwrap_or(InterruptionSeverity::Low);
        let entry = counts.entry(kind).or_insert((0, InterruptionSeverity::Low));
        entry.0 += 1;
        if severity_rank(severity) > severity_rank(entry.1) {
            entry.1 = severity;
        }
    }
    let mut facts: Vec<EvidenceFact> = counts
        .into_iter()
        .map(
            |(kind, (count, severity))| EvidenceFact::RuntimeInterruption {
                category: kind,
                severity,
                count,
            },
        )
        .collect();
    if facts.is_empty() {
        // Reachable source, no unresolved interruption in this session: a
        // completed healthy observation.
        facts.push(EvidenceFact::RuntimeInterruption {
            category: RuntimeInterruptionKind::DeadLoop,
            severity: InterruptionSeverity::Low,
            count: 0,
        });
    }
    Ok(facts)
}

fn severity_rank(s: InterruptionSeverity) -> u8 {
    match s {
        InterruptionSeverity::Critical => 3,
        InterruptionSeverity::High => 2,
        InterruptionSeverity::Medium => 1,
        InterruptionSeverity::Low => 0,
    }
}

/// Minimal HTTP/1.1 GET returning a parsed JSON body, over tokio TCP.
///
/// TEMPORARY direct fetch: no extra HTTP dependency; loopback observability API.
async fn http_get_json(url: &str) -> Option<serde_json::Value> {
    let rest = url.trim_start_matches("http://");
    let (host_port, path) = match rest.split_once('/') {
        Some((hp, p)) => (hp.to_string(), format!("/{p}")),
        None => (rest.to_string(), "/".to_string()),
    };
    let mut stream = tokio::time::timeout(
        std::time::Duration::from_millis(2000),
        tokio::net::TcpStream::connect(&host_port),
    )
    .await
    .ok()?
    .ok()?;
    use tokio::io::{AsyncReadExt, AsyncWriteExt};
    let req = format!("GET {path} HTTP/1.1\r\nHost: {host_port}\r\nConnection: close\r\n\r\n");
    stream.write_all(req.as_bytes()).await.ok()?;
    let mut buf = Vec::new();
    stream.read_to_end(&mut buf).await.ok()?;
    let pos = buf.windows(4).position(|w| w == b"\r\n\r\n")?;
    serde_json::from_slice(&buf[pos + 4..]).ok()
}
