//! ISO-8601 timestamp normalization.
//!
//! For ordinary timestamps, byte-level output compatibility with the retired
//! v1 Python writer is retained: the same event written by v1 and v2 produced
//! identical `timestamp` strings, so this module reproduces
//! `datetime.isoformat()` formatting rules rather than using `chrono`'s RFC
//! 3339 helpers. V2-only support for published positive leap seconds (`:60`)
//! is layered on top: Python could not represent them, so they are a deliberate
//! extension of the V2 contract, not a v1 compatibility surface.

use chrono::{
    DateTime, Datelike, FixedOffset, Local, NaiveDate, NaiveDateTime, NaiveTime, SecondsFormat,
    TimeZone, Timelike, Utc,
};

use crate::error::TimestampError;

/// How to interpret a timestamp that carries no UTC offset.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum NaivePolicy {
    /// Interpret as local wall-clock time (v1 default for user-facing input).
    Local,
    /// Interpret as UTC.
    Utc,
    /// Refuse to guess; used at repository boundaries.
    Reject,
}

/// Formats a UTC instant exactly as Python's `datetime.isoformat()` does.
///
/// Python omits the fractional part entirely when `microsecond == 0` and
/// otherwise prints exactly six digits. `chrono`'s `SecondsFormat::Micros`
/// always prints six, and `AutoSi` may print three, so neither matches on its
/// own. A leap second (nanoseconds `>= 1_000_000_000`) prints as `:60`, with a
/// fraction only when its own sub-second is non-zero, so a whole leap second
/// renders as `:60` and a fractional one as `:60.500000`.
#[must_use]
pub fn format_utc_iso(value: DateTime<Utc>) -> String {
    let nanos = value.timestamp_subsec_nanos();
    let has_fraction = if nanos >= 1_000_000_000 {
        !nanos.is_multiple_of(1_000_000_000)
    } else {
        value.timestamp_subsec_micros() != 0
    };
    let format = if has_fraction {
        SecondsFormat::Micros
    } else {
        SecondsFormat::Secs
    };
    value.to_rfc3339_opts(format, false)
}

/// Returns the current time formatted like v1's `_now_iso()`.
#[must_use]
pub fn now_iso() -> String {
    format_utc_iso(Utc::now())
}

/// UTC days that end with a published positive leap second (`23:59:60`).
///
/// This is the complete IERS list through 2016-12-31; no positive leap second
/// has been announced since. A `:60` on any other day is not a leap second and
/// is rejected, matching RFC 3339's instruction to validate second 60 against a
/// leap-second table rather than accepting it on every date.
const LEAP_SECOND_DATES: &[(i32, u32, u32)] = &[
    (1972, 6, 30),
    (1972, 12, 31),
    (1973, 12, 31),
    (1974, 12, 31),
    (1975, 12, 31),
    (1976, 12, 31),
    (1977, 12, 31),
    (1978, 12, 31),
    (1979, 12, 31),
    (1981, 6, 30),
    (1982, 6, 30),
    (1983, 6, 30),
    (1985, 6, 30),
    (1987, 12, 31),
    (1989, 12, 31),
    (1990, 12, 31),
    (1992, 6, 30),
    (1993, 6, 30),
    (1994, 6, 30),
    (1995, 12, 31),
    (1997, 6, 30),
    (1998, 12, 31),
    (2005, 12, 31),
    (2008, 12, 31),
    (2012, 6, 30),
    (2015, 6, 30),
    (2016, 12, 31),
];

/// Returns whether `date` is a UTC day that ends with a published positive leap
/// second.
#[must_use]
pub fn is_published_leap_date(date: NaiveDate) -> bool {
    let key = (date.year(), date.month(), date.day());
    LEAP_SECOND_DATES.contains(&key)
}

/// Returns whether `utc` is the `:59` base second of a real leap second, i.e.
/// `23:59:59` UTC of a published leap day.
///
/// Callers build a `:60` value from its `:59` base; this confirms the base is a
/// genuine leap base so that `:60` on an ordinary date is rejected rather than
/// folded onto an adjacent second.
#[must_use]
pub fn is_leap_second_base(utc: DateTime<Utc>) -> bool {
    let time = utc.time();
    time.hour() == 23
        && time.minute() == 59
        && time.second() == 59
        && time.nanosecond() == 0
        && is_published_leap_date(utc.date_naive())
}

/// Smallest rank a leap second can take inside its index epoch.
///
/// Ordinary instants occupy `0..=999_999` (their microsecond of second), so the
/// whole leap-second group sorts after the final ordinary microsecond while
/// sharing its coarse index epoch.
pub const LEAP_RANK_BASE: i64 = 1_000_000;

/// Maps a leap second to the coarse query index epoch it shares with `23:59:59.999999`.
///
/// POSIX `time_t` has no slot for the extra second, so both obvious encodings
/// merge a leap record with a neighbour: `DateTime::timestamp()` returns the
/// preceding `:59` second (collides with `:59`), and
/// `timestamp_micros() / 1e6` returns the following midnight (collides with
/// `00:00:00`). V2 uses neither. Every leap second of a UTC day is indexed on
/// the final microsecond of the `:59` second, so it can never round past
/// midnight, never crowd out an ordinary instant, and shares one bucket with
/// that final microsecond. The authoritative instant (`:60` and its supported
/// fraction) is kept verbatim in the stored timestamp; ordering inside the
/// shared bucket is decided by [`leap_rank`].
#[must_use]
pub fn leap_index_epoch(base_second: i64) -> f64 {
    #[allow(clippy::cast_precision_loss)] // Epoch seconds fit f64 exactly well past year 3000.
    let base = base_second as f64;
    base + 999_999.0 / 1_000_000.0
}

/// Returns the within-bucket rank of a leap second's supported fraction.
///
/// Leap ranks start at [`LEAP_RANK_BASE`] and advance one step per microsecond,
/// matching the precision every writer stores; sub-microsecond input is
/// truncated exactly like the stored timestamp.
#[must_use]
pub fn leap_rank(leap_nanos: u32) -> i64 {
    LEAP_RANK_BASE + i64::from(leap_nanos / 1_000)
}

/// Returns the within-bucket rank of an ordinary instant's microsecond field.
#[must_use]
pub fn micro_rank(micros: u32) -> i64 {
    i64::from(micros)
}

/// Maps a within-second nanosecond value to a query bound's rank.
///
/// Stored records keep microseconds, so a sub-microsecond remainder has no
/// slot in the stored rank. A query bound rounds the rank up instead of
/// truncating: with an inclusive lower and exclusive upper bound, a bound
/// `...123456900` must exclude stored `.123456` at the start and keep it at the
/// end. The epoch stays on the floored microsecond, so only the rank moves.
fn rounded_rank(nanos_in_second: u32) -> i64 {
    let micros = nanos_in_second / 1_000;
    i64::from(micros) + i64::from(!nanos_in_second.is_multiple_of(1_000))
}

fn index_of_utc_parts(seconds: i64, nanos_in_second: u32) -> (f64, i64) {
    if nanos_in_second >= 1_000_000_000 {
        return (
            leap_index_epoch(seconds),
            LEAP_RANK_BASE + rounded_rank(nanos_in_second - 1_000_000_000),
        );
    }
    let micros = nanos_in_second / 1_000;
    #[allow(clippy::cast_precision_loss)] // Epoch seconds fit f64 exactly well past year 3000.
    let epoch = seconds as f64 + f64::from(micros) / 1_000_000.0;
    (epoch, rounded_rank(nanos_in_second))
}

