//! Exact JSON documents for the JSON compression domain.
//!
//! `serde_json::Value` stores every number as `i64`, `u64`, or `f64`, so
//! round-tripping a document through it rewrites numeric literals: `1e-400`
//! becomes `0.0`, `18446744073709551617` becomes `1.8446744073709552e19`, and
//! `-0` becomes `-0.0`. The compressor therefore parses into [`ExactValue`],
//! which keeps each number as the validated source token it was scanned from,
//! and serializes through [`write`], which emits that token verbatim.
//!
//! Two properties make this safe where a global `serde_json` feature would not
//! be:
//!
//! * Numbers are retained as data owned by this crate. No `raw_value` or
//!   `arbitrary_precision` feature is enabled, so Cargo feature unification
//!   cannot change how the rest of the workspace parses JSON, and an ordinary
//!   object such as `{"$serde_json::private::RawValue":"123"}` stays an object.
//! * String leaves are still parsed by `serde_json`, so escapes, surrogate
//!   pairs, and control-byte rejection have one source of truth.
//!
//! A literal is retained only when `serde_json` can read it back
//! ([`retainable`]): Stash payloads and compressor output must stay parseable
//! by the rest of the toolchain.

use std::borrow::Cow;
use std::collections::HashMap;
use std::fmt::Write as _;
use std::ops::Range;

use indexmap::IndexMap;
use serde_json::Value;

/// Deepest container nesting this scanner accepts.
///
/// `serde_json` rejects the 128th nested container, so a document it accepts
/// never reaches this bound and a document it rejects never recurses deeper.
/// Bounding the scan here is what keeps adversarial nesting from overflowing
/// the stack before `serde_json` gets to say no.
const MAX_CONTAINER_DEPTH: usize = 127;

/// Object member storage, ordered exactly like `serde_json::Map`.
///
/// `toon-format` turns on `serde_json/preserve_order`, so Cargo feature
/// unification compiles `serde_json` with an `IndexMap`-backed `Map` for every
/// crate in this workspace: compact serialization has always emitted object
/// members in source order. The exact tree uses the same map, so retaining
/// numeric literals cannot quietly reorder objects. The scanner rejects
/// repeated member names because a map would drop an earlier value.
pub(crate) type ExactMap<'a> = IndexMap<String, ExactValue<'a>>;

/// A JSON document whose numeric literals are retained verbatim.
///
/// Derived equality is spelling-sensitive: `1.2500` and `1.25` are different
/// documents even though their decimal values match. Compare numbers by value
/// with [`decimal_value`] when spelling must not matter.
#[derive(Debug, Clone, PartialEq)]
pub(crate) enum ExactValue<'a> {
    /// `null`.
    Null,
    /// `true` or `false`.
    Bool(bool),
    /// A number token copied from the source document.
    Number(&'a str),
    /// A decoded string.
    String(String),
    /// Array items in source order.
    Array(Vec<ExactValue<'a>>),
    /// Object members keyed like `serde_json::Map`.
    Object(ExactMap<'a>),
}

impl<'a> ExactValue<'a> {
    /// Type name used by depth-truncation markers.
    pub(crate) fn type_name(&self) -> &'static str {
        match self {
            Self::Null => "null",
            Self::Bool(_) => "bool",
            Self::Number(_) => "number",
            Self::String(_) => "string",
            Self::Array(_) => "array",
            Self::Object(_) => "object",
        }
    }

    /// String payload, when this is a string.
    pub(crate) fn as_str(&self) -> Option<&str> {
        match self {
            Self::String(value) => Some(value),
            _ => None,
        }
    }

    /// Object members, when this is an object.
    pub(crate) fn as_object(&self) -> Option<&ExactMap<'a>> {
        match self {
            Self::Object(value) => Some(value),
            _ => None,
        }
    }

    /// Whether this is an empty string or container.
    pub(crate) fn is_empty(&self) -> bool {
        match self {
            Self::String(value) => value.is_empty(),
            Self::Array(value) => value.is_empty(),
            Self::Object(value) => value.is_empty(),
            _ => false,
        }
    }

    /// Whether this is empty or null, for record importance signals.
    pub(crate) fn is_empty_or_null(&self) -> bool {
        matches!(self, Self::Null) || self.is_empty()
    }

    /// Whether this is an object or an array.
    pub(crate) fn is_container(&self) -> bool {
        matches!(self, Self::Object(_) | Self::Array(_))
    }

    /// Whether this is an object.
    pub(crate) fn is_object(&self) -> bool {
        matches!(self, Self::Object(_))
    }
}

