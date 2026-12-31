//! Query-index fragments shared by both stored streams.
//!
//! Both tables keep the authoritative instant as text and a coarse epoch in a
//! `REAL` column. A leap second (`:60`) shares one coarse bucket with the final
//! microsecond of its `:59` second; the stored text decides the order inside
//! that bucket. Two representations of the coarse value exist in real stores:
//!
//! * Writers from this branch store the shared bucket directly
//!   (`<base> + 0.999999`).
//! * Earlier V2 observability rows stored chrono's `timestamp_micros()/1e6`,
//!   which places a leap second at the following midnight plus its fraction.
//!
//! [`effective_epoch_sql`] derives the bucket from the stored text for both
//! representations, so existing rows stay queryable without a migration or
//! schema change. A coarse prefilter on the bare epoch column keeps the range
//! indexes usable while the exact predicate compares the derived value.

use asc_security_events::timestamp::LEAP_RANK_BASE;
use rusqlite::types::Value as SqlValue;

/// Returns the SQL suffix of a stored timestamp's UTC offset (`Z` or `±HH:MM`).
///
/// The canonical text ends either in a six-digit fraction followed by the
/// offset (`...SS.ffffff±HH:MM`) or in the seconds followed by it
/// (`...SS±HH:MM`). Callers parse this suffix themselves rather than appending
/// it to `strftime`, whose accepted offset range is narrower than the writer's.
fn utc_offset_suffix_sql(text_column: &str) -> String {
    format!(
        "CASE WHEN instr({text_column}, '.') > 0 \
         THEN substr({text_column}, instr({text_column}, '.') + 7) \
         ELSE substr({text_column}, 20) END"
    )
}

/// Returns the SQL expression for a stored timestamp's signed UTC offset in
/// seconds, mirroring [`asc_security_events::timestamp`]'s acceptance range.
///
/// `Z` is zero. A `±HH`, `±HHMM` or `±HH:MM` suffix (the observer accepts all
/// three, though the canonical stored form is `±HH:MM`) contributes
/// `sign * (HH * 3600 + MM * 60)`. Parsing the offset here rather than handing
/// it to `strftime` keeps the full `±23:59` range supported: `SQLite`'s
/// datetime parser returns NULL for offsets beyond `±14:xx`, which would drop
/// accepted leap rows out of every query.
fn utc_offset_seconds_sql(text_column: &str) -> String {
    let offset = utc_offset_suffix_sql(text_column);
    format!(
        "(CASE WHEN {offset} IN ('Z', 'z') THEN 0 \
         ELSE (CASE WHEN substr({offset}, 1, 1) = '-' THEN -1 ELSE 1 END) \
              * (CAST(substr({offset}, 2, 2) AS INTEGER) * 3600 \
               + (CASE WHEN length({offset}) >= 5 \
                       THEN CAST(substr({offset}, length({offset}) - 1, 2) AS INTEGER) \
                       ELSE 0 END) * 60) END)"
    )
}

/// Returns the SQL expression that maps a stored row onto the effective epoch.
///
/// Ordinary rows use their epoch column unchanged. A `:60` row is rewritten
/// from its text: replace the leap second with its `:59` wall-clock base, drop
/// the fraction, and convert that base to UTC. The fraction is dropped
/// deliberately — older bundled `SQLite` versions round a `.999999` fraction up
/// into the following second when parsing a datetime, which would move the row
/// out of its bucket. Adding the final microsecond yields the shared bucket for
/// both persisted encodings.
///
/// The base is parsed as a zone-free datetime and the signed offset is
/// subtracted separately (see [`utc_offset_seconds_sql`]) instead of being
/// appended to the text, so offsets outside `strftime`'s `±14:xx` limit still
/// resolve. That matters for the observer, which keeps the producer's offset in
/// the stored text.
pub(crate) fn effective_epoch_sql(epoch_column: &str, text_column: &str) -> String {
    let offset_seconds = utc_offset_seconds_sql(text_column);
    format!(
        "(CASE WHEN substr({text_column}, 18, 2) = '60' \
         THEN (CAST(strftime('%s', substr({text_column}, 1, 17) || '59') AS INTEGER) \
               - {offset_seconds}) + 999999.0 / 1000000.0 \
         ELSE {epoch_column} END)"
    )
}