/// Parses a timezone-aware observation, preserving the supplied UTC offset.
///
/// Unlike [`parse_iso`], this accepts the observation wire spellings (including
/// an underscore separator) and never infers a timezone or a Unix epoch unit.
///
/// # Errors
///
/// Returns [`TimestampError::MissingTimezone`] for a naive datetime and
/// [`TimestampError::InvalidFormat`] for an invalid date or unpublished leap second.
pub fn parse_iso_with_offset(
    value: &str,
    field_name: &str,
) -> Result<DateTime<FixedOffset>, TimestampError> {
    let invalid = || TimestampError::InvalidFormat {
        field: field_name.to_owned(),
        value: value.to_owned(),
    };
    let parsed = if let Ok(parsed) = DateTime::parse_from_rfc3339(value) {
        parsed
    } else {
        // Preserve the existing offset-bearing variants without accepting epoch strings.
        let normalized = value.replace('_', "T").replace(',', ".");
        let parsed = [
            "%Y-%m-%dT%H:%M:%S%.f%#z",
            "%Y-%m-%d %H:%M:%S%.f%#z",
            "%Y-%m-%dT%H:%M%#z",
            "%Y-%m-%d %H:%M%#z",
        ]
        .into_iter()
        .find_map(|pattern| DateTime::parse_from_str(&normalized, pattern).ok());
        match parsed {
            Some(parsed) => parsed,
            None if ["%Y-%m-%dT%H:%M:%S%.f", "%Y-%m-%d %H:%M:%S%.f"]
                .into_iter()
                .any(|pattern| NaiveDateTime::parse_from_str(value, pattern).is_ok()) =>
            {
                return Err(TimestampError::MissingTimezone {
                    field: field_name.to_owned(),
                });
            }
            None => return Err(invalid()),
        }
    };
    if parsed.timestamp_subsec_nanos() >= 1_000_000_000
        && !DateTime::<Utc>::from_timestamp(parsed.timestamp(), 0).is_some_and(is_leap_second_base)
    {
        return Err(invalid());
    }
    Ok(parsed)
}

/// Parses the Issue #7902 compatibility subset of v1's
/// `datetime.fromisoformat` (Python 3.11) spellings.
///
/// Supported: RFC 3339 timestamps (including the lowercase `t` and `z`
/// separators the previous fast path accepted), a bare date resolving to
/// midnight (extended `2026-01-02` or basic `20260102`), the space date-time
/// separator, second omission, compact (`+0800`) and hours-only (`+08`)
/// offsets, a comma fractional separator, and the basic `20260102T030405`
/// layout. Components must use the exact widths Python requires and input must
/// be ASCII. The wider grammar Python also accepts (week dates, hour-only
/// times, offset seconds, arbitrary separators) stays out of scope and is
/// rejected rather than guessed at. A `:60` second is accepted only as a real
/// positive leap second: after offset conversion it must land on `23:59:59`
/// UTC of a published leap day (see [`is_published_leap_date`]). `:60` on an
/// ordinary date is still rejected, so V2 supports legal leap seconds natively
/// without admitting arbitrary `:60` spellings. A UTC result outside Python's
/// year range (`1..=9999`) is still rejected.
///
/// # Errors
///
/// Returns [`TimestampError::InvalidFormat`] when the value is not a supported
/// spelling, and [`TimestampError::MissingTimezone`] when it lacks an offset
/// and *naive* is [`NaivePolicy::Reject`].
pub fn parse_iso(
    value: &str,
    field_name: &str,
    naive: NaivePolicy,
) -> Result<DateTime<Utc>, TimestampError> {
    parse_iso_in_zone(value, field_name, naive, &Local)
}

fn parse_iso_in_zone<Tz: TimeZone>(
    value: &str,
    field_name: &str,
    naive: NaivePolicy,
    local_zone: &Tz,
) -> Result<DateTime<Utc>, TimestampError> {
    let normalized = normalize_wire_form(value);
    let form = parse_v1_form(&normalized).ok_or_else(|| TimestampError::InvalidFormat {
        field: field_name.to_owned(),
        value: value.to_owned(),
    })?;

    let utc = if let Some(offset_seconds) = form.offset {
        let zone =
            FixedOffset::east_opt(offset_seconds).ok_or_else(|| TimestampError::InvalidFormat {
                field: field_name.to_owned(),
                value: value.to_owned(),
            })?;
        zone.from_local_datetime(&form.naive)
            .single()
            .map(|local| local.with_timezone(&Utc))
            .ok_or_else(|| TimestampError::InvalidFormat {
                field: field_name.to_owned(),
                value: value.to_owned(),
            })?
    } else {
        match naive {
            NaivePolicy::Local => resolve_local(local_zone, &form.naive, field_name)?,
            NaivePolicy::Utc => Utc.from_utc_datetime(&form.naive),
            NaivePolicy::Reject => {
                return Err(TimestampError::MissingTimezone {
                    field: field_name.to_owned(),
                });
            }
        }
    };

    let Some(leap_nanos) = form.leap_nanos else {
        return ensure_v1_range(utc, field_name, value);
    };
    // `:60` is only a leap second when its `:59` base really is the last second
    // of a published leap day in UTC. Anything else is rejected rather than
    // folded onto an adjacent second.
    if !is_leap_second_base(utc) {
        return Err(TimestampError::InvalidFormat {
            field: field_name.to_owned(),
            value: value.to_owned(),
        });
    }
    let leap = utc
        .naive_utc()
        .with_nanosecond(1_000_000_000 + leap_nanos)
        .ok_or_else(|| TimestampError::InvalidFormat {
            field: field_name.to_owned(),
            value: value.to_owned(),
        })?;
    ensure_v1_range(Utc.from_utc_datetime(&leap), field_name, value)
}

/// Normalizes an ISO timestamp to a UTC-aware ISO string.
///
/// # Errors
///
/// Propagates [`parse_iso`] failures.
pub fn normalize_iso_to_utc_iso(
    value: &str,
    field_name: &str,
    naive: NaivePolicy,
) -> Result<String, TimestampError> {
    Ok(format_utc_iso(parse_iso(value, field_name, naive)?))
}

/// Converts a UTC-normalized ISO timestamp to its query index.
///
/// Stricter than user-facing parsing on purpose: callers must normalize before
/// crossing the repository boundary, mirroring v1 `utc_iso_to_epoch`. Like v1,
/// the valid offset-bearing spellings `fromisoformat` accepts (compact, hours
/// only, space separated) parse here before the UTC check rejects them. A real
/// leap second (`:60` on a published leap day, at `23:59:59` UTC) converts to
/// the shared [`leap_index_epoch`] bucket plus its leap rank; every other
/// value converts to its microsecond epoch plus its microsecond rank. A
/// sub-microsecond nanosecond remainder rounds the rank up while the epoch
/// keeps the floored microsecond, matching the membership rule for query
/// bounds described in the observability query contract. Equality of the
/// returned epochs therefore ties inside one stored precision bucket, and the
/// ranks break the tie the way stored records do.
///
/// # Errors
///
/// Returns [`TimestampError::MissingTimezone`] for offset-less input,
/// [`TimestampError::NotUtc`] when the offset is not zero,
/// [`TimestampError::InvalidFormat`] for unparsable input or a `:60` that is not
/// a real leap second.
pub fn utc_iso_to_epoch_and_rank(
    value: &str,
    field_name: &str,
) -> Result<(f64, i64), TimestampError> {
    let normalized = normalize_wire_form(value);
    let Some(form) = parse_v1_form(&normalized) else {
        return Err(TimestampError::InvalidFormat {
            field: field_name.to_owned(),
            value: value.to_owned(),
        });
    };
    let Some(offset_seconds) = form.offset else {
        return Err(TimestampError::MissingTimezone {
            field: field_name.to_owned(),
        });
    };

    if offset_seconds != 0 {
        return Err(TimestampError::NotUtc {
            field: field_name.to_owned(),
        });
    }

    let utc = Utc.from_utc_datetime(&form.naive);
    if let Some(leap_nanos) = form.leap_nanos {
        if !is_leap_second_base(utc) {
            return Err(TimestampError::InvalidFormat {
                field: field_name.to_owned(),
                value: value.to_owned(),
            });
        }
        return Ok(index_of_utc_parts(
            utc.timestamp(),
            1_000_000_000 + leap_nanos,
        ));
    }
    Ok(index_of_utc_parts(
        utc.timestamp(),
        utc.timestamp_subsec_nanos(),
    ))
}