/// Rejection of a document by [`parse`].
///
/// The caller asks `serde_json` for the authoritative syntax diagnostic.
/// Valid input the scanner cannot represent exactly is passed through.
#[derive(Debug)]
pub(crate) struct ScanRejected;

/// Byte span and decoded content of a string value inside a serialized JSON
/// container (`Object` or `Array`).
#[derive(Debug, Clone, PartialEq, Eq)]
pub(crate) struct StringSlot {
    /// Start byte offset of the opening `"` in the source text.
    pub(crate) start: usize,
    /// End byte offset just past the closing `"` in the source text.
    pub(crate) end: usize,
    /// Unescaped string value, validated by `serde_json` rules.
    pub(crate) decoded: String,
    /// Zero-based container nesting depth inside the serialized document.
    pub(crate) inner_depth: usize,
}

struct SlotRecord {
    active: bool,
    slot: StringSlot,
}

/// Parses one JSON document, retaining every number token verbatim.
///
/// # Errors
///
/// Returns [`ScanRejected`] when the source is not a document this scanner
/// accepts. The caller re-derives the `serde_json` diagnostic.
pub(crate) fn parse(source: &str) -> Result<ExactValue<'_>, ScanRejected> {
    Scanner::new(source).scan()
}

/// Validates a serialized JSON container (`Object` or `Array`) and returns the
/// active string value slots in source order, leaving object keys out.
///
/// When an object repeats a key, slots inside earlier shadowed values are
/// excluded so active slots match the surviving values of `serde_json::Map`.
///
/// # Errors
///
/// Returns [`ScanRejected`] when `source` is not a valid JSON object or array.
pub(crate) fn scan_string_slots(source: &str) -> Result<Vec<StringSlot>, ScanRejected> {
    Scanner::new(source).scan_slots()
}

struct Scanner<'a> {
    text: &'a str,
    bytes: &'a [u8],
    position: usize,
}

impl<'a> Scanner<'a> {
    fn new(text: &'a str) -> Self {
        Self {
            text,
            bytes: text.as_bytes(),
            position: 0,
        }
    }

