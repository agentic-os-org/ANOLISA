//! Shared chronological ordering of memory frontmatter timestamps.

use std::cmp::Ordering;

use chrono::{DateTime, NaiveDate, NaiveDateTime, NaiveTime, Utc};

pub(super) fn parse_created_at(value: &str) -> Option<DateTime<Utc>> {
    DateTime::parse_from_rfc3339(value)
        .map(|timestamp| timestamp.to_utc())
        .or_else(|_| {
            NaiveDateTime::parse_from_str(value, "%Y-%m-%dT%H:%M:%S%.f")
                .or_else(|_| NaiveDateTime::parse_from_str(value, "%Y-%m-%d %H:%M:%S%.f"))
                .map(|timestamp| timestamp.and_utc())
        })
        .or_else(|_| {
            NaiveDate::parse_from_str(value, "%Y-%m-%d")
                .map(|date| date.and_time(NaiveTime::MIN).and_utc())
        })
        .ok()
}

pub(super) fn compare_created_at_descending(
    (left_time, left_text, left_path): (&Option<DateTime<Utc>>, &str, &str),
    (right_time, right_text, right_path): (&Option<DateTime<Utc>>, &str, &str),
) -> Ordering {
    // Put dated entries first and keep the original text order within ties.
    right_time
        .cmp(left_time)
        .then_with(|| right_text.cmp(left_text))
        .then_with(|| left_path.cmp(right_path))
}