/// Returns the SQL expression for a stored row's chronological instant in
/// POSIX microseconds, mirroring [`asc_security_events::timestamp::stored_timestamp_micros`].
///
/// A leap second (`:60`) projects to the next POSIX second plus its fraction —
/// the same value the following second's `.f` carries — while an ordinary row
/// rounds its stored epoch to microseconds. The projection is exact rather than
/// a bucket, so a duration predicate can be applied to it directly.
///
/// The leap fraction is read from the text, not the epoch column: a legacy V2
/// leap row stored its coarse epoch at the following midnight, while its text
/// still holds the authoritative `.ffffff`. Because this expression decides
/// membership rather than ordering, the inclusive `.999999` case must survive
/// rather than being collapsed into the bucket.
pub(crate) fn posix_micros_sql(epoch_column: &str, text_column: &str) -> String {
    let offset_seconds = utc_offset_seconds_sql(text_column);
    format!(
        "(CASE WHEN substr({text_column}, 18, 2) = '60' \
         THEN (CAST(strftime('%s', substr({text_column}, 1, 17) || '59') AS INTEGER) \
               - {offset_seconds} + 1) * 1000000 \
              + (CASE WHEN instr({text_column}, '.') > 0 \
                   THEN CAST(substr({text_column}, instr({text_column}, '.') + 1, 6) AS INTEGER) \
                   ELSE 0 END) \
         ELSE CAST(ROUND({epoch_column} * 1000000.0) AS INTEGER) END)"
    )
}

/// Returns a SQL expression for the within-bucket rank of `column`.
///
/// The canonical stored form is `YYYY-MM-DDTHH:MM:SS[.ffffff]±HH:MM` (or `Z`),
/// so the seconds field sits at characters 18-19 and the first `.` introduces
/// the six-digit fraction. Ordinary instants rank by their microsecond of
/// second; leap seconds (`:60`) start at [`LEAP_RANK_BASE`], sorting the whole
/// leap group after the final ordinary microsecond while staying inside the
/// bucket.
pub(crate) fn rank_sql(column: &str) -> String {
    format!(
        "(CASE WHEN substr({column}, 18, 2) = '60' THEN {LEAP_RANK_BASE} ELSE 0 END) \
         + (CASE WHEN instr({column}, '.') > 0 \
            THEN CAST(substr({column}, instr({column}, '.') + 1, 6) AS INTEGER) \
            ELSE 0 END)"
    )
}

/// One stored-stream bound: the effective epoch expression and its text.
pub(crate) struct TimeBound<'a> {
    /// Expression compared by the exact predicate (see [`effective_epoch_sql`]).
    pub epoch_column: &'a str,
    /// Authoritative timestamp text used to derive the within-bucket rank.
    pub text_column: &'a str,
    /// Bare indexed epoch column for the coarse prefilter.
    ///
    /// `None` when [`Self::epoch_column`] already is that column.
    pub raw_epoch_column: Option<&'a str>,
    pub epoch: f64,
    pub rank: Option<i64>,
}