/// Converts a user-facing ISO timestamp to its query index without losing
/// sub-microsecond precision.
///
/// User-facing query bounds accept the full [`parse_iso`] grammar (offsets,
/// naive local time, leap seconds), and their nanosecond remainder must reach
/// the rank rounding described in [`utc_iso_to_epoch_and_rank`]. Normalizing
/// to a formatted UTC string first would truncate that remainder, so parsing
/// and indexing happen directly from the typed instant.
///
/// # Errors
///
/// Propagates [`parse_iso`] failures.
pub fn iso_to_epoch_and_rank(
    value: &str,
    field_name: &str,
    naive: NaivePolicy,
) -> Result<(f64, i64), TimestampError> {
    let utc = parse_iso(value, field_name, naive)?;
    Ok(index_of_utc_parts(
        utc.timestamp(),
        utc.timestamp_subsec_nanos(),
    ))
}

/// Converts a UTC-normalized ISO timestamp to its query index epoch.
///
/// A thin wrapper over [`utc_iso_to_epoch_and_rank`] for callers that only need
/// the coarse ordering value.
///
/// # Errors
///
/// Propagates [`utc_iso_to_epoch_and_rank`] failures.
pub fn utc_iso_to_epoch(value: &str, field_name: &str) -> Result<f64, TimestampError> {
    utc_iso_to_epoch_and_rank(value, field_name).map(|(epoch, _)| epoch)
}

/// Returns the query ordering key `(effective_epoch, rank)` for stored text.
///
/// Stored timestamps are canonical and may carry a non-UTC offset (the
/// observability writer preserves the wire offset), so this normalizes before
/// deriving the index. A leap second maps onto its shared bucket plus leap
/// rank, which makes readers agree on one index space regardless of whether the
/// row was written with the bucket or the earlier `timestamp_micros()/1e6`
/// encoding.
///
/// # Errors
///
/// Propagates [`TimestampError`] for text outside the supported canonical form.
pub fn stored_order_key(value: &str, field_name: &str) -> Result<(f64, i64), TimestampError> {
    let normalized = normalize_iso_to_utc_iso(value, field_name, NaivePolicy::Reject)?;
    utc_iso_to_epoch_and_rank(&normalized, field_name)
}

/// Returns the POSIX microsecond projection for stored text.
///
/// POSIX has no slot for a leap second; V2 projects `:60[.f]` onto the instant
/// that begins at the following second, `(base + 1) * 1e6 + f`. Differences
/// within that projection behave like durations but are not continuous
/// leap-aware elapsed time: a leap `.f` and the following second's `.f` share
/// one value, so an interval spanning midnight can lose the leap second. The
/// following midnight shares a whole leap second's value outright;
/// [`stored_order_key`] decides their order. These values never replace the
/// ordering key [`leap_index_epoch`]/[`leap_rank`] used by the indexes.
///
/// # Errors
///
/// Propagates [`TimestampError`] for text outside the supported canonical form.
pub fn stored_timestamp_micros(value: &str, field_name: &str) -> Result<i64, TimestampError> {
    let (epoch, rank) = stored_order_key(value, field_name)?;
    #[allow(clippy::cast_possible_truncation)] // Bounded by the supported year range.
    let micros = if rank >= LEAP_RANK_BASE {
        let base = epoch.floor();
        (base + 1.0) as i64 * 1_000_000 + (rank - LEAP_RANK_BASE)
    } else {
        (epoch * 1_000_000.0).round() as i64
    };
    Ok(micros)
}

/// Converts epoch seconds to a UTC-aware ISO timestamp (v1 `epoch_to_utc_iso`).
///
/// # Errors
///
/// Returns [`TimestampError::InvalidEpoch`] when the value is not representable.
pub fn epoch_to_utc_iso(epoch: f64) -> Result<String, TimestampError> {
    // Largest magnitude that survives the f64 -> i64 conversion below; using a
    // literal avoids an `i64 as f64` cast that would itself lose precision.
    const MICROS_LIMIT: f64 = 9.223_372_036_854_775e18;

    let micros = (epoch * 1_000_000.0).round();
    if !micros.is_finite() || micros.abs() > MICROS_LIMIT {
        return Err(TimestampError::InvalidEpoch { epoch });
    }

    #[allow(clippy::cast_possible_truncation)] // Range-checked immediately above.
    let micros_i64 = micros as i64;
    DateTime::from_timestamp_micros(micros_i64)
        .map(format_utc_iso)
        .ok_or(TimestampError::InvalidEpoch { epoch })
}

fn resolve_local<Tz: TimeZone>(
    zone: &Tz,
    value: &NaiveDateTime,
    field_name: &str,
) -> Result<DateTime<Utc>, TimestampError> {
    // `astimezone()` on a naive datetime resolves ambiguity toward the first
    // (earlier) offset, which matches `earliest()` here.
    zone.from_local_datetime(value)
        .earliest()
        .map(|local| local.with_timezone(&Utc))
        .ok_or_else(|| TimestampError::InvalidFormat {
            field: field_name.to_owned(),
            value: value.to_string(),
        })
}

/// Rejects a UTC result outside Python's `datetime` range (years `1..=9999`).
///
/// v1 raises when `astimezone(timezone.utc)` overflows, so an offset-bearing
/// input near either bound can fail even though its own year is valid. Rows
/// written by an earlier v2 build (canonical UTC year-zero strings) stay
/// readable because the repository reader returns stored timestamps without
/// re-parsing them; rejecting here keeps new normalizations from producing a
/// value the repository boundary would refuse, without dropping old rows.
fn ensure_v1_range(
    value: DateTime<Utc>,
    field_name: &str,
    original: &str,
) -> Result<DateTime<Utc>, TimestampError> {
    if (1..=9999).contains(&value.year()) {
        return Ok(value);
    }
    Err(TimestampError::InvalidFormat {
        field: field_name.to_owned(),
        value: original.to_owned(),
    })
}

/// Parses the strict Issue #7902 compatibility subset accepted by [`parse_iso`].
///
/// Returns the naive wall-clock time and, when the value carries an offset, the
/// offset in seconds east of UTC. `None` means the value is not a supported
/// spelling.
///
/// Chrono's numeric format items treat their width as a maximum, not an exact
/// length, so feeding the value to permissive patterns would also accept
/// malformed forms such as a seven-digit basic date (`2026012T030405Z`), a
/// five-digit basic time (`20260102T03045Z`), or a dangling offset colon
/// (`+00:`). Validating widths and offsets lexically here keeps the
/// malformed-input contract unchanged before any chrono parsing happens.
///
/// The lexer slices `str` at fixed byte offsets, so it rejects non-ASCII input
/// up front: no supported spelling contains a multi-byte character, and a
/// character boundary inside a component would otherwise panic.
/// A parsed Issue #7902 compatibility value.
///
/// For an ordinary timestamp `naive` holds the full wall-clock time. For a leap
/// second the input `:60` is represented as its `:59` base in `naive` (a
/// `NaiveTime` cannot hold second 60 before a leap flag is known) and
/// `leap_nanos` carries the leap's own sub-second fraction, below `1e9`.
struct ParsedV1 {
    naive: NaiveDateTime,
    offset: Option<i32>,
    leap_nanos: Option<u32>,
}

fn parse_v1_form(value: &str) -> Option<ParsedV1> {
    if !value.is_ascii() {
        return None;
    }
    let (datetime_part, offset_part) = split_offset(value);
    let (naive, leap_nanos) = parse_datetime_part(datetime_part)?;
    let offset = match offset_part {
        Some(text) => Some(parse_offset_seconds(text)?),
        None => None,
    };
    Some(ParsedV1 {
        naive,
        offset,
        leap_nanos,
    })
}