    fn scan(mut self) -> Result<ExactValue<'a>, ScanRejected> {
        self.skip_whitespace();
        let value = self.value(0)?;
        self.skip_whitespace();
        if self.position == self.bytes.len() {
            Ok(value)
        } else {
            Err(ScanRejected)
        }
    }

    fn peek(&self) -> Option<u8> {
        self.bytes.get(self.position).copied()
    }

    fn skip_whitespace(&mut self) {
        while matches!(self.peek(), Some(b' ' | b'\t' | b'\n' | b'\r')) {
            self.position += 1;
        }
    }

    fn value(&mut self, depth: usize) -> Result<ExactValue<'a>, ScanRejected> {
        match self.peek() {
            Some(b'{') => self.object(depth),
            Some(b'[') => self.array(depth),
            Some(b'"') => Ok(ExactValue::String(self.string()?)),
            Some(b't') => self.keyword(b"true", ExactValue::Bool(true)),
            Some(b'f') => self.keyword(b"false", ExactValue::Bool(false)),
            Some(b'n') => self.keyword(b"null", ExactValue::Null),
            Some(b'-' | b'0'..=b'9') => self.number(),
            _ => Err(ScanRejected),
        }
    }

    fn keyword(
        &mut self,
        word: &[u8],
        value: ExactValue<'a>,
    ) -> Result<ExactValue<'a>, ScanRejected> {
        let end = self.position.checked_add(word.len()).ok_or(ScanRejected)?;
        if self.bytes.get(self.position..end) == Some(word) {
            self.position = end;
            Ok(value)
        } else {
            Err(ScanRejected)
        }
    }

    fn object(&mut self, depth: usize) -> Result<ExactValue<'a>, ScanRejected> {
        if depth == MAX_CONTAINER_DEPTH {
            return Err(ScanRejected);
        }
        self.position += 1;
        let mut members = ExactMap::new();
        self.skip_whitespace();
        if self.peek() == Some(b'}') {
            self.position += 1;
            return Ok(ExactValue::Object(members));
        }
        loop {
            self.skip_whitespace();
            let key = self.string()?;
            self.skip_whitespace();
            if self.peek() != Some(b':') {
                return Err(ScanRejected);
            }
            self.position += 1;
            self.skip_whitespace();
            let value = self.value(depth + 1)?;
            if members.insert(key, value).is_some() {
                return Err(ScanRejected);
            }
            self.skip_whitespace();
            match self.peek() {
                Some(b',') => self.position += 1,
                Some(b'}') => {
                    self.position += 1;
                    return Ok(ExactValue::Object(members));
                }
                _ => return Err(ScanRejected),
            }
        }
    }

    fn array(&mut self, depth: usize) -> Result<ExactValue<'a>, ScanRejected> {
        if depth == MAX_CONTAINER_DEPTH {
            return Err(ScanRejected);
        }
        self.position += 1;
        let mut items = Vec::new();
        self.skip_whitespace();
        if self.peek() == Some(b']') {
            self.position += 1;
            return Ok(ExactValue::Array(items));
        }
        loop {
            self.skip_whitespace();
            items.push(self.value(depth + 1)?);
            self.skip_whitespace();
            match self.peek() {
                Some(b',') => self.position += 1,
                Some(b']') => {
                    self.position += 1;
                    return Ok(ExactValue::Array(items));
                }
                _ => return Err(ScanRejected),
            }
        }
    }

    fn string(&mut self) -> Result<String, ScanRejected> {
        self.string_span_cow()
            .map(|(_, _, decoded)| decoded.into_owned())
    }

    fn string_span(&mut self) -> Result<(usize, usize, String), ScanRejected> {
        self.string_span_cow()
            .map(|(start, end, decoded)| (start, end, decoded.into_owned()))
    }

    fn string_span_cow(&mut self) -> Result<(usize, usize, Cow<'a, str>), ScanRejected> {
        if self.peek() != Some(b'"') {
            return Err(ScanRejected);
        }
        let start = self.position;
        self.position += 1;
        let mut needs_decoding = false;
        loop {
            match self.peek() {
                Some(b'\\') => {
                    needs_decoding = true;
                    self.position += 1;
                    if self.peek().is_none() {
                        return Err(ScanRejected);
                    }
                    self.position += 1;
                }
                Some(b'"') => {
                    self.position += 1;
                    break;
                }
                Some(byte) => {
                    // Raw control bytes are rejected inside strings; hand those
                    // to `serde_json` rather than restating the rule here.
                    needs_decoding |= byte < 0x20;
                    self.position += 1;
                }
                None => return Err(ScanRejected),
            }
        }
        // `serde_json` owns string semantics: escapes, surrogate pairs, and the
        // rejection of raw control bytes. Delegating every escaped leaf keeps
        // this scanner from becoming a second, subtly different source of
        // truth. An unescaped payload needs no decoding, and borrowing it
        // directly keeps object-key duplicate tracking allocation-free; UTF-8
        // continuation bytes are all above ASCII, so the byte scan above only
        // ever stops on a character boundary.
        let end = self.position;
        let raw = self.text.get(start..end).ok_or(ScanRejected)?;
        if needs_decoding {
            let decoded = serde_json::from_str::<String>(raw).map_err(|_| ScanRejected)?;
            return Ok((start, end, Cow::Owned(decoded)));
        }
        Ok((start, end, Cow::Borrowed(&raw[1..raw.len() - 1])))
    }

    fn scan_slots(mut self) -> Result<Vec<StringSlot>, ScanRejected> {
        self.skip_whitespace();
        let mut records = Vec::new();
        match self.peek() {
            Some(b'{') => self.scan_object_slots(0, &mut records)?,
            Some(b'[') => self.scan_array_slots(0, &mut records)?,
            _ => return Err(ScanRejected),
        }
        self.skip_whitespace();
        if self.position != self.bytes.len() {
            return Err(ScanRejected);
        }
        Ok(records
            .into_iter()
            .filter(|record| record.active)
            .map(|record| record.slot)
            .collect())
    }

    fn scan_slot_value(
        &mut self,
        inner_depth: usize,
        records: &mut Vec<SlotRecord>,
    ) -> Result<(), ScanRejected> {
        match self.peek() {
            Some(b'"') => {
                let (start, end, decoded) = self.string_span()?;
                records.push(SlotRecord {
                    active: true,
                    slot: StringSlot {
                        start,
                        end,
                        decoded,
                        inner_depth,
                    },
                });
                Ok(())
            }
            Some(b'{') => self.scan_object_slots(inner_depth + 1, records),
            Some(b'[') => self.scan_array_slots(inner_depth + 1, records),
            Some(b't') => self.keyword(b"true", ExactValue::Bool(true)).map(|_| ()),
            Some(b'f') => self.keyword(b"false", ExactValue::Bool(false)).map(|_| ()),
            Some(b'n') => self.keyword(b"null", ExactValue::Null).map(|_| ()),
            Some(b'-' | b'0'..=b'9') => self.number().map(|_| ()),
            _ => Err(ScanRejected),
        }
    }

    fn scan_object_slots(
        &mut self,
        depth: usize,
        records: &mut Vec<SlotRecord>,
    ) -> Result<(), ScanRejected> {
        if depth == MAX_CONTAINER_DEPTH {
            return Err(ScanRejected);
        }
        self.position += 1;
        self.skip_whitespace();
        if self.peek() == Some(b'}') {
            self.position += 1;
            return Ok(());
        }
        let mut seen_keys: HashMap<Cow<'a, str>, Range<usize>> = HashMap::new();
        loop {
            self.skip_whitespace();
            let (_, _, key) = self.string_span_cow()?;
            self.skip_whitespace();
            if self.peek() != Some(b':') {
                return Err(ScanRejected);
            }
            self.position += 1;
            self.skip_whitespace();
            let before = records.len();
            self.scan_slot_value(depth, records)?;
            if let Some(previous) = seen_keys.insert(key, before..records.len()) {
                for record in &mut records[previous] {
                    record.active = false;
                }
            }
            self.skip_whitespace();
            match self.peek() {
                Some(b',') => self.position += 1,
                Some(b'}') => {
                    self.position += 1;
                    return Ok(());
                }
                _ => return Err(ScanRejected),
            }
        }
    }

    fn scan_array_slots(
        &mut self,
        depth: usize,
        records: &mut Vec<SlotRecord>,
    ) -> Result<(), ScanRejected> {
        if depth == MAX_CONTAINER_DEPTH {
            return Err(ScanRejected);
        }
        self.position += 1;
        self.skip_whitespace();
        if self.peek() == Some(b']') {
            self.position += 1;
            return Ok(());
        }
        loop {
            self.skip_whitespace();
            self.scan_slot_value(depth, records)?;
            self.skip_whitespace();
            match self.peek() {
                Some(b',') => self.position += 1,
                Some(b']') => {
                    self.position += 1;
                    return Ok(());
                }
                _ => return Err(ScanRejected),
            }
        }
    }

    fn number(&mut self) -> Result<ExactValue<'a>, ScanRejected> {
        let start = self.position;
        if self.peek() == Some(b'-') {
            self.position += 1;
        }
        match self.peek() {
            Some(b'0') => self.position += 1,
            Some(b'1'..=b'9') => {
                self.position += 1;
                while matches!(self.peek(), Some(b'0'..=b'9')) {
                    self.position += 1;
                }
            }
            _ => return Err(ScanRejected),
        }
        if self.peek() == Some(b'.') {
            self.position += 1;
            if !matches!(self.peek(), Some(b'0'..=b'9')) {
                return Err(ScanRejected);
            }
            while matches!(self.peek(), Some(b'0'..=b'9')) {
                self.position += 1;
            }
        }
        if matches!(self.peek(), Some(b'e' | b'E')) {
            self.position += 1;
            if matches!(self.peek(), Some(b'+' | b'-')) {
                self.position += 1;
            }
            if !matches!(self.peek(), Some(b'0'..=b'9')) {
                return Err(ScanRejected);
            }
            while matches!(self.peek(), Some(b'0'..=b'9')) {
                self.position += 1;
            }
        }
        let literal = self.text.get(start..self.position).ok_or(ScanRejected)?;
        retainable(literal)
            .then_some(ExactValue::Number(literal))
            .ok_or(ScanRejected)
    }
}