/// Appends one time bound that compares `(epoch, rank)` tuples.
///
/// `upper` selects the exclusive side. Without a rank the predicate is a plain
/// comparison on the epoch expression; with a rank the equality arm keeps the
/// bound inside the shared leap bucket, so the ordinary final microsecond and
/// any leap instant are never merged by the coarse index.
///
/// When [`TimeBound::raw_epoch_column`] is set, a coarse predicate on that bare
/// column is added so `SQLite` can still use its epoch range index. A leap row's
/// raw epoch is at most one second above its effective bucket, so the upper arm
/// widens by one second. An inclusive upper bound keeps a legacy final-fraction
/// row whose raw epoch sits exactly on that widened cutoff; the exact predicate
/// then enforces final membership for both sides.
pub(crate) fn push_time_bound(
    clauses: &mut Vec<String>,
    params: &mut Vec<SqlValue>,
    bound: &TimeBound<'_>,
    upper: bool,
    inclusive: bool,
) {
    let TimeBound {
        epoch_column,
        text_column,
        raw_epoch_column,
        epoch,
        rank,
    } = *bound;
    if let Some(raw) = raw_epoch_column {
        let (coarse, operator) = if upper {
            (epoch + 1.0, if inclusive { "<=" } else { "<" })
        } else {
            (epoch, ">=")
        };
        params.push(SqlValue::Real(coarse));
        clauses.push(format!("{raw} {operator} ?{}", params.len()));
    }
    params.push(SqlValue::Real(epoch));
    let epoch_placeholder = params.len();
    let plain = match (upper, inclusive) {
        (false, true) => ">=",
        (false, false) => ">",
        (true, true) => "<=",
        (true, false) => "<",
    };
    let Some(rank) = rank else {
        clauses.push(format!("{epoch_column} {plain} ?{epoch_placeholder}"));
        return;
    };
    params.push(SqlValue::Integer(rank));
    let rank_placeholder = params.len();
    clauses.push(format!(
        "({epoch_column} {side} ?{epoch_placeholder} OR \
         ({epoch_column} = ?{epoch_placeholder} AND {} {plain} ?{rank_placeholder}))",
        rank_sql(text_column),
        side = if upper { "<" } else { ">" },
    ));
}

#[cfg(test)]
mod tests {
    use super::*;
    use rusqlite::Connection;

    fn seed(conn: &Connection, rows: &[(&str, &str, f64)]) {
        conn.execute_batch(
            "CREATE TABLE stored (id TEXT PRIMARY KEY, observed_at TEXT NOT NULL, \
             observed_at_epoch REAL NOT NULL)",
        )
        .expect("schema");
        for (id, text, epoch) in rows {
            conn.execute(
                "INSERT INTO stored (id, observed_at, observed_at_epoch) VALUES (?1, ?2, ?3)",
                rusqlite::params![id, text, epoch],
            )
            .expect("insert");
        }
    }

    fn ids(conn: &Connection, where_clause: &str, params: &[SqlValue]) -> Vec<String> {
        let epoch = effective_epoch_sql("observed_at_epoch", "observed_at");
        let rank = rank_sql("observed_at");
        let sql = format!(
            "SELECT id FROM stored WHERE {where_clause} \
             ORDER BY {epoch}, {rank}, id"
        );
        let mut statement = conn.prepare(&sql).expect("prepare");
        let rows = statement
            .query_map(rusqlite::params_from_iter(params.iter()), |row| row.get(0))
            .expect("query");
        rows.map(|row| row.expect("row")).collect()
    }

    /// Old rows indexed at midnight and new rows indexed in the bucket must
    /// share one effective epoch, ordered by the stored text.
    #[test]
    fn old_and_new_leap_encodings_map_to_one_bucket() {
        let conn = Connection::open_in_memory().expect("in-memory");
        seed(
            &conn,
            &[
                ("old-whole", "2016-12-31T23:59:60Z", 1_483_228_800.0),
                ("old-half", "2016-12-31T23:59:60.500000Z", 1_483_228_800.5),
                (
                    "new-whole",
                    "2016-12-31T23:59:60+00:00",
                    1_483_228_799.999_999,
                ),
                (
                    "new-half",
                    "2016-12-31T23:59:60.500000+00:00",
                    1_483_228_799.999_999,
                ),
                (
                    "last",
                    "2016-12-31T23:59:59.999999+00:00",
                    1_483_228_799.999_999,
                ),
                ("midnight", "2017-01-01T00:00:00+00:00", 1_483_228_800.0),
            ],
        );
        assert_eq!(
            ids(&conn, "1=1", &[]),
            vec![
                "last",
                "new-whole",
                "old-whole",
                "new-half",
                "old-half",
                "midnight"
            ],
            "the text decides order inside the shared bucket, old rows included"
        );

        // A window that starts at the leap bucket and stops before midnight is
        // the case that dropped old rows when the raw epoch column was used.
        let epoch = effective_epoch_sql("observed_at_epoch", "observed_at");
        let mut clauses = Vec::new();
        let mut params = Vec::new();
        let bound = TimeBound {
            epoch_column: &epoch,
            text_column: "observed_at",
            raw_epoch_column: Some("observed_at_epoch"),
            epoch: asc_security_events::timestamp::leap_index_epoch(1_483_228_799),
            rank: Some(LEAP_RANK_BASE),
        };
        push_time_bound(&mut clauses, &mut params, &bound, false, true);
        let bound = TimeBound {
            epoch_column: &epoch,
            text_column: "observed_at",
            raw_epoch_column: Some("observed_at_epoch"),
            epoch: 1_483_228_800.0,
            rank: Some(0),
        };
        push_time_bound(&mut clauses, &mut params, &bound, true, false);
        let clause = clauses.join(" AND ");
        assert_eq!(
            ids(&conn, &clause, &params),
            vec!["new-whole", "old-whole", "new-half", "old-half"]
        );
    }

