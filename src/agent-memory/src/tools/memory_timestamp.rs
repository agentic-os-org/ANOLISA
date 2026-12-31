//! Shared chronological ordering of memory frontmatter timestamps.

use std::cmp::Ordering;

use chrono::{DateTime, NaiveDate, NaiveDateTime, NaiveTime, Utc};

fn parse_rfc3339(value: &str) -> Option<DateTime<Utc>> {
    DateTime::parse_from_rfc3339(value)
        .ok()
        .map(|timestamp| timestamp.to_utc())
}

fn parse_offset_datetime(value: &str) -> Option<DateTime<Utc>> {
    const FORMATS: [&str; 2] = ["%Y-%m-%dT%H:%M:%S%.f%z", "%Y-%m-%d %H:%M:%S%.f%z"];
    FORMATS.iter().copied().find_map(|format| {
        DateTime::parse_from_str(value, format)
            .ok()
            .map(|timestamp| timestamp.to_utc())
    })
}

fn parse_naive_datetime(value: &str) -> Option<DateTime<Utc>> {
    NaiveDateTime::parse_from_str(value, "%Y-%m-%dT%H:%M:%S%.f")
        .or_else(|_| NaiveDateTime::parse_from_str(value, "%Y-%m-%d %H:%M:%S%.f"))
        .ok()
        .map(|timestamp| timestamp.and_utc())
}

fn parse_date_only(value: &str) -> Option<DateTime<Utc>> {
    NaiveDate::parse_from_str(value, "%Y-%m-%d")
        .ok()
        .map(|date| date.and_time(NaiveTime::MIN).and_utc())
}

pub(super) fn parse_created_at(value: &str) -> Option<DateTime<Utc>> {
    let value = value.trim();
    parse_rfc3339(value)
        .or_else(|| parse_offset_datetime(value))
        .or_else(|| parse_naive_datetime(value))
        .or_else(|| parse_date_only(value))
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

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn keeps_existing_space_colon_offset() {
        assert_eq!(
            parse_created_at("2026-12-06 15:00:00+09:00")
                .unwrap()
                .to_rfc3339(),
            "2026-12-06T06:00:00+00:00"
        );
    }

    #[test]
    fn parses_compact_offsets() {
        assert_eq!(
            parse_created_at("2026-12-06T15:00:00+0900")
                .unwrap()
                .to_rfc3339(),
            "2026-12-06T06:00:00+00:00"
        );
        assert_eq!(
            parse_created_at("2026-12-06 15:00:00+0900")
                .unwrap()
                .to_rfc3339(),
            "2026-12-06T06:00:00+00:00"
        );
    }

    #[test]
    fn keeps_existing_timestamp_forms() {
        assert_eq!(
            parse_created_at(" 2026-12-06T15:00:00Z ")
                .unwrap()
                .to_rfc3339(),
            "2026-12-06T15:00:00+00:00"
        );
        assert_eq!(
            parse_created_at("2026-12-06 15:00:00")
                .unwrap()
                .to_rfc3339(),
            "2026-12-06T15:00:00+00:00"
        );
        assert_eq!(
            parse_created_at("2026-12-07").unwrap().to_rfc3339(),
            "2026-12-07T00:00:00+00:00"
        );
        assert!(parse_created_at("unknown").is_none());
    }
}