/// Whether a validated number token can be retained without breaking readers.
///
/// `serde_json` rejects a number that leaves the finite `f64` range, so a
/// literal it cannot read must not reach compressor output or a Stash payload:
/// retrieval parses those with `serde_json`. The grammar is already enforced by
/// [`Scanner::number`]; this is the range half of the same acceptance rule.
fn retainable(literal: &str) -> bool {
    literal.parse::<u64>().is_ok()
        || literal.parse::<i64>().is_ok()
        || literal.parse::<f64>().is_ok_and(f64::is_finite)
}

/// Approximate value of a retained literal, for selection statistics only.
///
/// The result is never written to output. `None` means the literal has no
/// finite `f64` approximation and therefore cannot join mean/variance
/// statistics at all; callers decide what that costs, and must not treat the
/// number as ordinary.
pub(crate) fn approximate(literal: &str) -> Option<f64> {
    literal
        .parse::<f64>()
        .ok()
        .filter(|value| value.is_finite())
}

/// Exact decimal value of a JSON number token.
///
/// Compared without floating-point conversion, so equivalent spellings (`1e3`,
/// `1000.0`) share a sign, zero-stripped coefficient, and exponent, while
/// values that differ beyond `f64` precision stay distinct. Negative zero keeps
/// its sign and is therefore never equal to `0`.
pub(crate) fn decimal_value(literal: &str) -> Option<(bool, String, i64)> {
    let (negative, literal) = match literal.strip_prefix('-') {
        Some(literal) => (true, literal),
        None => (false, literal),
    };
    let (mantissa, exponent) = match literal.split_once(['e', 'E']) {
        Some((mantissa, exponent)) => (mantissa, exponent.parse::<i64>().ok()?),
        None => (literal, 0),
    };
    let fractional = mantissa
        .split_once('.')
        .map_or(0, |(_, fractional)| fractional.len());
    let digits: String = mantissa.chars().filter(char::is_ascii_digit).collect();
    let digits = digits.trim_start_matches('0');
    if digits.is_empty() {
        return Some((negative, String::new(), 0));
    }
    let coefficient = digits.trim_end_matches('0');
    let trailing = i64::try_from(digits.len() - coefficient.len()).ok()?;
    let exponent = exponent
        .checked_sub(i64::try_from(fractional).ok()?)?
        .checked_add(trailing)?;
    Some((negative, coefficient.to_owned(), exponent))
}