    /// The inclusive upper endpoint must keep a legacy final-fraction row whose
    /// raw epoch sits exactly on the widened cutoff; only the exact predicate
    /// may decide its membership.
    #[test]
    fn an_inclusive_upper_endpoint_keeps_the_legacy_final_fraction() {
        let conn = Connection::open_in_memory().expect("in-memory");
        seed(
            &conn,
            &[
                (
                    "old-last-fraction",
                    "2016-12-31T23:59:60.999999Z",
                    1_483_228_800.999_999,
                ),
                (
                    "new-last-fraction",
                    "2016-12-31T23:59:60.999999+00:00",
                    1_483_228_799.999_999,
                ),
                (
                    "ordinary-last",
                    "2016-12-31T23:59:59.999999+00:00",
                    1_483_228_799.999_999,
                ),
                ("midnight", "2017-01-01T00:00:00+00:00", 1_483_228_800.0),
            ],
        );
        let epoch = effective_epoch_sql("observed_at_epoch", "observed_at");
        let bucket = asc_security_events::timestamp::leap_index_epoch(1_483_228_799);
        let bound = TimeBound {
            epoch_column: &epoch,
            text_column: "observed_at",
            raw_epoch_column: Some("observed_at_epoch"),
            epoch: bucket,
            rank: Some(LEAP_RANK_BASE + 999_999),
        };
        let mut clauses = Vec::new();
        let mut params = Vec::new();
        push_time_bound(&mut clauses, &mut params, &bound, true, true);
        assert_eq!(
            ids(&conn, &clauses.join(" AND "), &params),
            vec!["ordinary-last", "new-last-fraction", "old-last-fraction"],
            "an inclusive upper bound admits both encodings of the final leap fraction"
        );

        let mut clauses = Vec::new();
        let mut params = Vec::new();
        push_time_bound(&mut clauses, &mut params, &bound, true, false);
        assert_eq!(
            ids(&conn, &clauses.join(" AND "), &params),
            vec!["ordinary-last"],
            "an exclusive upper bound still drops the leap fractions at the boundary"
        );
    }

    #[test]
    fn an_equivalent_offset_leap_maps_onto_the_utc_bucket() {
        let conn = Connection::open_in_memory().expect("in-memory");
        seed(
            &conn,
            &[
                ("utc", "2016-12-31T23:59:60Z", 1_483_228_799.999_999),
                ("offset", "2016-12-31T18:59:60-05:00", 1_483_228_799.999_999),
                // Offsets beyond SQLite's ±14:xx `strftime` limit still name the
                // same published UTC leap instant and must order with it.
                (
                    "plus-fifteen",
                    "2017-01-01T14:59:60.500000+15:00",
                    1_483_228_799.999_999,
                ),
                (
                    "minus-fifteen",
                    "2016-12-31T08:59:60.250000-15:00",
                    1_483_228_799.999_999,
                ),
            ],
        );
        assert_eq!(
            ids(&conn, "1=1", &[]),
            vec!["offset", "utc", "minus-fifteen", "plus-fifteen"],
            "large negative and positive offsets resolve to the UTC leap bucket"
        );

        let epoch = effective_epoch_sql("observed_at_epoch", "observed_at");
        let bound = TimeBound {
            epoch_column: &epoch,
            text_column: "observed_at",
            raw_epoch_column: None,
            epoch: 1_483_228_799.0,
            rank: Some(LEAP_RANK_BASE),
        };
        let mut clauses = Vec::new();
        let mut params = Vec::new();
        push_time_bound(&mut clauses, &mut params, &bound, false, true);
        assert_eq!(
            ids(&conn, &clauses.join(" AND "), &params),
            vec!["offset", "utc", "minus-fifteen", "plus-fifteen"],
            "a leap-second window selects every equivalent large-offset spelling"
        );
    }