/// Splits a normalized value at its trailing UTC offset.
///
/// An offset sign can only appear after the date-time separator, so searching
/// past the first `T`, lowercase `t` or space avoids the dashes inside an
/// extended date. The returned `None` offset means the value carries no offset.
///
/// Only the ASCII `+`/`-` signs are recognized; chrono's RFC 3339 path also
/// accepted U+2212 MINUS SIGN, which is outside RFC 3339 and is rejected here
/// deliberately.
fn split_offset(value: &str) -> (&str, Option<&str>) {
    let Some(separator) = value.find(['T', 't', ' ']) else {
        return (value, None);
    };
    let after = separator + 1;
    match value[after..].rfind(['+', '-']) {
        Some(relative) => {
            let index = after + relative;
            (&value[..index], Some(&value[index..]))
        }
        None => (value, None),
    }
}

/// Parses a signed offset lexeme, accepting only `HH`, `HHMM` and `HH:MM`.
///
/// A colon must be followed by exactly two minute digits, so a dangling
/// `+00:` is rejected rather than read as zero minutes.
fn parse_offset_seconds(text: &str) -> Option<i32> {
    let sign = match text.as_bytes().first()? {
        b'+' => 1,
        b'-' => -1,
        _ => return None,
    };
    let body = &text[1..];
    let (hours, minutes) = match body.len() {
        2 => (parse_two_digits(body)?, 0),
        4 => (
            parse_two_digits(&body[0..2])?,
            parse_two_digits(&body[2..4])?,
        ),
        5 if body.as_bytes()[2] == b':' => (
            parse_two_digits(&body[0..2])?,
            parse_two_digits(&body[3..5])?,
        ),
        _ => return None,
    };
    if hours > 23 || minutes > 59 {
        return None;
    }
    Some(sign * (i32::from(hours) * 3600 + i32::from(minutes) * 60))
}

/// Parses the date and optional time, requiring exact component widths.
///
/// Accepts an extended date (`YYYY-MM-DD`) or a basic one (`YYYYMMDD`), then an
/// optional `T`/`t`/space followed by a time in extended (`HH:MM[:SS]`) or basic
/// (`HHMM[SS]`) form. A bare date resolves to midnight. The second tuple element
/// is `Some` when the time ended in `:60` (a leap second), carrying its own
/// sub-second fraction.
fn parse_datetime_part(value: &str) -> Option<(NaiveDateTime, Option<u32>)> {
    let bytes = value.as_bytes();
    let (date, rest) = if bytes.len() >= 10 && bytes[4] == b'-' && bytes[7] == b'-' {
        let year = parse_four_digits(&value[0..4])?;
        // Python's `datetime` has MINYEAR = 1; chrono would otherwise accept year 0.
        if year == 0 {
            return None;
        }
        let month = u32::from(parse_two_digits(&value[5..7])?);
        let day = u32::from(parse_two_digits(&value[8..10])?);
        (NaiveDate::from_ymd_opt(year, month, day)?, &value[10..])
    } else if bytes.len() >= 8 {
        let year = parse_four_digits(&value[0..4])?;
        if year == 0 {
            return None;
        }
        let month = u32::from(parse_two_digits(&value[4..6])?);
        let day = u32::from(parse_two_digits(&value[6..8])?);
        (NaiveDate::from_ymd_opt(year, month, day)?, &value[8..])
    } else {
        return None;
    };

    if rest.is_empty() {
        return date.and_hms_opt(0, 0, 0).map(|midnight| (midnight, None));
    }
    let first = rest.as_bytes().first().copied();
    if first != Some(b'T') && first != Some(b't') && first != Some(b' ') {
        return None;
    }
    let (time, leap_nanos) = parse_time_part(&rest[1..])?;
    Some((date.and_time(time), leap_nanos))
}

/// Parses a time, requiring `HHMM`/`HHMMSS` or `HH:MM`/`HH:MM:SS` exactly.
///
/// A `:60` second yields the `:59` base time plus `Some(leap_nanos)`; the
/// caller validates the date before treating it as a real leap second.
fn parse_time_part(value: &str) -> Option<(NaiveTime, Option<u32>)> {
    let (clock, fraction) = match value.find('.') {
        Some(index) => (&value[..index], Some(&value[index + 1..])),
        None => (value, None),
    };
    let bytes = clock.as_bytes();
    let (hours, minutes, seconds, has_seconds) = if bytes.len() == 5 && bytes[2] == b':' {
        (
            parse_two_digits(&clock[0..2])?,
            parse_two_digits(&clock[3..5])?,
            0,
            false,
        )
    } else if bytes.len() == 8 && bytes[2] == b':' && bytes[5] == b':' {
        (
            parse_two_digits(&clock[0..2])?,
            parse_two_digits(&clock[3..5])?,
            parse_two_digits(&clock[6..8])?,
            true,
        )
    } else if bytes.len() == 4 {
        (
            parse_two_digits(&clock[0..2])?,
            parse_two_digits(&clock[2..4])?,
            0,
            false,
        )
    } else if bytes.len() == 6 {
        (
            parse_two_digits(&clock[0..2])?,
            parse_two_digits(&clock[2..4])?,
            parse_two_digits(&clock[4..6])?,
            true,
        )
    } else {
        return None;
    };
    // This supported subset accepts a fraction only after seconds; Python also
    // accepts a minute-only fraction such as `03:04.123`, which stays out of
    // scope.
    if fraction.is_some() && !has_seconds {
        return None;
    }
    let nanoseconds = parse_nanoseconds(fraction)?;
    let hours = u32::from(hours);
    let minutes = u32::from(minutes);
    if seconds == 60 {
        // A leap second: parse the `:59` base here and keep the leap's own
        // sub-second apart. Whether this date truly ends in a leap second is
        // checked by the caller once the instant is known in UTC.
        let base = NaiveTime::from_hms_nano_opt(hours, minutes, 59, 0)?;
        return Some((base, Some(nanoseconds)));
    }
    if seconds > 60 {
        return None;
    }
    let time = NaiveTime::from_hms_nano_opt(hours, minutes, u32::from(seconds), nanoseconds)?;
    Some((time, None))
}

/// Parses an optional fractional second.
///
/// The typed result keeps nanosecond precision, as the previous chrono path
/// did; `format_utc_iso` and the stored writer still truncate to the
/// microsecond Python stores, while query bounds round the rank up instead.
/// Digits beyond nine are ignored, and a bare dot with no digits is rejected.
fn parse_nanoseconds(fraction: Option<&str>) -> Option<u32> {
    let Some(fraction) = fraction else {
        return Some(0);
    };
    if fraction.is_empty() || !fraction.bytes().all(|byte| byte.is_ascii_digit()) {
        return None;
    }
    let mut nanos = 0u32;
    let mut digits = 0u32;
    for byte in fraction.bytes().take(9) {
        nanos = nanos * 10 + u32::from(byte - b'0');
        digits += 1;
    }
    for _ in digits..9 {
        nanos *= 10;
    }
    Some(nanos)
}

fn parse_two_digits(value: &str) -> Option<u8> {
    let bytes = value.as_bytes();
    if bytes.len() != 2 || !bytes.iter().all(u8::is_ascii_digit) {
        return None;
    }
    Some((bytes[0] - b'0') * 10 + (bytes[1] - b'0'))
}

fn parse_four_digits(value: &str) -> Option<i32> {
    let bytes = value.as_bytes();
    if bytes.len() != 4 || !bytes.iter().all(u8::is_ascii_digit) {
        return None;
    }
    let mut number = 0i32;
    for byte in bytes {
        number = number * 10 + i32::from(byte - b'0');
    }
    Some(number)
}

/// RFC 3339 spells the Zulu offset as `Z` or `z`; the lexer only understands
/// the numeric `+00:00` form, so either suffix becomes that.
fn normalize_z_suffix(value: &str) -> String {
    if let Some(stripped) = value.strip_suffix('Z').or_else(|| value.strip_suffix('z')) {
        format!("{stripped}+00:00")
    } else {
        value.to_owned()
    }
}

