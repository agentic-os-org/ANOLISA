use asc_foundation_types::{ResourceId, Revision};
use serde::{Deserialize, Deserializer, Serialize};

/// One stable resource identity.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
pub struct ResourceParams {
    /// Stable resource identity.
    pub id: ResourceId,
}

/// One stable resource identity plus an exact current revision.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
pub struct RevisionParams {
    /// Stable resource identity.
    pub id: ResourceId,
    /// Exact positive revision.
    pub revision: Revision,
}

/// Bounded client-maintained pagination state.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
pub struct ListParams {
    /// Page size in the inclusive range 1..=1000.
    pub limit: u32,
    /// Zero-based client-maintained offset.
    pub offset: u32,
}

impl Default for ListParams {
    fn default() -> Self {
        Self {
            limit: 100,
            offset: 0,
        }
    }
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
struct ListParamsWire {
    #[serde(default = "default_limit")]
    limit: u32,
    #[serde(default)]
    offset: u32,
}

impl<'de> Deserialize<'de> for ListParams {
    fn deserialize<D>(deserializer: D) -> Result<Self, D::Error>
    where
        D: Deserializer<'de>,
    {
        let wire = ListParamsWire::deserialize(deserializer)?;
        if !(1..=1_000).contains(&wire.limit) {
            return Err(serde::de::Error::custom("limit must be between 1 and 1000"));
        }
        Ok(Self {
            limit: wire.limit,
            offset: wire.offset,
        })
    }
}

const fn default_limit() -> u32 {
    100
}

/// One bounded page and its total before pagination.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
pub struct ListResult<T> {
    /// Selected current records.
    pub items: Vec<T>,
    /// Total matching records before pagination.
    pub total: u64,
    /// Zero-based offset (`offset + items.len()`) for resuming when unread
    /// records remain beyond this page.
    ///
    /// Repository queries enforce a per-page byte budget that can truncate a
    /// page short of `limit` even when more matching records exist, so
    /// `items.len() < limit` does not prove end-of-list. Callers should pass
    /// `nextOffset` rather than `offset + limit` on the next request. Typed as
    /// `u64` (matching `total`) to prevent overflow near `u32::MAX`, while
    /// [`ListParams::offset`] remains `u32` for wire compatibility; callers
    /// should decode into `u64` or fail deserialization rather than truncating.
    /// Omitted on the wire when empty or exhausted so final pages remain
    /// byte-identical to pre-cursor payloads.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub next_offset: Option<u64>,
}

/// Computes the next zero-based list offset from the requested `offset`,
/// `returned` item count, and pre-pagination `total`.
///
/// Uses `offset + returned` (mirroring the daemon's observability query
/// pagination) with saturating addition so byte-budget truncation never skips
/// unseen records. Returns `None` when the current page is empty or all
/// records up to `total` have already been covered.
#[must_use]
pub fn next_list_offset(offset: u32, returned: usize, total: u64) -> Option<u64> {
    let returned = u64::try_from(returned).unwrap_or(u64::MAX);
    let next = u64::from(offset).saturating_add(returned);
    (returned > 0 && next < total).then_some(next)
}