    /// The SQL instant projection must agree with the Rust one row for row,
    /// across offsets, leap fractions, and both persisted leap encodings.
    #[test]
    fn the_sql_instant_projection_matches_the_rust_projection() {
        let conn = Connection::open_in_memory().expect("in-memory");
        seed(
            &conn,
            &[
                (
                    "ordinary",
                    "2030-01-01T00:00:00.123456Z",
                    1_893_456_000.123_456,
                ),
                (
                    "ordinary-offset",
                    "2030-01-01T08:00:00.123456+08:00",
                    1_893_456_000.123_456,
                ),
                (
                    "last-micro",
                    "2016-12-31T23:59:59.999999Z",
                    1_483_228_799.999_999,
                ),
                // Both persisted leap encodings: the newest bucket, and a legacy
                // row whose coarse epoch sits on the following midnight.
                ("leap-whole", "2016-12-31T23:59:60Z", 1_483_228_799.999_999),
                (
                    "leap-half",
                    "2016-12-31T23:59:60.500000Z",
                    1_483_228_799.999_999,
                ),
                (
                    "leap-last",
                    "2016-12-31T23:59:60.999999Z",
                    1_483_228_799.999_999,
                ),
                (
                    "leap-legacy",
                    "2016-12-31T23:59:60.500000Z",
                    1_483_228_800.5,
                ),
                (
                    "leap-offset",
                    "2016-12-31T18:59:60.250000-05:00",
                    1_483_228_800.25,
                ),
                // `strftime('%s', '<ts>+15:00')` is NULL; the projection must not
                // depend on SQLite parsing the offset itself.
                (
                    "leap-plus-fifteen",
                    "2017-01-01T14:59:60.500000+15:00",
                    1_483_228_799.999_999,
                ),
                (
                    "leap-minus-fifteen",
                    "2016-12-31T08:59:60.250000-15:00",
                    1_483_228_799.999_999,
                ),
                ("midnight", "2017-01-01T00:00:00Z", 1_483_228_800.0),
            ],
        );
        let expr = posix_micros_sql("observed_at_epoch", "observed_at");
        let mut statement = conn
            .prepare(&format!("SELECT observed_at, {expr} FROM stored"))
            .expect("prepare");
        let rows = statement
            .query_map([], |row| {
                Ok((row.get::<_, String>(0)?, row.get::<_, i64>(1)?))
            })
            .expect("query");
        for row in rows {
            let (text, sql_micros) = row.expect("row");
            let rust_micros =
                asc_security_events::timestamp::stored_timestamp_micros(&text, "t").expect("parse");
            assert_eq!(sql_micros, rust_micros, "projection disagrees for {text}");
        }
    }

    /// The leap fraction must survive as micros rather than collapse onto its
    /// whole second; the following second's same fraction may share the value,
    /// matching the Rust projection's documented aliasing.
    #[test]
    fn the_sql_instant_projection_keeps_the_leap_fraction() {
        let conn = Connection::open_in_memory().expect("in-memory");
        seed(
            &conn,
            &[
                ("whole", "2016-12-31T23:59:60Z", 1_483_228_799.999_999),
                ("half", "2016-12-31T23:59:60.500000Z", 1_483_228_799.999_999),
                ("next-half", "2017-01-01T00:00:00.500000Z", 1_483_228_800.5),
            ],
        );
        let expr = posix_micros_sql("observed_at_epoch", "observed_at");
        let micros = |id: &str| -> i64 {
            conn.query_row(
                &format!("SELECT {expr} FROM stored WHERE id = ?1"),
                [id],
                |row| row.get(0),
            )
            .expect("value")
        };
        let whole = micros("whole");
        assert_eq!(micros("half") - whole, 500_000);
        assert_eq!(
            micros("next-half"),
            micros("half"),
            "the leap fraction aliases onto the following second's fraction"
        );
    }
}