/// Python accepts both `Z` and a `,` fractional separator; both become
/// spellings the strict lexer above understands.
fn normalize_wire_form(value: &str) -> String {
    normalize_z_suffix(value).replace(',', ".")
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn zero_microseconds_omits_fractional_part() {
        // Python: datetime(2026, 1, 2, 3, 4, 5, tzinfo=utc).isoformat()
        //         == "2026-01-02T03:04:05+00:00"
        let parsed = parse_iso("2026-01-02T03:04:05Z", "timestamp", NaivePolicy::Reject).unwrap();
        assert_eq!(format_utc_iso(parsed), "2026-01-02T03:04:05+00:00");
    }

    #[test]
    fn millisecond_input_is_padded_to_six_digits() {
        // Python keeps microsecond resolution, so ".123" round-trips as ".123000".
        let parsed = parse_iso("2026-01-02T03:04:05.123Z", "timestamp", NaivePolicy::Reject)
            .expect("millisecond precision parses");
        assert_eq!(format_utc_iso(parsed), "2026-01-02T03:04:05.123000+00:00");
    }

    #[test]
    fn offset_is_converted_to_utc() {
        let normalized = normalize_iso_to_utc_iso(
            "2026-01-02T11:04:05+08:00",
            "timestamp",
            NaivePolicy::Reject,
        )
        .unwrap();
        assert_eq!(normalized, "2026-01-02T03:04:05+00:00");
    }

    #[test]
    fn naive_input_is_rejected_under_reject_policy() {
        let err = parse_iso("2026-01-02T03:04:05", "timestamp", NaivePolicy::Reject)
            .expect_err("naive input must be rejected");
        assert!(matches!(err, TimestampError::MissingTimezone { .. }));
    }

    #[test]
    fn naive_input_is_treated_as_utc_under_utc_policy() {
        let parsed = parse_iso("2026-01-02T03:04:05", "timestamp", NaivePolicy::Utc).unwrap();
        assert_eq!(format_utc_iso(parsed), "2026-01-02T03:04:05+00:00");
    }

    #[test]
    fn invalid_input_is_reported_with_field_and_value() {
        let err = parse_iso("not-a-time", "timestamp", NaivePolicy::Local)
            .expect_err("garbage must not parse");
        match err {
            TimestampError::InvalidFormat { field, value } => {
                assert_eq!(field, "timestamp");
                assert_eq!(value, "not-a-time");
            }
            other => panic!("unexpected error: {other:?}"),
        }
    }

    #[test]
    fn epoch_round_trip_keeps_microseconds() {
        let iso = epoch_to_utc_iso(1_767_322_845.123_456).unwrap();
        assert_eq!(iso, "2026-01-02T03:00:45.123456+00:00");
        let epoch = utc_iso_to_epoch(&iso, "timestamp").unwrap();
        assert!((epoch - 1_767_322_845.123_456).abs() < 1e-6);
    }

    #[test]
    fn epoch_conversion_drops_fraction_when_whole_second() {
        assert_eq!(
            epoch_to_utc_iso(1_767_322_845.0).unwrap(),
            "2026-01-02T03:00:45+00:00"
        );
    }

    #[test]
    fn utc_iso_to_epoch_rejects_non_utc_offset() {
        let err = utc_iso_to_epoch("2026-01-02T03:04:05+08:00", "timestamp")
            .expect_err("non-UTC offsets must be rejected");
        assert!(matches!(err, TimestampError::NotUtc { .. }));
    }

    #[test]
    fn utc_iso_to_epoch_rejects_naive_input() {
        let err = utc_iso_to_epoch("2026-01-02T03:04:05", "timestamp")
            .expect_err("naive input must be rejected");
        assert!(matches!(err, TimestampError::MissingTimezone { .. }));
    }

    // Python-oracle cases: `datetime.fromisoformat` (Python 3.11) accepts each
    // spelling below, so v1's `parse_iso_datetime` serves it while v2 rejected
    // it with `InvalidFormat` before these patterns existed.

    #[test]
    fn date_only_input_resolves_to_midnight() {
        // datetime.fromisoformat("2026-01-02") == datetime(2026, 1, 2)
        let normalized =
            normalize_iso_to_utc_iso("2026-01-02", "timestamp", NaivePolicy::Utc).unwrap();
        assert_eq!(normalized, "2026-01-02T00:00:00+00:00");
        let err = parse_iso("2026-01-02", "timestamp", NaivePolicy::Reject)
            .expect_err("a bare date carries no offset");
        assert!(matches!(err, TimestampError::MissingTimezone { .. }));
    }

    #[test]
    fn compact_and_hours_only_offsets_are_converted() {
        for value in [
            "2026-01-02T03:04:05+08",
            "2026-01-02T03:04:05+0800",
            "2026-01-02 03:04:05+0800",
        ] {
            let normalized =
                normalize_iso_to_utc_iso(value, "timestamp", NaivePolicy::Reject).unwrap();
            assert_eq!(normalized, "2026-01-01T19:04:05+00:00", "{value}");
        }
    }

    #[test]
    fn comma_fraction_separator_parses_like_a_dot() {
        let normalized = normalize_iso_to_utc_iso(
            "2026-01-02T03:04:05,123+00:00",
            "timestamp",
            NaivePolicy::Reject,
        )
        .unwrap();
        assert_eq!(normalized, "2026-01-02T03:04:05.123000+00:00");
    }

    #[test]
    fn basic_format_input_parses_like_python() {
        assert_eq!(
            normalize_iso_to_utc_iso("20260102T030405+0800", "timestamp", NaivePolicy::Reject)
                .unwrap(),
            "2026-01-01T19:04:05+00:00"
        );
        assert_eq!(
            normalize_iso_to_utc_iso("20260102T030405Z", "timestamp", NaivePolicy::Reject).unwrap(),
            "2026-01-02T03:04:05+00:00"
        );
        assert_eq!(
            normalize_iso_to_utc_iso("20260102T0304+0800", "timestamp", NaivePolicy::Reject)
                .unwrap(),
            "2026-01-01T19:04:00+00:00"
        );
        let parsed = parse_iso("20260102", "timestamp", NaivePolicy::Utc).unwrap();
        assert_eq!(format_utc_iso(parsed), "2026-01-02T00:00:00+00:00");
    }

    #[test]
    fn utc_iso_to_epoch_accepts_v1_offset_spellings() {
        for value in [
            "2026-01-02T03:04:05+00:00",
            "2026-01-02T03:04:05+0000",
            "2026-01-02T03:04:05+00",
        ] {
            let epoch = utc_iso_to_epoch(value, "timestamp").unwrap();
            assert!((epoch - 1_767_323_045.0).abs() < 1e-6, "{value}");
        }
        // A non-zero offset in any spelling is still a NotUtc rejection.
        let err = utc_iso_to_epoch("2026-01-02T03:04:05+0800", "timestamp")
            .expect_err("non-UTC offsets must be rejected");
        assert!(matches!(err, TimestampError::NotUtc { .. }));
        // A bare date carries no offset: the boundary still refuses to guess.
        let err = utc_iso_to_epoch("2026-01-02", "timestamp")
            .expect_err("date-only input has no timezone");
        assert!(matches!(err, TimestampError::MissingTimezone { .. }));
    }

    // Regression: chrono widths are maxima, so the strict lexer must reject
    // these malformed numeric widths instead of letting them parse as valid.

    #[test]
    fn malformed_basic_numeric_widths_are_rejected() {
        for value in ["2026012T030405Z", "20260102T03045Z"] {
            let err = parse_iso(value, "ts", NaivePolicy::Reject)
                .expect_err("chrono-maxima widths must not parse");
            match err {
                TimestampError::InvalidFormat {
                    field,
                    value: reported,
                } => {
                    assert_eq!(field, "ts");
                    assert_eq!(reported, value, "original value must be preserved");
                }
                other => panic!("unexpected error for {value}: {other:?}"),
            }
            let err =
                utc_iso_to_epoch(value, "ts").expect_err("epoch path must reject the same widths");
            assert!(
                matches!(err, TimestampError::InvalidFormat { .. }),
                "{value}"
            );
        }
    }

    #[test]
    fn dangling_offset_colon_is_rejected() {
        let value = "2026-01-02T03:04:05+00:";
        let err = parse_iso(value, "ts", NaivePolicy::Reject)
            .expect_err("a dangling offset colon is not +00");
        match err {
            TimestampError::InvalidFormat {
                field,
                value: reported,
            } => {
                assert_eq!(field, "ts");
                assert_eq!(reported, value);
            }
            other => panic!("unexpected error: {other:?}"),
        }
        let err = utc_iso_to_epoch(value, "ts").expect_err("a dangling offset colon is not +00");
        assert!(matches!(err, TimestampError::InvalidFormat { .. }));
    }

    #[test]
    fn python_range_and_fraction_rules_are_enforced() {
        // Python has MINYEAR = 1; chrono would otherwise accept year 0.
        for value in ["0000-01-02T00:00:00Z", "00000102T000000Z"] {
            let err = parse_iso(value, "ts", NaivePolicy::Reject)
                .expect_err("year 0 is out of Python's range");
            assert!(
                matches!(err, TimestampError::InvalidFormat { .. }),
                "{value}"
            );
        }
        // This subset requires seconds before a fraction; Python itself also
        // accepts a minute-only fraction, which is an intentional limitation.
        for value in ["2026-01-02T03:04.123+00:00", "20260102T0304.123+0000"] {
            let err = parse_iso(value, "ts", NaivePolicy::Reject)
                .expect_err("a fraction requires seconds");
            assert!(
                matches!(err, TimestampError::InvalidFormat { .. }),
                "{value}"
            );
        }
        // The same fraction with seconds present parses.
        assert_eq!(
            normalize_iso_to_utc_iso("2026-01-02T03:04:05.123+00:00", "ts", NaivePolicy::Reject)
                .unwrap(),
            "2026-01-02T03:04:05.123000+00:00"
        );
    }

    #[test]
    fn positive_equivalents_still_accept_complete_forms() {
        // The same shapes with complete components must keep parsing.
        assert_eq!(
            normalize_iso_to_utc_iso("2026-01-02T03:04:05+00:00", "ts", NaivePolicy::Reject)
                .unwrap(),
            "2026-01-02T03:04:05+00:00"
        );
        assert_eq!(
            normalize_iso_to_utc_iso("20260102T030405Z", "ts", NaivePolicy::Reject).unwrap(),
            "2026-01-02T03:04:05+00:00"
        );
        assert_eq!(
            normalize_iso_to_utc_iso("2026-01-02T03:04+0000", "ts", NaivePolicy::Reject).unwrap(),
            "2026-01-02T03:04:00+00:00"
        );
    }

    #[test]
    fn local_policy_resolves_bare_date() {
        let parsed = parse_iso("2026-01-02", "ts", NaivePolicy::Local)
            .expect("local policy resolves a bare date");
        let naive = NaiveDate::from_ymd_opt(2026, 1, 2)
            .expect("valid date")
            .and_hms_opt(0, 0, 0)
            .expect("valid midnight");
        let expected = Local
            .from_local_datetime(&naive)
            .earliest()
            .expect("local offset exists")
            .with_timezone(&Utc);
        assert_eq!(parsed, expected);
    }

    #[test]
    fn local_policy_uses_the_zone_offset_exactly() {
        // A controlled non-UTC zone proves the naive date is resolved there
        // rather than unconditionally assumed to be UTC.
        let east_eight = FixedOffset::east_opt(8 * 3600).expect("+08:00 is valid");
        let parsed = parse_iso_in_zone("2026-01-02", "ts", NaivePolicy::Local, &east_eight)
            .expect("local policy resolves a bare date");
        let expected = Utc
            .with_ymd_and_hms(2026, 1, 1, 16, 0, 0)
            .single()
            .expect("valid UTC instant");
        assert_eq!(parsed, expected);
        assert_ne!(
            parsed,
            Utc.with_ymd_and_hms(2026, 1, 2, 0, 0, 0)
                .single()
                .expect("valid UTC midnight")
        );
    }

    // Regression: the lexer slices `str` at fixed byte offsets, which only
    // align on character boundaries for ASCII input.

    #[test]
    fn non_ascii_input_is_rejected_without_panicking() {
        for value in [
            "123é0102",
            "2026-01-0é",
            "2026-01-02T0é0Z",
            "2026-01-02T03:04:05+0€",
        ] {
            let err = parse_iso(value, "ts", NaivePolicy::Reject)
                .expect_err("non-ASCII input must not parse");
            match err {
                TimestampError::InvalidFormat {
                    field,
                    value: reported,
                } => {
                    assert_eq!(field, "ts");
                    assert_eq!(reported, value);
                }
                other => panic!("unexpected error for {value}: {other:?}"),
            }
            let err = utc_iso_to_epoch(value, "ts")
                .expect_err("the epoch path must reject the same input");
            match err {
                TimestampError::InvalidFormat {
                    field,
                    value: reported,
                } => {
                    assert_eq!(field, "ts");
                    assert_eq!(reported, value);
                }
                other => panic!("unexpected error for {value}: {other:?}"),
            }
        }
    }

    // Regression: the previous chrono RFC 3339 path accepted the lowercase
    // designators, which RFC 3339 makes case-insensitive.

    #[test]
    fn lowercase_rfc3339_separators_still_parse() {
        for value in [
            "2026-01-02t03:04:05+00:00",
            "2026-01-02T03:04:05z",
            "2026-01-02t03:04:05z",
        ] {
            assert_eq!(
                normalize_iso_to_utc_iso(value, "ts", NaivePolicy::Reject).unwrap(),
                "2026-01-02T03:04:05+00:00",
                "{value}"
            );
            let epoch = utc_iso_to_epoch(value, "ts").unwrap();
            assert!((epoch - 1_767_323_045.0).abs() < 1e-6, "{value}");
        }
        let err = parse_iso("2026-01-02t03:04:05", "ts", NaivePolicy::Reject)
            .expect_err("a lowercase separator still carries no offset");
        assert!(matches!(err, TimestampError::MissingTimezone { .. }));
    }

    #[test]
    fn unicode_minus_offset_is_rejected() {
        // chrono's RFC 3339 path also accepted U+2212 MINUS SIGN in offsets;
        // that is outside RFC 3339 and the v1 grammar, so dropping it is
        // intentional rather than a regression.
        let value = "2026-01-02T03:04:05−08:00";
        assert!(matches!(
            parse_iso(value, "ts", NaivePolicy::Reject),
            Err(TimestampError::InvalidFormat { .. })
        ));
        assert!(matches!(
            utc_iso_to_epoch(value, "ts"),
            Err(TimestampError::InvalidFormat { .. })
        ));
    }

    // V2 supports published positive leap seconds natively (issue #7909): the
    // `:60` second is preserved, validated against the leap-second table, and
    // indexed distinctly from both the `:59` second and the following midnight.

    const LEAP_BASE: i64 = 1_483_228_799; // 2016-12-31T23:59:59Z

    #[test]
    fn published_leap_second_is_preserved_verbatim() {
        assert_eq!(
            normalize_iso_to_utc_iso("2016-12-31T23:59:60Z", "timestamp", NaivePolicy::Reject)
                .unwrap(),
            "2016-12-31T23:59:60+00:00"
        );
        assert_eq!(
            normalize_iso_to_utc_iso("2016-12-31T23:59:60.5Z", "timestamp", NaivePolicy::Reject)
                .unwrap(),
            "2016-12-31T23:59:60.500000+00:00"
        );
        // The typed result keeps chrono's leap representation (nano >= 1e9).
        let parsed = parse_iso("2016-12-31T23:59:60Z", "timestamp", NaivePolicy::Reject).unwrap();
        assert_eq!(parsed.timestamp_subsec_nanos(), 1_000_000_000);
    }

    #[test]
    fn leap_second_equivalent_offsets_normalize_to_the_same_utc() {
        for value in [
            "2016-12-31T23:59:60Z",
            "2017-01-01T07:59:60+08:00",
            "2016-12-31T18:59:60-05:00",
        ] {
            assert_eq!(
                normalize_iso_to_utc_iso(value, "timestamp", NaivePolicy::Reject).unwrap(),
                "2016-12-31T23:59:60+00:00",
                "{value}"
            );
        }
    }

    #[test]
    fn leap_second_on_an_ordinary_date_is_rejected() {
        for value in [
            "2026-01-02T03:04:60Z",
            "2026-01-02 03:04:60+00:00",
            // right second-of-minute, but not at 23:59
            "2016-12-31T22:59:60Z",
            // an ordinary day that happens to end at 23:59
            "2016-12-30T23:59:60Z",
        ] {
            assert!(
                matches!(
                    normalize_iso_to_utc_iso(value, "ts", NaivePolicy::Reject),
                    Err(TimestampError::InvalidFormat { .. })
                ),
                "{value}"
            );
            assert!(
                matches!(
                    utc_iso_to_epoch(value, "ts"),
                    Err(TimestampError::InvalidFormat { .. })
                ),
                "{value}"
            );
        }
        // Published leap days still accept their own `:60`.
        for value in [
            "2016-12-31T23:59:60Z",
            "1972-06-30T23:59:60Z",
            "2015-06-30T23:59:60Z",
        ] {
            assert!(
                normalize_iso_to_utc_iso(value, "ts", NaivePolicy::Reject).is_ok(),
                "{value}"
            );
        }
    }

    #[test]
    fn naive_leap_second_only_resolves_under_utc() {
        // A naive `:60` is a leap second only if the resolved UTC base is 23:59:59.
        let err = parse_iso("2016-12-31T23:59:60", "ts", NaivePolicy::Reject)
            .expect_err("no offset to resolve the leap base");
        assert!(matches!(err, TimestampError::MissingTimezone { .. }));
        assert!(parse_iso("2016-12-31T23:59:60", "ts", NaivePolicy::Utc).is_ok());
    }

    #[test]
    #[expect(
        clippy::cast_precision_loss,
        reason = "the leap base second is an exact small integer in f64"
    )]
    fn leap_index_orders_before_during_and_after_without_crossing_the_bucket() {
        let last_micro =
            utc_iso_to_epoch_and_rank("2016-12-31T23:59:59.999999+00:00", "t").unwrap();
        let before = utc_iso_to_epoch_and_rank("2016-12-31T23:59:59.999900+00:00", "t").unwrap();
        let whole = utc_iso_to_epoch_and_rank("2016-12-31T23:59:60+00:00", "t").unwrap();
        let start = utc_iso_to_epoch_and_rank("2016-12-31T23:59:60.000000+00:00", "t").unwrap();
        let half = utc_iso_to_epoch_and_rank("2016-12-31T23:59:60.500000+00:00", "t").unwrap();
        let last = utc_iso_to_epoch_and_rank("2016-12-31T23:59:60.999999+00:00", "t").unwrap();
        let after = utc_iso_to_epoch_and_rank("2017-01-01T00:00:00+00:00", "t").unwrap();

        assert_eq!(before.0.to_bits(), (LEAP_BASE as f64 + 0.9999).to_bits());
        // The whole final microsecond and every leap instant share one bucket.
        assert_eq!(last_micro.0.to_bits(), whole.0.to_bits());
        assert_eq!(whole.0.to_bits(), start.0.to_bits());
        assert_eq!(whole.0.to_bits(), half.0.to_bits());
        assert_eq!(whole.0.to_bits(), last.0.to_bits());
        assert_eq!(whole.0.to_bits(), leap_index_epoch(LEAP_BASE).to_bits());

        // Ordinary final microsecond first, then leap fractions, then midnight.
        assert!(before < last_micro, "{before:?} !< {last_micro:?}");
        assert!(last_micro < whole, "{last_micro:?} !< {whole:?}");
        assert_eq!(whole.1, LEAP_RANK_BASE);
        assert_eq!(start.1, LEAP_RANK_BASE);
        assert_eq!(half.1, LEAP_RANK_BASE + 500_000);
        assert_eq!(last.1, LEAP_RANK_BASE + 999_999);
        assert!(whole < half, "{whole:?} !< {half:?}");
        assert!(half < last, "{half:?} !< {last:?}");
        assert!(last < after, "{last:?} !< {after:?}");
        // The bucket stays strictly below the following midnight, so near-end
        // leap fractions can never round into the next day.
        assert!(before.0 < whole.0, "{:?} !< {:?}", before.0, whole.0);
        assert!(whole.0 < after.0, "{:?} !< {:?}", whole.0, after.0);
    }

    #[test]
    fn leap_rank_and_epoch_match_the_shared_scheme_from_storage() {
        // The repository boundary accepts the normalized leap string and yields
        // the same index, so write, read and range bounds all agree.
        let normalized =
            normalize_iso_to_utc_iso("2016-12-31T23:59:60.25Z", "t", NaivePolicy::Reject).unwrap();
        assert_eq!(normalized, "2016-12-31T23:59:60.250000+00:00");
        let (epoch, rank) = utc_iso_to_epoch_and_rank(&normalized, "t").unwrap();
        assert_eq!(epoch.to_bits(), leap_index_epoch(LEAP_BASE).to_bits());
        assert_eq!(rank, leap_rank(250_000_000));

        // An equivalent explicit offset normalizes onto the same index.
        let offset =
            normalize_iso_to_utc_iso("2017-01-01T07:59:60.25+08:00", "t", NaivePolicy::Reject)
                .unwrap();
        assert_eq!(offset, normalized);
    }

    #[test]
    fn micro_rank_counts_microseconds_of_second() {
        assert_eq!(micro_rank(0), 0);
        assert_eq!(micro_rank(999_999), LEAP_RANK_BASE - 1);
        assert!(micro_rank(999_999) < leap_rank(0));
    }

    #[test]
    fn stored_order_key_normalizes_offsets_and_maps_the_shared_bucket() {
        let utc = stored_order_key("2016-12-31T23:59:60.500000Z", "t").unwrap();
        let offset = stored_order_key("2016-12-31T18:59:60.500000-05:00", "t").unwrap();
        assert_eq!(utc, offset);
        assert_eq!(utc.0.to_bits(), leap_index_epoch(LEAP_BASE).to_bits());
        assert_eq!(utc.1, leap_rank(500_000_000));
        let last_micro = stored_order_key("2016-12-31T23:59:59.999999Z", "t").unwrap();
        assert_eq!(last_micro.0.to_bits(), utc.0.to_bits());
        assert!(last_micro < utc);
        assert!(
            stored_order_key("not a timestamp", "t").is_err(),
            "non-canonical storage must not silently index"
        );
    }

    #[test]
    fn stored_timestamp_micros_is_a_chronological_instant() {
        let last_micro = stored_timestamp_micros("2016-12-31T23:59:59.999999Z", "t").unwrap();
        let whole = stored_timestamp_micros("2016-12-31T23:59:60Z", "t").unwrap();
        let half = stored_timestamp_micros("2016-12-31T23:59:60.500000Z", "t").unwrap();
        let midnight = stored_timestamp_micros("2017-01-01T00:00:00Z", "t").unwrap();
        assert_eq!(last_micro, LEAP_BASE * 1_000_000 + 999_999);
        assert_eq!(whole, (LEAP_BASE + 1) * 1_000_000);
        assert_eq!(half - whole, 500_000);
        assert_eq!(midnight, whole, "midnight shares the leap's POSIX instant");
        let ordinary = stored_timestamp_micros("2030-01-01T00:00:00.123456Z", "t").unwrap();
        assert_eq!(ordinary, 1_893_456_000_123_456);
    }

    #[test]
    fn utc_iso_to_epoch_rejects_a_leap_with_non_utc_offset() {
        let err = utc_iso_to_epoch("2017-01-01T07:59:60+08:00", "t")
            .expect_err("the repository boundary requires UTC");
        assert!(matches!(err, TimestampError::NotUtc { .. }));
    }

    #[test]
    fn utc_conversion_outside_python_range_is_rejected() {
        // Both bounds stay valid when the UTC result is in range.
        for value in ["0001-01-01T00:00:00+00:00", "9999-12-31T23:59:59+00:00"] {
            assert_eq!(
                normalize_iso_to_utc_iso(value, "ts", NaivePolicy::Reject).unwrap(),
                value
            );
        }
        // An offset can push the UTC result past either end while the input
        // year itself is valid; v1's `astimezone` raises for the same values.
        for value in ["0001-01-01T00:30:00+01:00", "9999-12-31T23:30:00-01:00"] {
            let err = parse_iso(value, "ts", NaivePolicy::Reject)
                .expect_err("a UTC year outside 1..=9999 is rejected");
            match err {
                TimestampError::InvalidFormat {
                    field,
                    value: reported,
                } => {
                    assert_eq!(field, "ts");
                    assert_eq!(reported, value);
                }
                other => panic!("unexpected error for {value}: {other:?}"),
            }
            assert!(normalize_iso_to_utc_iso(value, "ts", NaivePolicy::Reject).is_err());
        }
    }

    #[test]
    fn normalized_output_always_converts_at_the_repository_boundary() {
        // The normalization-to-repository invariant: every string this module
        // emits must be accepted by the epoch conversion the SQLite writer
        // uses, so acceptance here is asserted rather than short-circuited.
        for value in [
            "0001-01-01T00:00:00+00:00",
            "9999-12-31T23:59:59+00:00",
            "2026-01-02T03:04:05,123456+00:00",
            "20260102T030405+0800",
        ] {
            let normalized = normalize_iso_to_utc_iso(value, "ts", NaivePolicy::Reject)
                .unwrap_or_else(|error| panic!("{value} must normalize: {error:?}"));
            utc_iso_to_epoch(&normalized, "ts")
                .unwrap_or_else(|error| panic!("{value} normalized to {normalized}: {error:?}"));
        }
    }

    #[test]
    fn typed_result_keeps_nanoseconds_while_outputs_truncate() {
        // The typed result preserves precision like the previous chrono path;
        // the string and epoch outputs keep Python's microsecond resolution.
        let value = "2026-01-02T03:04:05.123456789Z";
        let parsed = parse_iso(value, "ts", NaivePolicy::Reject).unwrap();
        assert_eq!(parsed.timestamp_subsec_nanos(), 123_456_789);
        assert_eq!(format_utc_iso(parsed), "2026-01-02T03:04:05.123456+00:00");
        let epoch = utc_iso_to_epoch(value, "ts").unwrap();
        assert!((epoch - 1_767_323_045.123_456).abs() < 1e-6);
    }

    #[test]
    fn sub_microsecond_iso_bounds_round_rank_up_and_keep_the_floored_epoch() {
        let stored =
            iso_to_epoch_and_rank("2030-01-01T00:00:00.123456Z", "since", NaivePolicy::Local)
                .unwrap();
        let one_ns = iso_to_epoch_and_rank(
            "2030-01-01T00:00:00.123456001Z",
            "since",
            NaivePolicy::Local,
        )
        .unwrap();
        let last_ns = iso_to_epoch_and_rank(
            "2030-01-01T00:00:00.123456900Z",
            "since",
            NaivePolicy::Local,
        )
        .unwrap();
        let next_micro =
            iso_to_epoch_and_rank("2030-01-01T00:00:00.123457Z", "since", NaivePolicy::Local)
                .unwrap();

        assert_eq!(stored.1, 123_456);
        assert_eq!(one_ns.0.to_bits(), stored.0.to_bits());
        assert_eq!(last_ns.0.to_bits(), stored.0.to_bits());
        assert_eq!(one_ns.1, 123_457);
        assert_eq!(last_ns.1, 123_457);
        assert!(
            stored < one_ns,
            "the inclusive bound excludes the exact micros"
        );
        assert_eq!(next_micro.1, 123_457);
        assert!(last_ns < next_micro, "the next exact micros stays later");

        // The repository entry point and the ISO entry point agree, including
        // when the remainder arrives in seconds in another offset.
        let offset = iso_to_epoch_and_rank(
            "2030-01-01T08:00:00.123456900+08:00",
            "since",
            NaivePolicy::Local,
        )
        .unwrap();
        assert_eq!(offset, last_ns);
        assert_eq!(offset.1, 123_457);
        let utc = utc_iso_to_epoch_and_rank("2030-01-01T00:00:00.123456+00:00", "since").unwrap();
        assert_eq!(utc, stored);
        let epoch = utc_iso_to_epoch("2030-01-01T00:00:00.123456900Z", "since").unwrap();
        assert_eq!(epoch.to_bits(), stored.0.to_bits());

        // A one-nanosecond inverted pair maps to distinct ranks, so the
        // existing range check rejects it.
        let until_exact =
            iso_to_epoch_and_rank("2030-01-01T00:00:00.123456Z", "until", NaivePolicy::Local)
                .unwrap();
        assert!(one_ns > until_exact);
        assert_eq!(one_ns.0.to_bits(), until_exact.0.to_bits());

        // The last microsecond's remainder rounds to the next rank without
        // crossing into the next epoch, and an exact value stays unchanged.
        let boundary =
            iso_to_epoch_and_rank("2030-01-01T00:00:00.999999Z", "since", NaivePolicy::Local)
                .unwrap();
        let boundary_ns = iso_to_epoch_and_rank(
            "2030-01-01T00:00:00.999999001Z",
            "since",
            NaivePolicy::Local,
        )
        .unwrap();
        assert_eq!(boundary.1, 999_999);
        assert_eq!(boundary_ns.1, 1_000_000);
        assert_eq!(boundary_ns.0.to_bits(), boundary.0.to_bits());
        assert!(boundary < boundary_ns);
    }

    #[test]
    fn sub_microsecond_leap_bounds_round_rank_up_inside_the_shared_bucket() {
        let stored =
            iso_to_epoch_and_rank("2016-12-31T23:59:60.500000Z", "since", NaivePolicy::Local)
                .unwrap();
        let remainder = iso_to_epoch_and_rank(
            "2016-12-31T23:59:60.500000900Z",
            "since",
            NaivePolicy::Local,
        )
        .unwrap();
        let offset = iso_to_epoch_and_rank(
            "2017-01-01T07:59:60.500000900+08:00",
            "since",
            NaivePolicy::Local,
        )
        .unwrap();
        let last = iso_to_epoch_and_rank(
            "2016-12-31T23:59:60.999999900Z",
            "since",
            NaivePolicy::Local,
        )
        .unwrap();
        let midnight =
            iso_to_epoch_and_rank("2017-01-01T00:00:00Z", "since", NaivePolicy::Local).unwrap();

        assert_eq!(stored.0.to_bits(), leap_index_epoch(LEAP_BASE).to_bits());
        assert_eq!(remainder.0.to_bits(), stored.0.to_bits());
        assert_eq!(stored.1, LEAP_RANK_BASE + 500_000);
        assert_eq!(remainder.1, LEAP_RANK_BASE + 500_001);
        assert_eq!(offset, remainder);
        assert_eq!(last.1, LEAP_RANK_BASE + 1_000_000);
        assert!(stored < remainder);
        assert!(
            last < midnight,
            "the rounded leap rank stays below midnight"
        );
        assert!(
            iso_to_epoch_and_rank(
                "2016-12-31T23:59:60.500000900Z",
                "since",
                NaivePolicy::Local
            )
            .unwrap()
                > iso_to_epoch_and_rank("2016-12-31T23:59:60.500000Z", "until", NaivePolicy::Local)
                    .unwrap()
        );
    }

    #[test]
    fn stored_order_keys_keep_microsecond_ranks() {
        let stored = stored_order_key("2030-01-01T00:00:00.123456Z", "timestamp").unwrap();
        let exact = utc_iso_to_epoch_and_rank("2030-01-01T00:00:00.123456+00:00", "t").unwrap();
        assert_eq!(stored, exact);
        assert_eq!(stored.1, 123_456);
    }
}