/// Writes `value` as compact JSON, emitting every number token verbatim.
///
/// String escaping matches `serde_json`'s serializer, so a document whose
/// numbers `serde_json` already reproduces exactly serializes byte for byte the
/// same way it did before numbers were retained.
pub(crate) fn write(value: &ExactValue<'_>, output: &mut String) {
    write_value(value, output, false);
}

/// Writes `value` as compact JSON into a new string.
pub(crate) fn write_to_string(value: &ExactValue<'_>) -> String {
    let mut output = String::new();
    write(value, &mut output);
    output
}

/// Writes a slice of items as a compact JSON array into a new string.
///
/// Used for Stash payloads, which must carry the same exact numbers as the
/// document they came from.
pub(crate) fn write_array_to_string(items: &[ExactValue<'_>]) -> String {
    let mut output = String::with_capacity(items.len() * 32 + 2);
    output.push('[');
    for (offset, item) in items.iter().enumerate() {
        if offset > 0 {
            output.push(',');
        }
        write_value(item, &mut output, false);
    }
    output.push(']');
    output
}

/// Writes `value` as a record-deduplication key.
///
/// Structurally identical to [`write`] except that numbers are normalized to
/// their exact decimal value, so two records differing only in numeric spelling
/// (`{"v":1.2500}` and `{"v":1.25}`) are recognized as duplicates and only the
/// first is kept as a sample. The retained record still carries its own
/// spelling; normalization exists only inside the key.
pub(crate) fn write_dedup_key(value: &ExactValue<'_>, output: &mut String) {
    write_value(value, output, true);
}

fn write_value(value: &ExactValue<'_>, output: &mut String, canonical_numbers: bool) {
    match value {
        ExactValue::Null => output.push_str("null"),
        ExactValue::Bool(true) => output.push_str("true"),
        ExactValue::Bool(false) => output.push_str("false"),
        ExactValue::Number(literal) => {
            if canonical_numbers {
                write_canonical_number(literal, output);
            } else {
                output.push_str(literal);
            }
        }
        ExactValue::String(value) => write_string(value, output),
        ExactValue::Array(items) => {
            output.push('[');
            for (offset, item) in items.iter().enumerate() {
                if offset > 0 {
                    output.push(',');
                }
                write_value(item, output, canonical_numbers);
            }
            output.push(']');
        }
        ExactValue::Object(members) => {
            output.push('{');
            for (offset, (key, member)) in members.iter().enumerate() {
                if offset > 0 {
                    output.push(',');
                }
                write_string(key, output);
                output.push(':');
                write_value(member, output, canonical_numbers);
            }
            output.push('}');
        }
    }
}

fn write_canonical_number(literal: &str, output: &mut String) {
    match decimal_value(literal) {
        Some((negative, coefficient, exponent)) => {
            if negative {
                output.push('-');
            }
            if coefficient.is_empty() {
                output.push('0');
            } else {
                output.push_str(&coefficient);
            }
            output.push('e');
            let _ = write!(output, "{exponent}");
        }
        // Every retained literal has a decimal value. Should one ever not,
        // fall back to its spelling rather than collapse two distinct numbers
        // into a single deduplication key.
        None => output.push_str(literal),
    }
}

/// Bytes that cannot be copied into a JSON string verbatim.
const NEEDS_ESCAPE: [bool; 256] = {
    let mut table = [false; 256];
    table[b'"' as usize] = true;
    table[b'\\' as usize] = true;
    let mut control = 0;
    while control < 0x20 {
        table[control] = true;
        control += 1;
    }
    table
};

/// Escapes a string exactly the way `serde_json`'s serializer does: `"` and `\`
/// short-escaped, the five named control characters short-escaped, remaining
/// control characters as lowercase `\u00xx`, and everything else raw UTF-8.
/// Escaped bytes are rare, so runs between them are copied in one piece.
fn write_string(value: &str, output: &mut String) {
    output.push('"');
    let bytes = value.as_bytes();
    let mut flushed = 0;
    while let Some(offset) = bytes[flushed..]
        .iter()
        .position(|byte| NEEDS_ESCAPE[*byte as usize])
    {
        let index = flushed + offset;
        output.push_str(&value[flushed..index]);
        match bytes[index] {
            b'"' => output.push_str("\\\""),
            b'\\' => output.push_str("\\\\"),
            0x08 => output.push_str("\\b"),
            b'\t' => output.push_str("\\t"),
            b'\n' => output.push_str("\\n"),
            0x0c => output.push_str("\\f"),
            b'\r' => output.push_str("\\r"),
            byte => {
                let _ = write!(output, "\\u{byte:04x}");
            }
        }
        flushed = index + 1;
    }
    output.push_str(&value[flushed..]);
    output.push('"');
}

/// Encodes `value` as a canonical RFC 8259 JSON string literal (`"..."`)
/// without cloning `value` into an intermediate [`ExactValue::String`].
pub(crate) fn encode_string_literal(value: &str) -> String {
    let mut output = String::with_capacity(value.len() + 2);
    write_string(value, &mut output);
    output
}

/// Exact Unicode scalar count of `encode_string_literal(value)`, computed
/// without allocating.
pub(crate) fn encoded_string_char_len(value: &str) -> usize {
    2 + value
        .chars()
        .map(|ch| match ch {
            '"' | '\\' | '\x08' | '\t' | '\n' | '\x0c' | '\r' => 2,
            c if (c as u32) < 0x20 => 6,
            _ => 1,
        })
        .sum::<usize>()
}

/// Reports whether `raw_literal` (including outer quotes) matches the exact
/// canonical RFC 8259 escaping emitted by [`write_string`] for `decoded`,
/// without allocating or cloning.
pub(crate) fn is_canonical_string_literal(raw_literal: &str, decoded: &str) -> bool {
    let raw = raw_literal.as_bytes();
    if raw.len() < 2 || raw[0] != b'"' || raw[raw.len() - 1] != b'"' {
        return false;
    }
    let inner = &raw[1..raw.len() - 1];
    let bytes = decoded.as_bytes();
    if !bytes.iter().any(|&b| b == b'"' || b == b'\\' || b < 0x20) {
        return inner == bytes;
    }
    let mut cursor = 0usize;
    for &byte in bytes {
        let expected: &[u8] = match byte {
            b'"' => b"\\\"",
            b'\\' => b"\\\\",
            0x08 => b"\\b",
            b'\t' => b"\\t",
            b'\n' => b"\\n",
            0x0c => b"\\f",
            b'\r' => b"\\r",
            b if b < 0x20 => {
                const HEX: &[u8; 16] = b"0123456789abcdef";
                let seq = [
                    b'\\',
                    b'u',
                    b'0',
                    b'0',
                    HEX[(b >> 4) as usize],
                    HEX[(b & 0x0f) as usize],
                ];
                if !inner[cursor..].starts_with(&seq) {
                    return false;
                }
                cursor += 6;
                continue;
            }
            _ => {
                if inner.get(cursor).copied() != Some(byte) {
                    return false;
                }
                cursor += 1;
                continue;
            }
        };
        if !inner[cursor..].starts_with(expected) {
            return false;
        }
        cursor += expected.len();
    }
    cursor == inner.len()
}

/// Approximates a document as `serde_json::Value` for TOON encoding.
///
/// Numbers can lose precision here. The direct TOON route checks the input
/// before using this conversion. The PostTool route uses [`matches_exact`]
/// to verify the decoded candidate against its source document.
pub(crate) fn to_serde_value(value: &ExactValue<'_>) -> Option<Value> {
    Some(match value {
        ExactValue::Null => Value::Null,
        ExactValue::Bool(flag) => Value::Bool(*flag),
        ExactValue::Number(literal) => Value::Number(serde_json::from_str(literal).ok()?),
        ExactValue::String(text) => Value::String(text.clone()),
        ExactValue::Array(items) => Value::Array(
            items
                .iter()
                .map(to_serde_value)
                .collect::<Option<Vec<_>>>()?,
        ),
        ExactValue::Object(members) => {
            let mut object = serde_json::Map::new();
            for (key, member) in members {
                object.insert(key.clone(), to_serde_value(member)?);
            }
            Value::Object(object)
        }
    })
}

/// Whether a decoded candidate retains the exact document it was encoded from.
///
/// Structure, string content, and numeric type must all match. Numbers are
/// compared by exact decimal value rather than by `f64`, because two
/// already-rounded `serde_json` trees agree on `1.234567890123456789` and
/// `1.2345678901234567` while the literals do not.
///
/// Spelling policy: an equivalent spelling may be normalized (`1.2500` may come
/// back as `1.25`, `1e3` may come back as `1000.0`) as long as the decimal
/// value and the integer/float class are unchanged. Negative zero must keep its
/// sign, so a candidate that reads `-0` back as `0` is rejected.
pub(crate) fn matches_exact(candidate: &Value, expected: &ExactValue<'_>) -> bool {
    match (candidate, expected) {
        (Value::Null, ExactValue::Null) => true,
        (Value::Bool(candidate), ExactValue::Bool(expected)) => candidate == expected,
        (Value::Number(candidate), ExactValue::Number(expected)) => {
            number_matches(candidate, expected)
        }
        (Value::String(candidate), ExactValue::String(expected)) => candidate == expected,
        (Value::Array(candidate), ExactValue::Array(expected)) => {
            candidate.len() == expected.len()
                && candidate
                    .iter()
                    .zip(expected)
                    .all(|(item, expected)| matches_exact(item, expected))
        }
        (Value::Object(candidate), ExactValue::Object(expected)) => {
            candidate.len() == expected.len()
                && expected.iter().all(|(key, member)| {
                    candidate
                        .get(key)
                        .is_some_and(|value| matches_exact(value, member))
                })
        }
        _ => false,
    }
}

/// Reports whether `candidate` preserves both the exact decimal value and
/// the integer/float class of the validated JSON number literal `expected`.
///
/// Out-of-range integer literals such as `10^39` or `18446744073709552000`
/// are coerced to `f64` by `serde_json` and can format back with the same
/// exact decimal value (`1e39`, `1.8446744073709552e19`), so deriving the
/// expected class from a lossy `serde_json` parse would accept the lost
/// integer type. Inspecting the source literal directly avoids that coercion
/// while keeping `-0` in the float class `serde_json` uses for negative zero.
pub(crate) fn number_matches(candidate: &serde_json::Number, expected: &str) -> bool {
    let Some(candidate_value) = decimal_value(&candidate.to_string()) else {
        return false;
    };
    let Some(expected_value) = decimal_value(expected) else {
        return false;
    };
    is_integer(candidate) == expects_integer(expected) && candidate_value == expected_value
}

// Coupled to `serde_json`'s default (non-`arbitrary_precision`) number model:
// if the workspace ever enables `arbitrary_precision`, revisit this predicate
// together with `is_integer`.
fn expects_integer(literal: &str) -> bool {
    !literal.contains(['.', 'e', 'E']) && literal != "-0"
}

fn is_integer(number: &serde_json::Number) -> bool {
    number.is_i64() || number.is_u64()
}

#[cfg(test)]
mod tests;
